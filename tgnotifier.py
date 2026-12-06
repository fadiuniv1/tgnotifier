#!/usr/bin/env python3
"""tgnotifier — one-file Telegram watcher for your GitHub PRs.

Polls open PRs with the GitHub CLI (`gh`) and sends a Telegram message
only when a PR's fingerprint changes. Silent when nothing moved.

Setup:
    1. Talk to @BotFather, create a bot, copy the token.
    2. Message your bot once, then run with --get-chat-id to learn your chat id.
    3. Put the token in an env var (never in a committed file):

         Windows PowerShell:  $env:TELEGRAM_BOT_TOKEN = "..."
         macOS/Linux:         export TELEGRAM_BOT_TOKEN="..."

    4. Run:  python tgnotifier.py --chat-id <id>

No third-party dependencies. Python 3.11+, `gh` logged in.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

__version__ = "0.1.1"

TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"
STATE_VERSION = 1
FAIL_STATES = {"FAILURE", "ERROR", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"}

WINDOWS_GH = r"C:\Program Files\GitHub CLI\gh.exe"


class NotifyError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# GitHub (read-only, via gh CLI)
# ---------------------------------------------------------------------------

def find_gh() -> str:
    exe = shutil.which("gh")
    if exe:
        return exe
    if os.name == "nt" and os.path.exists(WINDOWS_GH):
        return WINDOWS_GH
    raise NotifyError("gh not found. Install GitHub CLI and run 'gh auth login'.")


def gh_run(args: list[str], timeout: int = 60) -> str:
    try:
        proc = subprocess.run(
            [find_gh(), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NotifyError(f"could not run gh: {exc}") from exc
    if proc.returncode != 0:
        lines = [ln for ln in (proc.stderr or proc.stdout).splitlines() if ln.strip()]
        raise NotifyError(lines[-1] if lines else f"gh exited with status {proc.returncode}")
    return proc.stdout


def current_login() -> str:
    return gh_run(["api", "user", "--jq", ".login"]).strip()


PR_FRAGMENT = """
fragment PrFields on PullRequest {
  number
  title
  url
  isDraft
  reviewDecision
  mergeable
  mergeStateStatus
  updatedAt
  statusCheckRollup {
    contexts(first: 100) {
      nodes {
        __typename
        ... on CheckRun { name status conclusion }
        ... on StatusContext { context state }
      }
    }
  }
}
"""


def normalize_pr(pr: dict, repo: str = "") -> dict:
    """Flatten gh/GraphQL JSON into the shape snapshot/classify expect."""
    checks = []
    rollup = pr.get("statusCheckRollup") or []
    if isinstance(rollup, dict):
        rollup = (rollup.get("contexts") or {}).get("nodes") or []
    for c in rollup:
        if isinstance(c, dict):
            checks.append({
                "name": c.get("name") or c.get("context") or "check",
                "status": c.get("status") or "",
                "conclusion": c.get("conclusion") or c.get("state") or "",
            })
    repository = pr.get("repository") or {}
    resolved_repo = repo or str(repository.get("nameWithOwner") or "")
    return {
        "repo": resolved_repo,
        "number": pr.get("number"),
        "title": pr.get("title") or "",
        "url": pr.get("url") or "",
        "isDraft": bool(pr.get("isDraft")),
        "reviewDecision": pr.get("reviewDecision") or "",
        "mergeable": pr.get("mergeable") or "",
        "mergeStateStatus": pr.get("mergeStateStatus") or "",
        "updatedAt": pr.get("updatedAt") or "",
        "statusCheckRollup": checks,
    }


def parse_prs_graphql(data: dict) -> list[dict]:
    """Owned public PRs + authored PRs, deduplicated by repo#number."""
    found: dict[str, dict] = {}

    def add(pr: dict, repo: str) -> None:
        if not isinstance(pr, dict) or "number" not in pr:
            return
        normalized = normalize_pr(pr, repo)
        if not normalized["repo"]:
            return
        found[f"{normalized['repo'].lower()}#{normalized['number']}"] = normalized

    viewer = (data or {}).get("viewer") or {}
    repositories = (viewer.get("repositories") or {}).get("nodes") or []
    for repo_node in repositories:
        name = str(repo_node.get("nameWithOwner") or "")
        if not name:
            continue
        for pr in ((repo_node.get("pullRequests") or {}).get("nodes") or []):
            add(pr, name)

    authored = (data or {}).get("authored") or {}
    for node in authored.get("nodes") or []:
        repository = node.get("repository") or {}
        if repository.get("isPrivate"):
            continue
        add(node, str(repository.get("nameWithOwner") or ""))

    return sorted(found.values(), key=lambda p: (p["repo"].lower(), p["number"]))


def fetch_prs(login: str) -> list[dict]:
    """One GraphQL sweep: owned public repos + authored PRs (read-only)."""
    safe_login = "".join(ch for ch in login if ch.isalnum() or ch in "-_")
    query = f"""
query {{
  viewer {{
    repositories(first: 100, ownerAffiliations: OWNER, isFork: false, privacy: PUBLIC) {{
      nodes {{
        nameWithOwner
        pullRequests(first: 20, states: OPEN) {{ nodes {{ ...PrFields }} }}
      }}
    }}
  }}
  authored: search(query: "is:pr is:open author:{safe_login}", type: ISSUE, first: 100) {{
    nodes {{ ... on PullRequest {{ ...PrFields repository {{ nameWithOwner isPrivate }} }} }}
  }}
}}
{PR_FRAGMENT}
"""
    out = gh_run(["api", "graphql", "-f", f"query={query}"], timeout=120)
    try:
        payload = json.loads(out or "{}")
    except json.JSONDecodeError as exc:
        raise NotifyError(f"gh returned invalid JSON: {exc}") from exc
    errors = payload.get("errors") or []
    if errors:
        raise NotifyError(str(errors[0].get("message") or "GraphQL error"))
    return parse_prs_graphql(payload.get("data") or {})


def open_prs(login: str) -> list[dict]:
    """Backwards-compatible alias for fetch_prs()."""
    return fetch_prs(login)


def classify(pr: dict) -> str:
    if pr.get("isDraft"):
        return "draft"
    for c in pr.get("statusCheckRollup") or []:
        state = str(c.get("conclusion") or "").upper()
        if state in FAIL_STATES:
            return "needs-attention"
    if pr.get("reviewDecision") == "CHANGES_REQUESTED":
        return "needs-attention"
    if pr.get("mergeable") == "CONFLICTING" or pr.get("mergeStateStatus") == "DIRTY":
        return "needs-attention"
    if pr.get("mergeStateStatus") == "CLEAN":
        return "mergeable"
    return "waiting"


def failing_checks(pr: dict) -> list[str]:
    names = []
    for c in pr.get("statusCheckRollup") or []:
        if str(c.get("conclusion") or "").upper() in FAIL_STATES:
            names.append(str(c.get("name") or "check"))
    return names


def snapshot(pr: dict) -> dict:
    checks = pr.get("statusCheckRollup") or []
    failed = sum(1 for c in checks if str(c.get("conclusion") or "").upper() in FAIL_STATES)
    passed = sum(1 for c in checks if str(c.get("conclusion") or "").upper() in {"SUCCESS", "PASSED"})
    return {
        "title": pr.get("title") or "",
        "status": classify(pr),
        "review": pr.get("reviewDecision") or "",
        "mergeable": pr.get("mergeable") or "",
        "merge_state": pr.get("mergeStateStatus") or "",
        "draft": bool(pr.get("isDraft")),
        "checks": f"{passed}p/{failed}f",
    }


def diff_snapshots(old: dict, new: dict) -> list[str]:
    changes = []
    for field in ("status", "review", "mergeable", "merge_state", "draft", "checks"):
        if old.get(field) != new.get(field):
            changes.append(f"{field}: {old.get(field) or '-'} -> {new.get(field) or '-'}")
    if old.get("title") != new.get("title"):
        changes.append("title changed")
    return changes


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

class Telegram:
    def __init__(self, token: str, timeout: int = 30):
        self.token = token
        self.timeout = timeout

    def _call(self, method: str, payload: dict) -> dict:
        url = TELEGRAM_API.format(token=self.token, method=method)
        data = urllib.parse.urlencode(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            raise NotifyError(f"Telegram {method} failed (HTTP {exc.code})") from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise NotifyError(f"Telegram {method} failed: {exc}") from exc
        if not body.get("ok"):
            raise NotifyError(f"Telegram {method} failed: {body.get('description') or 'unknown error'}")
        return body.get("result") or {}

    def send(self, chat_id: str | int, text: str) -> None:
        self._call("sendMessage", {
            "chat_id": chat_id,
            "text": text[:4000],
            "disable_web_page_preview": "true",
        })

    def updates(self, offset: int | None = None, timeout_poll: int = 0) -> list[dict]:
        payload: dict[str, object] = {"timeout": timeout_poll}
        if offset is not None:
            payload["offset"] = offset
        result = self._call("getUpdates", payload)
        return result if isinstance(result, list) else []


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

def load_state(path: Path) -> dict:
    if not path.exists():
        return {"version": STATE_VERSION, "prs": {}, "muted_until": 0, "offset": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": STATE_VERSION, "prs": {}, "muted_until": 0, "offset": None}
    if not isinstance(data, dict) or not isinstance(data.get("prs"), dict):
        return {"version": STATE_VERSION, "prs": {}, "muted_until": 0, "offset": None}
    return {
        "version": STATE_VERSION,
        "prs": data.get("prs") or {},
        "muted_until": data.get("muted_until") or 0,
        "offset": data.get("offset"),
    }


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


# ---------------------------------------------------------------------------
# Core loop
# ---------------------------------------------------------------------------

def format_alert(repo: str, pr: dict, changes: list[str]) -> str:
    status = classify(pr)
    lines = [f"[{status.upper()}] {repo}#{pr['number']}: {pr['title']}"]
    if changes:
        lines.extend(f"  - {c}" for c in changes)
    failed = failing_checks(pr)
    if failed:
        lines.append("  failing: " + ", ".join(failed[:5]))
    if pr.get("url"):
        lines.append(pr["url"])
    return "\n".join(lines)


def sweep_once(state: dict, login: str, chat_id: str, telegram: Telegram) -> tuple[int, list[str]]:
    """One poll cycle. Returns (alerts_sent, log_lines)."""
    prs = fetch_prs(login)
    muted = time.time() < float(state.get("muted_until") or 0)
    alerts = []
    current: dict[str, dict] = {}
    for pr in prs:
        repo = str(pr.get("repo") or login)
        key = f"{repo}#{pr['number']}"
        snap = snapshot(pr)
        current[key] = snap
        old = (state.get("prs") or {}).get(key)
        if old is None:
            changes = ["new PR"]
        else:
            changes = diff_snapshots(old, snap)
        if changes and not muted:
            alerts.append(format_alert(repo, pr, changes))
    # Prs that disappeared (merged/closed): report once. Legacy keys
    # without "owner/repo" (pre-0.2 state) are pruned silently.
    for key in list((state.get("prs") or {}).keys()):
        if key not in current and "/" in key and not muted:
            alerts.append(f"[CLOSED] {key} is no longer open")
    state["prs"] = current
    if alerts and not muted:
        telegram.send(chat_id, "\n\n".join(alerts))
    return len(alerts), alerts


def handle_commands(state: dict, telegram: Telegram, chat_id: str, messages: list[dict]) -> None:
    allowed = {str(chat_id)}
    now = time.time()
    for msg in messages:
        chat = ((msg.get("message") or {}).get("chat") or {})
        sender_chat = str(chat.get("id") or "")
        text = str(((msg.get("message") or {}).get("text") or "")).strip()
        if sender_chat not in allowed or not text:
            continue
        cmd = text.split()[0].lower()
        if cmd == "/status":
            muted = float(state.get("muted_until") or 0) > now
            telegram.send(
                chat_id,
                f"tgnotifier {__version__}\n"
                f"watching {len(state.get('prs') or {})} PR(s)\n"
                f"muted: {'yes' if muted else 'no'}",
            )
        elif cmd == "/mute":
            parts = text.split()
            hours = 1.0
            if len(parts) > 1:
                try:
                    hours = float(parts[1].rstrip("h"))
                except ValueError:
                    hours = 1.0
            state["muted_until"] = now + max(0.0, hours) * 3600
            telegram.send(chat_id, f"Muted for {hours:g} hour(s).")
        elif cmd == "/unmute":
            state["muted_until"] = 0
            telegram.send(chat_id, "Alerts resumed.")
        elif cmd == "/prs":
            prs = state.get("prs") or {}
            if not prs:
                telegram.send(chat_id, "No open PRs tracked yet.")
            else:
                lines = [f"#{k.split('#')[-1]} [{v.get('status')}] {v.get('title')}" for k, v in sorted(prs.items())]
                telegram.send(chat_id, "\n".join(lines[:20]))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="tgnotifier",
        description="Telegram watcher for your GitHub PRs (alerts only on change).",
    )
    parser.add_argument("--chat-id", help="Telegram chat id to send alerts to")
    parser.add_argument("--token-env", default="TELEGRAM_BOT_TOKEN", help="env var holding the bot token")
    parser.add_argument("--state", default=".tgnotifier-state.json", help="state file path")
    parser.add_argument("--interval", type=int, default=300, help="poll interval seconds (default 300)")
    parser.add_argument("--once", action="store_true", help="run one sweep and exit")
    parser.add_argument("--get-chat-id", action="store_true", help="print chat ids from recent messages and exit")
    args = parser.parse_args(argv)

    token = os.environ.get(args.token_env) or ""
    if not token:
        print(f"tgnotifier: set ${args.token_env} (bot token from @BotFather)", file=sys.stderr)
        return 2

    telegram = Telegram(token)
    state_path = Path(args.state)

    if args.get_chat_id:
        try:
            for upd in telegram.updates():
                msg = upd.get("message") or {}
                chat = msg.get("chat") or {}
                if chat.get("id") is not None:
                    print(f"chat_id={chat['id']}  text={msg.get('text')!r}")
        except NotifyError as exc:
            print(f"tgnotifier: {exc}", file=sys.stderr)
            return 2
        return 0

    if not args.chat_id:
        print("tgnotifier: --chat-id is required (use --get-chat-id first)", file=sys.stderr)
        return 2

    try:
        login = current_login()
    except NotifyError as exc:
        print(f"tgnotifier: {exc}", file=sys.stderr)
        return 2

    state = load_state(state_path)
    while True:
        try:
            # Drain Telegram commands between sweeps.
            updates = telegram.updates(offset=state.get("offset"), timeout_poll=0)
            if updates:
                handle_commands(state, telegram, args.chat_id, updates)
                state["offset"] = int(updates[-1].get("update_id") or 0) + 1
            sent, _lines = sweep_once(state, login, args.chat_id, telegram)
            save_state(state_path, state)
            if sent:
                print(f"[{datetime.now(timezone.utc).isoformat()}] sent {sent} alert(s)")
        except NotifyError as exc:
            print(f"tgnotifier: {exc}", file=sys.stderr)
        if args.once:
            return 0
        time.sleep(max(10, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
