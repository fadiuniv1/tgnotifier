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
import copy
import hashlib
import html
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

__version__ = "0.6.0"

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


def fetch_prs(login: str, warnings_out: list[str] | None = None) -> list[dict]:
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
    data = payload.get("data") or {}
    truncation_warnings = _warn_truncation(data)
    if warnings_out is not None:
        warnings_out.extend(truncation_warnings)
    return parse_prs_graphql(data)


def _warn_truncation(data: dict) -> list[str]:
    """Never silently truncate: name any connection that has more pages."""
    warnings: list[str] = []
    viewer = data.get("viewer") or {}
    repositories = viewer.get("repositories") or {}
    if (repositories.get("pageInfo") or {}).get("hasNextPage"):
        warnings.append("more than 100 owned repositories; only the first 100 were checked")
    for repo_node in repositories.get("nodes") or []:
        pull_requests = repo_node.get("pullRequests") or {}
        if (pull_requests.get("pageInfo") or {}).get("hasNextPage"):
            warnings.append(f"{repo_node.get('nameWithOwner')}: more than 20 open PRs; only the first 20 were checked")
    authored = data.get("authored") or {}
    if (authored.get("pageInfo") or {}).get("hasNextPage"):
        warnings.append("authored search has more than 100 results; only the first 100 were checked")
    for warning in warnings:
        print(f"tgnotifier: warning: {warning}", file=sys.stderr)
    return warnings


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
    def __init__(
        self, token: str, timeout: int = 30,
        api_base_template: str | None = None,
    ):
        self.token = token
        self.timeout = timeout
        template = api_base_template or os.environ.get(
            "TGNOTIFIER_API_BASE", "https://api.telegram.org/bot{token}"
        )
        self.api_base = template.format(token=token).rstrip("/")

    def _call(self, method: str, payload: dict) -> dict:
        url = f"{self.api_base}/{method}"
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

    def send(
        self,
        chat_id: str | int,
        text: str,
        reply_markup: dict | None = None,
        parse_mode: str | None = None,
        reply_to_message_id: int | None = None,
    ) -> dict:
        payload: dict[str, object] = {
            "chat_id": chat_id,
            "text": text[:4000],
            "disable_web_page_preview": "true",
        }
        if reply_markup is not None:
            payload["reply_markup"] = json.dumps(reply_markup)
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_to_message_id is not None:
            payload["reply_to_message_id"] = reply_to_message_id
        result = self._call("sendMessage", payload)
        return result if isinstance(result, dict) else {}

    def edit_message(
        self,
        chat_id: str | int,
        message_id: int,
        text: str,
        reply_markup: dict | None = None,
        parse_mode: str | None = None,
    ) -> dict:
        payload: dict[str, object] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text[:4000],
        }
        if reply_markup is not None:
            payload["reply_markup"] = json.dumps(reply_markup)
        if parse_mode:
            payload["parse_mode"] = parse_mode
        result = self._call("editMessageText", payload)
        return result if isinstance(result, dict) else {}

    def answer_callback(self, callback_id: str, text: str | None = None) -> None:
        payload: dict[str, object] = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text[:200]
        self._call("answerCallbackQuery", payload)

    def send_chat_action(self, chat_id: str | int, action: str = "typing") -> None:
        self._call("sendChatAction", {"chat_id": chat_id, "action": action})

    def set_my_commands(self) -> None:
        commands = [
            {"command": "help", "description": "Show available commands"},
            {"command": "status", "description": "Watcher status"},
            {"command": "prs", "description": "List tracked PRs"},
            {"command": "digest", "description": "Send the morning digest now"},
            {"command": "ack", "description": "Acknowledge a PR alarm: /ack owner/repo#12"},
            {"command": "snooze", "description": "Snooze a PR: /snooze 1d owner/repo#12"},
            {"command": "mute", "description": "Silence all alerts: /mute 2h"},
            {"command": "unmute", "description": "Resume alerts"},
            {"command": "ping", "description": "Check the bot is alive"},
        ]
        self._call("setMyCommands", {"commands": json.dumps(commands)})

    def updates(self, offset: int | None = None, timeout_poll: int = 0) -> list[dict]:
        payload: dict[str, object] = {"timeout": timeout_poll}
        if offset is not None:
            payload["offset"] = offset
        result = self._call("getUpdates", payload)
        return result if isinstance(result, list) else []


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

def _empty_state() -> dict:
    return {
        "version": STATE_VERSION,
        "prs": {},
        "muted_until": 0,
        "offset": None,
        "alerts": {},
        "repo_snoozed_until": {},
        "last_sweep": None,
        "callback_map": {},
        "warnings": {},
        "last_error": None,
        "load_warning": None,
        "watchers": {},
    }


def load_state(path: Path) -> dict:
    if not path.exists():
        return _empty_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        msg = f"ignoring unreadable state file {path}: {exc}"
        print(f"tgnotifier: warning: {msg}", file=sys.stderr)
        state = _empty_state()
        state["load_warning"] = msg
        return state
    if not isinstance(data, dict) or not isinstance(data.get("prs"), dict):
        msg = f"ignoring state file {path}: unexpected shape"
        print(f"tgnotifier: warning: {msg}", file=sys.stderr)
        state = _empty_state()
        state["load_warning"] = msg
        return state
    state = _empty_state()
    state["prs"] = data.get("prs") or {}
    state["muted_until"] = data.get("muted_until") or 0
    state["offset"] = data.get("offset")
    if isinstance(data.get("alerts"), dict):
        state["alerts"] = data["alerts"]
    if isinstance(data.get("repo_snoozed_until"), dict):
        state["repo_snoozed_until"] = data["repo_snoozed_until"]
    if isinstance(data.get("callback_map"), dict):
        state["callback_map"] = data["callback_map"]
    if isinstance(data.get("warnings"), dict):
        state["warnings"] = data["warnings"]
    if isinstance(data.get("watchers"), dict):
        state["watchers"] = data["watchers"]
    if isinstance(data.get("last_error"), dict):
        state["last_error"] = data["last_error"]
    state["last_sweep"] = data.get("last_sweep")
    return state


WARNING_THROTTLE_SECONDS = 86400.0


def notify_warning(
    state: dict,
    telegram: Telegram,
    chat_id: str,
    warn_type: str,
    text: str,
    now_ts: float | None = None,
) -> bool:
    """Send a throttled tool warning (max one per type per day)."""
    now = time.time() if now_ts is None else now_ts
    sent = state.setdefault("warnings", {})
    last = sent.get(warn_type)
    if last is not None and now - float(last) < WARNING_THROTTLE_SECONDS:
        return False
    try:
        telegram.send(chat_id, f"⚠️ tgnotifier warning [{warn_type}]\n{text[:1000]}")
    except NotifyError as exc:
        state["last_error"] = {"message": str(exc), "at": now}
        return False
    sent[warn_type] = now
    return True


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_text(
            json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _default_config() -> dict:
    return {
        "quiet_hours": None, "stale_days": 7.0, "repos": None, "rules": {},
        "uptime": [], "logwatch": [],
    }


def _parse_quiet_hours(value: object) -> tuple[int, int] | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError("quiet_hours must be a string like \"22:00-08:00\"")
    parts = value.split("-", 1)
    if len(parts) != 2:
        raise TypeError(f"quiet_hours must look like HH:MM-HH:MM, got {value!r}")
    parsed = []
    for part in parts:
        bits = part.strip().split(":")
        if len(bits) != 2:
            raise TypeError(f"quiet_hours must look like HH:MM-HH:MM, got {value!r}")
        hour, minute = int(bits[0]), int(bits[1])
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(f"quiet_hours time out of range: {value!r}")
        parsed.append(hour * 60 + minute)
    if parsed[0] == parsed[1]:
        raise ValueError("quiet_hours start and end must differ")
    return parsed[0], parsed[1]


def load_config(path: Path | str | None = None) -> dict:
    """Load optional tgnotifier.toml. Raises NotifyError on bad config."""
    config = _default_config()
    if path is None:
        candidate = Path("tgnotifier.toml")
        if not candidate.exists():
            return config
        path = candidate
    cfg_path = Path(path)
    try:
        if not cfg_path.exists():
            raise NotifyError(f"config file not found: {cfg_path}")
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise TypeError("config must be a TOML table")
        config["quiet_hours"] = _parse_quiet_hours(data.get("quiet_hours"))
        if "stale_days" in data:
            stale = float(data["stale_days"])
            if stale < 0:
                raise ValueError("stale_days cannot be negative")
            config["stale_days"] = stale
        repos = data.get("repos")
        if repos is not None:
            if not isinstance(repos, list) or not all(isinstance(r, str) for r in repos):
                raise TypeError("repos must be a list of strings")
            config["repos"] = {r.lower() for r in repos}
        watch = data.get("watch", [])
        if not isinstance(watch, list):
            raise TypeError("[[watch]] must be a list of tables")
        for item in watch:
            if not isinstance(item, dict) or not item.get("repo"):
                raise TypeError("each [[watch]] entry needs a repo")
            rule: dict[str, object] = {}
            if "stale_days" in item:
                stale = float(item["stale_days"])
                if stale < 0:
                    raise ValueError("watch stale_days cannot be negative")
                rule["stale_days"] = stale
            if item.get("chat_id") is not None:
                rule["chat_id"] = str(item["chat_id"])
            config["rules"][str(item["repo"]).lower()] = rule
        uptime = data.get("uptime", [])
        if not isinstance(uptime, list):
            raise TypeError("[[uptime]] must be a list of tables")
        for item in uptime:
            if not isinstance(item, dict) or not item.get("name") or not item.get("url"):
                raise TypeError("each [[uptime]] entry needs name and url")
            entry = {
                "name": str(item["name"]),
                "url": str(item["url"]),
                "expected": int(item.get("expected", 200)),
            }
            if item.get("chat_id") is not None:
                entry["chat_id"] = str(item["chat_id"])
            config["uptime"].append(entry)
        logwatch = data.get("logwatch", [])
        if not isinstance(logwatch, list):
            raise TypeError("[[logwatch]] must be a list of tables")
        for item in logwatch:
            if not isinstance(item, dict) or not item.get("name") or not item.get("path") or not item.get("keyword"):
                raise TypeError("each [[logwatch]] entry needs name, path and keyword")
            entry = {
                "name": str(item["name"]),
                "path": str(item["path"]),
                "keyword": str(item["keyword"]),
                "ignore_case": bool(item.get("ignore_case", False)),
                "threshold": int(item.get("threshold", 1)),
            }
            if entry["threshold"] < 1:
                raise ValueError("logwatch threshold must be at least 1")
            if item.get("chat_id") is not None:
                entry["chat_id"] = str(item["chat_id"])
            config["logwatch"].append(entry)
    except NotifyError:
        raise
    except (OSError, tomllib.TOMLDecodeError, TypeError, ValueError) as exc:
        raise NotifyError(f"invalid config {cfg_path}: {exc}") from exc
    return config


def _quiet_at(minutes: int, window: tuple[int, int]) -> bool:
    start, end = window
    if start < end:
        return start <= minutes < end
    return minutes >= start or minutes < end


def is_quiet(now_ts: float, quiet_hours: tuple[int, int] | None) -> bool:
    if quiet_hours is None:
        return False
    lt = time.localtime(now_ts)
    return _quiet_at(lt.tm_hour * 60 + lt.tm_min, quiet_hours)


# ---------------------------------------------------------------------------
# Core loop
# ---------------------------------------------------------------------------

LEVEL_COOLDOWN = {"critical": 3600.0, "warning": 86400.0, "info": 0.0}
LEVEL_ORDER = {"info": 0, "warning": 1, "critical": 2}
STALE_CRITICAL_DAYS = 30.0


def fingerprint_snapshot(snap: dict) -> str:
    return json.dumps(snap, sort_keys=True)


def severity_for(pr: dict, now: datetime, stale_days: float = 7) -> tuple[str, str]:
    status = classify(pr)
    if status == "needs-attention":
        return "critical", "needs attention"
    days = age_days(str(pr.get("updatedAt") or ""), now)
    if days is not None and status != "draft":
        if days >= STALE_CRITICAL_DAYS:
            return "critical", f"stale {days:.0f}d"
        if days >= stale_days:
            return "warning", f"stale {days:.0f}d"
    return "info", status


def decide_alerts(
    prs: list[dict],
    old_prs: dict,
    alert_state: dict,
    repo_snoozed: dict,
    now_ts: float,
    stale_days: float = 7,
    login: str = "",
    stale_by_repo: dict | None = None,
    quiet: bool = False,
) -> tuple[list[dict], dict[str, dict]]:
    """Pure alarm decision: which alerts are due now, and new snapshots."""
    now_dt = datetime.fromtimestamp(now_ts, timezone.utc)
    current: dict[str, dict] = {}
    alerts: list[dict] = []

    for pr in prs:
        repo = str(pr.get("repo") or login)
        key = f"{repo}#{pr['number']}"
        snap = snapshot(pr)
        current[key] = snap
        record = alert_state.get(key) or {}
        if float(repo_snoozed.get(repo) or 0) > now_ts:
            continue
        if float(record.get("snoozed_until") or 0) > now_ts:
            continue
        fingerprint = fingerprint_snapshot(snap)
        if record.get("ack_fingerprint") == fingerprint:
            continue
        old = old_prs.get(key)
        changes = ["new PR"] if old is None else diff_snapshots(old, snap)
        per_repo_stale = float((stale_by_repo or {}).get(repo.lower(), stale_days))
        level, reason = severity_for(pr, now_dt, per_repo_stale)
        if quiet and level != "critical":
            continue
        level_up = LEVEL_ORDER[level] > LEVEL_ORDER.get(str(record.get("last_level") or "info"), 0)
        last_sent = float(record.get("last_sent") or 0)
        cooldown = LEVEL_COOLDOWN.get(level, 0)
        repeat_due = cooldown > 0 and bool(last_sent) and (now_ts - last_sent) >= cooldown
        if changes or level_up or repeat_due:
            alerts.append({
                "key": key, "repo": repo, "number": pr["number"],
                "level": level, "reason": reason, "pr": pr,
                "changes": changes, "fingerprint": fingerprint,
            })

    for key in old_prs:
        if key in current or "/" not in key:
            continue
        repo = key.rsplit("#", 1)[0]
        record = alert_state.get(key) or {}
        if float(repo_snoozed.get(repo) or 0) > now_ts:
            continue
        if float(record.get("snoozed_until") or 0) > now_ts:
            continue
        if quiet:
            continue
        alerts.append({
            "key": key, "repo": repo, "number": key.rsplit("#", 1)[-1],
            "level": "info", "reason": "closed", "pr": None,
            "changes": ["closed"], "fingerprint": "",
        })
    return alerts, current


def format_alert(repo: str, pr: dict, changes: list[str], level: str | None = None) -> str:
    status = (level or classify(pr)).upper()
    lines = [f"[{status}] {repo}#{pr['number']}: {pr['title']}"]
    if changes:
        lines.extend(f"  - {c}" for c in changes)
    failed = failing_checks(pr)
    if failed:
        lines.append("  failing: " + ", ".join(failed[:5]))
    if pr.get("url"):
        lines.append(pr["url"])
    return "\n".join(lines)


LEVEL_ICON = {"critical": "🔴", "warning": "🟡", "info": "🔵"}


def _esc(text: object) -> str:
    return html.escape(str(text), quote=True)


def callback_alias(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def format_alert_html(alert: dict) -> str:
    """HTML alert body. Every dynamic value is escaped before interpolation."""
    level = str(alert.get("level") or "info")
    icon = LEVEL_ICON.get(level, "🔵")
    key = str(alert.get("key") or "")
    if alert.get("pr") is None:
        return f"<b>{icon} INFO { _esc(key) } is no longer open</b>"
    pr = alert["pr"]
    lines = [
        f"<b>{icon} { _esc(level.upper()) } {_esc(alert.get('repo'))}#{pr['number']} — {_esc(pr.get('title'))}</b>"
    ]
    if alert.get("reason"):
        lines.append(f"Reason: {_esc(alert['reason'])}")
    for change in alert.get("changes") or []:
        lines.append(f"• {_esc(change)}")
    failed = failing_checks(pr)
    if failed:
        lines.append("Failing checks: " + _esc(", ".join(failed[:5])))
    url = str(pr.get("url") or "")
    if url.startswith("https://github.com/"):
        lines.append(f'<a href="{_esc(url)}">Open PR</a>')
    return "\n".join(lines)


def alert_keyboard(alert: dict, callback_map: dict) -> dict:
    """Inline buttons for one alert; registers the short callback alias."""
    key = str(alert.get("key") or "")
    alias = callback_alias(key)
    callback_map[alias] = key
    rows = []
    pr = alert.get("pr") or {}
    url = str(pr.get("url") or "")
    if url.startswith("https://github.com/"):
        rows.append([{"text": "Open PR", "url": url}])
    rows.append([
        {"text": "Ack", "callback_data": f"ack:{alias}"},
        {"text": "Snooze 1d", "callback_data": f"snooze:{alias}"},
        {"text": "Mute repo 1d", "callback_data": f"muterepo:{alias}"},
    ])
    return {"inline_keyboard": rows}


def age_days(updated_at: str, now: datetime | None = None) -> float | None:
    if not updated_at:
        return None
    try:
        parsed = datetime.fromisoformat(str(updated_at).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return max(0.0, (current - parsed).total_seconds() / 86400)


def build_digest(prs: list[dict], now: datetime | None = None, stale_days: float = 7) -> str:
    """One-message morning digest grouped by what needs the human."""
    current = now or datetime.now(timezone.utc)
    needs: list[dict] = []
    mergeable: list[dict] = []
    stale: list[tuple[dict, float]] = []
    other = 0
    for pr in prs:
        status = classify(pr)
        days = age_days(str(pr.get("updatedAt") or ""), current)
        is_stale = days is not None and days >= stale_days and status != "draft"
        if is_stale:
            stale.append((pr, days))
        if status == "needs-attention":
            needs.append(pr)
        elif status == "mergeable" and not is_stale:
            mergeable.append(pr)
        elif not is_stale:
            other += 1

    def line(pr: dict) -> str:
        failed = failing_checks(pr)
        suffix = f" — failing: {', '.join(failed[:3])}" if failed else ""
        return f"  - {pr.get('repo') or '?'}#{pr.get('number')}: {pr.get('title')}{suffix}"

    lines = [f"Morning digest ({current.date().isoformat()})", ""]
    if not prs:
        lines.append("All quiet — no open PRs tracked.")
        return "\n".join(lines)

    lines.append(f"Needs attention ({len(needs)})")
    lines.extend(line(pr) for pr in needs[:10] or [])
    if not needs:
        lines.append("  - none")
    if len(needs) > 10:
        lines.append(f"  +{len(needs) - 10} more")

    lines.extend(["", f"Mergeable ({len(mergeable)})"])
    lines.extend(line(pr) for pr in mergeable[:10] or [])
    if not mergeable:
        lines.append("  - none")
    if len(mergeable) > 10:
        lines.append(f"  +{len(mergeable) - 10} more")

    lines.extend(["", f"Stale >={stale_days:g} days ({len(stale)})"])
    for pr, days in stale[:10]:
        lines.append(f"  - {pr.get('repo') or '?'}#{pr.get('number')}: {pr.get('title')} ({days:.0f}d quiet)")
    if not stale:
        lines.append("  - none")
    if len(stale) > 10:
        lines.append(f"  +{len(stale) - 10} more")

    lines.extend(["", f"Watching {len(prs)} open PR(s), {other} waiting/draft."])
    return "\n".join(lines)


def send_digest(
    state: dict, login: str, chat_id: str, telegram: Telegram,
    stale_days: float = 7, config: dict | None = None,
) -> str:
    prs = fetch_prs(login)
    allow_repos = (config or {}).get("repos")
    if allow_repos:
        prs = [p for p in prs if str(p.get("repo") or "").lower() in allow_repos]
    state["prs"] = {
        f"{pr.get('repo') or login}#{pr['number']}": snapshot(pr) for pr in prs
    }
    text = build_digest(prs, stale_days=stale_days)
    telegram.send(chat_id, text)
    return text


def fetch_url_status(url: str, timeout: int = 10) -> int:
    """HTTP status for a URL, or 0 when the request itself failed."""
    request = urllib.request.Request(
        url, headers={"User-Agent": f"tgnotifier/{__version__}"}, method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(getattr(response, "status", 0) or 0)
    except urllib.error.HTTPError as exc:
        return int(exc.code)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return 0


def cert_days_remaining(hostname: str, port: int = 443, timeout: int = 10) -> float | None:
    """Days until TLS certificate expiry, or None when it cannot be read."""
    try:
        context = ssl.create_default_context()
        with socket.create_connection((hostname, port), timeout=timeout) as sock:
            with context.wrap_socket(sock, server_hostname=hostname) as ssock:
                cert = ssock.getpeercert()
        parsed = datetime.strptime(cert["notAfter"], "%b %d %H:%M:%S %Y %Z").replace(
            tzinfo=timezone.utc
        )
    except (OSError, ssl.SSLError, KeyError, ValueError):
        return None
    return (parsed - datetime.now(timezone.utc)).total_seconds() / 86400


def _watcher_due(record: dict, fingerprint: str, level: str, now_ts: float) -> bool:
    if record.get("fingerprint") != fingerprint:
        return True
    # Same fingerprint but never actually sent (suppressed by mute/quiet):
    # become due as soon as suppression ends.
    if not record.get("last_sent") and level != "info":
        return True
    if LEVEL_ORDER.get(level, 0) > LEVEL_ORDER.get(str(record.get("last_level") or "info"), 0):
        return True
    cooldown = LEVEL_COOLDOWN.get(level, 0)
    if cooldown <= 0:
        return False
    last_sent = float(record.get("last_sent") or 0)
    return bool(last_sent) and (now_ts - last_sent) >= cooldown


def run_watchers(
    state: dict, config: dict, telegram: Telegram, default_chat: str, now_ts: float
) -> int:
    """Uptime/cert/log probes. Returns alerts sent; never raises NotifyError."""
    cfg = config or {}
    watchers = state.setdefault("watchers", {})
    muted = now_ts < float(state.get("muted_until") or 0)
    quiet = is_quiet(now_ts, cfg.get("quiet_hours"))
    sent = 0

    def deliver(key: str, level: str, text: str, target: str, fingerprint: str) -> bool:
        nonlocal sent
        record = watchers.setdefault(key, {})
        if muted or (quiet and level != "critical"):
            # Remember the observed state, but do not mark it delivered:
            # _watcher_due() will fire once suppression ends.
            record["fingerprint"] = fingerprint
            return False
        try:
            telegram.send(target, text, parse_mode="HTML")
        except NotifyError as exc:
            state["last_error"] = {"message": str(exc), "at": now_ts}
            return False
        record.update({
            "fingerprint": fingerprint,
            "last_level": level,
            "last_sent": now_ts,
            "count": int(record.get("count") or 0) + 1,
        })
        sent += 1
        return True

    for entry in cfg.get("uptime") or []:
        name = str(entry["name"])
        url = str(entry["url"])
        target = str(entry.get("chat_id") or default_chat)
        expected = int(entry.get("expected", 200))
        status = fetch_url_status(url)
        up_key = f"uptime:{name}"
        up_record = watchers.get(up_key) or {}
        first = not up_record
        fingerprint = f"status:{status}"
        level = "info" if status == expected else "critical"
        if first and level == "info":
            watchers[up_key] = {"fingerprint": fingerprint, "last_level": level}
        elif _watcher_due(up_record, fingerprint, level, now_ts):
            icon = LEVEL_ICON.get(level, "🔵")
            text = (
                f"<b>{icon} {_esc(level.upper())} UP { _esc(name) }</b>\n"
                f"• {_esc(url)} -> {_esc(status)} (expected {_esc(expected)})"
            )
            deliver(up_key, level, text, target, fingerprint)

        if urllib.parse.urlparse(url).scheme == "https":
            host = urllib.parse.urlparse(url).hostname or ""
            days = cert_days_remaining(host) if host else None
            cert_key = f"cert:{name}"
            cert_record = watchers.get(cert_key) or {}
            if days is None:
                bucket, cert_level = "unknown", "warning"
            elif days <= 3:
                bucket, cert_level = "critical", "critical"
            elif days <= 14:
                bucket, cert_level = "warning", "warning"
            else:
                bucket, cert_level = "ok", "info"
            cert_fp = f"cert:{bucket}"
            if not cert_record and bucket == "ok":
                watchers[cert_key] = {"fingerprint": cert_fp, "last_level": cert_level}
            elif _watcher_due(cert_record, cert_fp, cert_level, now_ts):
                icon = LEVEL_ICON.get(cert_level, "🔵")
                detail = "could not be read" if days is None else f"expires in {days:.0f} day(s)"
                text = (
                    f"<b>{icon} {_esc(cert_level.upper())} CERT { _esc(name) }</b>\n"
                    f"• {_esc(host)}: {_esc(detail)}"
                )
                deliver(cert_key, cert_level, text, target, cert_fp)

    for entry in cfg.get("logwatch") or []:
        name = str(entry["name"])
        target = str(entry.get("chat_id") or default_chat)
        key = f"log:{name}"
        record = watchers.setdefault(key, {})
        path = Path(str(entry["path"]))
        if path.suffix == ".gz":
            fp = "error:gzipped-unsupported"
            if record.get("fingerprint") != fp:
                deliver(key, "warning", f"<b>🟡 WARNING LOG { _esc(name) }</b>\n• {_esc(path)}: gzipped logs are not supported for watch (use a plain rotated file)", target, fp)
            continue
        if not path.exists():
            fp = "error:missing"
            if record.get("fingerprint") != fp:
                deliver(key, "warning", f"<b>🟡 WARNING LOG { _esc(name) }</b>\n• {_esc(path)}: file not found", target, fp)
            continue
        keyword = str(entry["keyword"])
        needle = keyword.lower() if entry.get("ignore_case") else keyword
        hits = 0
        new_offset = int(record.get("offset") or 0)
        try:
            size = path.stat().st_size
            offset = int(record.get("offset") or 0)
            if "offset" not in record:
                # Baseline at EOF on first sight: no backfill alerts.
                record["offset"] = size
                record.setdefault("fingerprint", "baseline")
                continue
            if size < offset:
                offset = 0
            new_offset = offset
            with path.open("rb") as handle:
                handle.seek(offset)
                for raw_line in handle:
                    new_offset += len(raw_line)
                    line = raw_line.decode("utf-8", errors="ignore")
                    if needle in (line.lower() if entry.get("ignore_case") else line):
                        hits += 1
        except OSError as exc:
            fp = f"error:{exc}"
            if record.get("fingerprint") != fp:
                deliver(key, "warning", f"<b>🟡 WARNING LOG { _esc(name) }</b>\n• {_esc(path)}: {_esc(exc)}", target, fp)
            continue
        if hits < int(entry.get("threshold", 1)):
            record["offset"] = new_offset
            record["fingerprint"] = f"offset:{new_offset}"
            continue
        level = "critical" if hits >= 10 else "warning"
        icon = LEVEL_ICON.get(level, "🟡")
        text = (
            f"<b>{icon} {_esc(level.upper())} LOG { _esc(name) }</b>\n"
            f"• {_esc(path)}: {hits} new line(s) matching {_esc(keyword)!r}"
        )
        if deliver(key, level, text, target, f"hits:{new_offset}:{hits}"):
            record["offset"] = new_offset
        # Suppressed (mute/quiet) or failed sends keep the old offset, so
        # the same lines alert on a later cycle instead of being lost.
    return sent


def sweep_once(
    state: dict, login: str, chat_id: str, telegram: Telegram, config: dict | None = None
) -> tuple[int, list[str]]:
    """One poll cycle. Returns (alerts_sent, log_lines)."""
    cfg = config or {}
    rules = cfg.get("rules") or {}
    fetch_warnings: list[str] = []
    prs = fetch_prs(login, warnings_out=fetch_warnings)
    allow_repos = cfg.get("repos")
    if allow_repos:
        prs = [p for p in prs if str(p.get("repo") or "").lower() in allow_repos]
    now_ts = time.time()
    muted = now_ts < float(state.get("muted_until") or 0)
    proposed_alerts = copy.deepcopy(state.get("alerts") or {})
    stale_by_repo = {
        repo: rule["stale_days"] for repo, rule in rules.items() if "stale_days" in rule
    }
    alerts, current = decide_alerts(
        prs,
        state.get("prs") or {},
        proposed_alerts,
        state.get("repo_snoozed_until") or {},
        now_ts,
        stale_days=float(cfg.get("stale_days") or state.get("stale_days") or 7),
        login=login,
        stale_by_repo=stale_by_repo,
        quiet=is_quiet(now_ts, cfg.get("quiet_hours")),
    )
    proposed_map = dict(state.get("callback_map") or {})
    texts: list[str] = []
    if not muted:
        # Per-alert HTML messages with inline buttons. State advances only
        # after successful delivery: a failed send propagates with old
        # state intact, so the next cycle retries instead of dropping alerts.
        for alert in alerts:
            text = format_alert_html(alert)
            texts.append(text)
            # Closed PRs have no tracked state to ack/snooze; dead buttons
            # would only answer "Unknown alert".
            markup = alert_keyboard(alert, proposed_map) if alert["pr"] is not None else None
            record_before = proposed_alerts.get(alert["key"]) or {}
            target_chat = str(rules.get(alert["repo"].lower(), {}).get("chat_id") or chat_id)
            message_id = record_before.get("message_id")
            same_chat = str(record_before.get("message_chat_id") or target_chat) == target_chat
            edited = False
            if same_chat and message_id and record_before.get("fingerprint") != alert["fingerprint"]:
                try:
                    telegram.edit_message(
                        target_chat, int(message_id), text,
                        reply_markup=markup, parse_mode="HTML",
                    )
                    edited = True
                except NotifyError:
                    edited = False
            if not edited:
                result = telegram.send(
                    target_chat, text, reply_markup=markup, parse_mode="HTML",
                )
                if isinstance(result, dict) and result.get("message_id") is not None:
                    message_id = result["message_id"]
            record = proposed_alerts.setdefault(alert["key"], {})
            record.update({
                "fingerprint": alert["fingerprint"],
                "last_level": alert["level"],
                "last_sent": now_ts,
                "count": int(record.get("count") or 0) + 1,
                "last_text": text,
                "message_chat_id": target_chat,
            })
            if message_id is not None:
                record["message_id"] = message_id
    state["prs"] = current
    state["alerts"] = {k: v for k, v in proposed_alerts.items() if k in current}
    state["callback_map"] = {
        alias: key for alias, key in proposed_map.items() if key in current
    }
    state["last_sweep"] = now_ts
    if fetch_warnings:
        notify_warning(state, telegram, chat_id, "truncation", "; ".join(fetch_warnings), now_ts)
    watcher_sent = 0
    if cfg.get("uptime") or cfg.get("logwatch"):
        watcher_sent = run_watchers(state, cfg, telegram, chat_id, now_ts)
    if muted:
        return 0, []
    return len(texts) + watcher_sent, texts


def parse_duration_token(token: str) -> float | None:
    """Parse one duration token (bare hours, or suffix m/h/d). None = invalid."""
    value = token.strip().lower()
    multiplier = 1.0
    if value.endswith("m"):
        multiplier, value = 1 / 60, value[:-1]
    elif value.endswith("h"):
        value = value[:-1]
    elif value.endswith("d"):
        multiplier, value = 24.0, value[:-1]
    try:
        hours = float(value) * multiplier
    except ValueError:
        return None
    return hours if hours > 0 else None


def parse_mute_hours(text: str) -> float | None:
    """Parse `/mute` duration: bare hours, or suffix m/h/d. None = invalid."""
    parts = text.split()
    if len(parts) < 2:
        return 1.0
    return parse_duration_token(parts[1])


def handle_callbacks(
    state: dict, telegram: Telegram, chat_id: str, updates: list[dict],
    allowed_chats: set[str] | None = None,
) -> None:
    """Inline-button taps. Only allowlisted chats are obeyed."""
    now = time.time()
    allowed = {str(chat_id)} | {str(c) for c in (allowed_chats or set())}
    for upd in updates:
        callback = upd.get("callback_query")
        if not isinstance(callback, dict):
            continue
        message = callback.get("message") or {}
        sender_chat = str((message.get("chat") or {}).get("id") or "")
        if sender_chat not in allowed:
            continue
        callback_id = str(callback.get("id") or "")
        action, _, alias = str(callback.get("data") or "").partition(":")
        key = (state.get("callback_map") or {}).get(alias)
        if not key or action not in {"ack", "snooze", "muterepo"}:
            try:
                telegram.answer_callback(callback_id, "Unknown alert")
            except NotifyError:
                pass
            continue
        alerts_state = state.setdefault("alerts", {})
        record = alerts_state.setdefault(key, {})
        if action == "ack":
            snap = (state.get("prs") or {}).get(key)
            if snap is not None:
                record["ack_fingerprint"] = fingerprint_snapshot(snap)
            suffix, toast = "\n\n<b>ACKED</b>", "Acknowledged"
        elif action == "snooze":
            record["snoozed_until"] = now + 86400
            suffix, toast = "\n\n<b>SNOOZED 1d</b>", "Snoozed 1 day"
        else:  # muterepo
            repo = key.rsplit("#", 1)[0]
            state.setdefault("repo_snoozed_until", {})[repo] = now + 86400
            suffix, toast = "\n\n<b>REPO MUTED 1d</b>", "Repo muted 1 day"
        try:
            telegram.answer_callback(callback_id, toast)
        except NotifyError:
            pass
        message_id = message.get("message_id")
        base = str(record.get("last_text") or _esc(key))
        if message_id is not None:
            try:
                telegram.edit_message(sender_chat, int(message_id), base + suffix, parse_mode="HTML")
            except NotifyError:
                pass


def process_updates(
    state: dict, telegram: Telegram, chat_id: str, updates: list[dict], login: str | None = None,
    allowed_chats: set[str] | None = None, config: dict | None = None,
) -> None:
    """Handle one batch, then advance the offset even if a reply failed.

    Consume-on-failure prevents the same commands being replayed every
    poll cycle while Telegram is unreachable.
    """
    messages = [u for u in updates if isinstance(u.get("message"), dict)]
    try:
        handle_callbacks(state, telegram, chat_id, updates, allowed_chats=allowed_chats)
    except NotifyError as exc:
        print(f"tgnotifier: callback handling failed: {exc}", file=sys.stderr)
    try:
        handle_commands(state, telegram, chat_id, messages, login=login, config=config)
    except NotifyError as exc:
        print(f"tgnotifier: command reply failed: {exc}", file=sys.stderr)
    if updates:
        state["offset"] = int(updates[-1].get("update_id") or 0) + 1


HELP_TEXT = (
    "tgnotifier — GitHub PR watcher\n\n"
    "/status — watcher status\n"
    "/prs — list tracked PRs\n"
    "/digest — morning digest now\n"
    "/ack <repo>#<n> — acknowledge an alarm\n"
    "/snooze 1d <repo>#<n> — snooze one PR\n"
    "/mute 2h — silence all alerts\n"
    "/unmute — resume alerts\n"
    "/ping — is the bot alive?\n"
    "/whoami — show this chat id"
)


def _typing(telegram: Telegram, chat_id: str) -> None:
    action = getattr(telegram, "send_chat_action", None)
    if callable(action):
        try:
            action(chat_id, "typing")
        except NotifyError:
            pass


def _resolve_pr_key(state: dict, key: str) -> str | None:
    """Resolve a user-typed PR key case-insensitively to its tracked form."""
    known = list((state.get("prs") or {}).keys()) + list((state.get("alerts") or {}).keys())
    if key in known:
        return key
    lowered = key.lower()
    for candidate in known:
        if candidate.lower() == lowered:
            return candidate
    return None


def handle_commands(
    state: dict, telegram: Telegram, chat_id: str, messages: list[dict], login: str | None = None,
    config: dict | None = None,
) -> None:
    allowed = {str(chat_id)}
    now = time.time()
    for msg in messages:
        chat = ((msg.get("message") or {}).get("chat") or {})
        sender_chat = str(chat.get("id") or "")
        text = str(((msg.get("message") or {}).get("text") or "")).strip()
        if sender_chat not in allowed or not text:
            continue
        cmd = text.split()[0].lower().split("@")[0]
        if cmd in {"/help", "/start"}:
            telegram.send(chat_id, HELP_TEXT)
        elif cmd == "/ping":
            telegram.send(chat_id, f"pong — tgnotifier {__version__}")
        elif cmd == "/whoami":
            telegram.send(chat_id, f"chat_id: {sender_chat}")
        elif cmd == "/status":
            muted = float(state.get("muted_until") or 0) > now
            active = sum(
                1 for v in (state.get("alerts") or {}).values()
                if str(v.get("last_level") or "") in {"critical", "warning"}
            )
            last = state.get("last_sweep")
            last_text = (
                datetime.fromtimestamp(float(last), timezone.utc).isoformat()
                if last else "never"
            )
            last_error = state.get("last_error") or {}
            error_text = str(last_error.get("message") or "none")[:160]
            telegram.send(
                chat_id,
                f"tgnotifier {__version__}\n"
                f"watching {len(state.get('prs') or {})} PR(s)\n"
                f"active alarms: {active}\n"
                f"last sweep: {last_text}\n"
                f"last error: {error_text}\n"
                f"muted: {'yes' if muted else 'no'}",
            )
        elif cmd == "/ack":
            parts = text.split()
            alerts_state = state.setdefault("alerts", {})
            if len(parts) < 2:
                active = [
                    k for k, v in sorted(alerts_state.items())
                    if str(v.get("last_level") or "") in {"critical", "warning"}
                ]
                if active:
                    telegram.send(chat_id, "Active alarms:\n" + "\n".join(f"  - {k}" for k in active[:20]) + "\nUsage: /ack <repo>#<number>")
                else:
                    telegram.send(chat_id, "No active alarms to acknowledge.")
                continue
            key = _resolve_pr_key(state, parts[1])
            snap = (state.get("prs") or {}).get(key) if key else None
            if key is None or snap is None:
                telegram.send(chat_id, f"Unknown PR {parts[1]}. Use /prs to list tracked PRs.")
                continue
            record = alerts_state.setdefault(key, {})
            record["ack_fingerprint"] = fingerprint_snapshot(snap)
            telegram.send(chat_id, f"Acknowledged {key}.")
        elif cmd == "/snooze":
            parts = text.split()
            args_tail = parts[1:]
            key = next((p for p in args_tail if "#" in p), None)
            duration_token = next((p for p in args_tail if p != key), None)
            hours = parse_duration_token(duration_token) if duration_token else 24.0
            if key is None or hours is None:
                telegram.send(chat_id, "Usage: /snooze [duration] <repo>#<number> (e.g. /snooze 1d me/repo#12)")
                continue
            resolved = _resolve_pr_key(state, key)
            if resolved is None:
                telegram.send(chat_id, f"Unknown PR {key}. Use /prs to list tracked PRs.")
                continue
            key = resolved
            record = state.setdefault("alerts", {}).setdefault(key, {})
            record["snoozed_until"] = now + hours * 3600
            telegram.send(chat_id, f"Snoozed {key} for {hours:g} hour(s).")
        elif cmd == "/mute":
            hours = parse_mute_hours(text)
            if hours is None:
                telegram.send(chat_id, "Usage: /mute [hours|30m|2h|1d]")
                continue
            state["muted_until"] = now + hours * 3600
            telegram.send(chat_id, f"Muted for {hours:g} hour(s).")
        elif cmd == "/unmute":
            state["muted_until"] = 0
            telegram.send(chat_id, "Alerts resumed.")
        elif cmd == "/digest":
            if not login:
                telegram.send(chat_id, "Digest unavailable: login unknown.")
                continue
            _typing(telegram, chat_id)
            try:
                send_digest(state, login, chat_id, telegram, config=config)
            except NotifyError as exc:
                telegram.send(chat_id, f"Digest failed: {exc}")
        elif cmd == "/prs":
            _typing(telegram, chat_id)
            prs = state.get("prs") or {}
            if not prs:
                telegram.send(chat_id, "No open PRs tracked yet.")
            else:
                lines = [f"{k} [{v.get('status')}] {v.get('title')}" for k, v in sorted(prs.items())]
                telegram.send(chat_id, "\n".join(lines[:20]))
        elif cmd.startswith("/"):
            telegram.send(chat_id, f"Unknown command {cmd}. Use /help.")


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
    parser.add_argument("--digest", action="store_true", help="send one morning-digest message and exit")
    parser.add_argument("--config", help="config file path (default: tgnotifier.toml if present)")
    parser.add_argument("--stale-days", type=float, default=None, help="days without activity before a PR is stale (overrides config; default 7)")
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
        cfg = load_config(Path(args.config) if args.config else None)
    except NotifyError as exc:
        print(f"tgnotifier: {exc}", file=sys.stderr)
        return 2
    effective_stale = args.stale_days if args.stale_days is not None else float(cfg.get("stale_days") or 7)
    if effective_stale < 0:
        print("tgnotifier: --stale-days cannot be negative", file=sys.stderr)
        return 2
    cfg["stale_days"] = effective_stale
    allowed_chats = {
        str(rule["chat_id"]) for rule in (cfg.get("rules") or {}).values() if rule.get("chat_id")
    }

    state = load_state(state_path)
    state["stale_days"] = effective_stale
    if state.get("load_warning"):
        if notify_warning(state, telegram, args.chat_id, "corrupt-state", str(state["load_warning"])):
            state["load_warning"] = None

    try:
        login = current_login()
    except NotifyError as exc:
        state["last_error"] = {"message": str(exc), "at": time.time()}
        notify_warning(state, telegram, args.chat_id, "gh-auth", f"GitHub login failed: {exc}")
        try:
            save_state(state_path, state)
        except OSError:
            pass
        print(f"tgnotifier: {exc}", file=sys.stderr)
        return 2

    if args.digest:
        try:
            send_digest(state, login, args.chat_id, telegram, stale_days=effective_stale, config=cfg)
            save_state(state_path, state)
        except NotifyError as exc:
            print(f"tgnotifier: {exc}", file=sys.stderr)
            return 2
        return 0

    if not args.once:
        try:
            telegram.set_my_commands()
        except NotifyError as exc:
            print(f"tgnotifier: warning: could not register commands: {exc}", file=sys.stderr)

    while True:
        try:
            # Drain Telegram commands between sweeps.
            updates = telegram.updates(offset=state.get("offset"), timeout_poll=0)
            if updates:
                process_updates(
                    state, telegram, args.chat_id, updates, login=login,
                    allowed_chats=allowed_chats, config=cfg,
                )
            sent, _lines = sweep_once(state, login, args.chat_id, telegram, config=cfg)
            save_state(state_path, state)
            if sent:
                print(f"[{datetime.now(timezone.utc).isoformat()}] sent {sent} alert(s)")
        except NotifyError as exc:
            state["last_error"] = {"message": str(exc), "at": time.time()}
            notify_warning(state, telegram, args.chat_id, "runtime", str(exc))
            print(f"tgnotifier: {exc}", file=sys.stderr)
        if args.once:
            return 0
        time.sleep(max(10, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
