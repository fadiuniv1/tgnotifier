"""End-to-end test with fake `gh` and fake Telegram servers.

Runs the real CLI as a subprocess against a local HTTP server that
pretends to be the Telegram Bot API, and a fake `gh` executable shim
that returns canned GraphQL data. No network beyond loopback, no tokens.
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "tgnotifier.py"

RECORDS = []
_counter = {"n": 0}


class FakeTelegramHandler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 - stdlib naming
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        params = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
        RECORDS.append((self.path, params))
        if self.path.endswith("getUpdates"):
            result = []
        elif self.path.endswith("sendMessage"):
            _counter["n"] += 1
            result = {"message_id": _counter["n"]}
        elif self.path.endswith("editMessageText"):
            result = {"message_id": 1}
        else:
            result = {}
        body = json.dumps({"ok": True, "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # keep test output clean
        pass


def _pr(number, title, checks=None):
    return {
        "number": number,
        "title": title,
        "url": f"https://github.com/demo/repo/pull/{number}",
        "isDraft": False,
        "reviewDecision": "",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "updatedAt": "2026-12-07T00:00:00Z",
        "statusCheckRollup": {
            "contexts": {
                "nodes": [
                    {"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "FAILURE"},
                ]
                if checks == "fail"
                else [
                    {"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"},
                ]
            }
        },
    }


PAYLOAD = {
    "data": {
        "viewer": {
            "repositories": {
                "pageInfo": {"hasNextPage": False},
                "nodes": [
                    {
                        "nameWithOwner": "demo/repo",
                        "pullRequests": {
                            "pageInfo": {"hasNextPage": False},
                            "nodes": [_pr(7, "Broken build", "fail"), _pr(8, "Clean work")],
                        },
                    }
                ],
            }
        },
        "authored": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [
                {**_pr(7, "Broken build", "fail"), "repository": {"nameWithOwner": "demo/repo", "isPrivate": False}},
            ],
        },
    }
}

FAKE_GH = r"""
import json, pathlib, sys
here = pathlib.Path(__file__).resolve().parent
args = sys.argv[1:]
if args[:2] == ["api", "user"]:
    print("demo-user")
elif "graphql" in " ".join(args):
    print((here / "fake_gh.json").read_text(encoding="utf-8"))
else:
    print("{}")
"""


class TestFakeE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeTelegramHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        RECORDS.clear()
        _counter["n"] = 0
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        bindir = root / "bin"
        bindir.mkdir()
        (bindir / "fake_gh.json").write_text(json.dumps(PAYLOAD), encoding="utf-8")
        (bindir / "fake_gh.py").write_text(FAKE_GH, encoding="utf-8")
        if os.name == "nt":
            (bindir / "gh.cmd").write_text(
                f'@"{sys.executable}" "%~dp0fake_gh.py" %*\r\n', encoding="utf-8"
            )
        else:
            shim = bindir / "gh"
            shim.write_text(f"#!{sys.executable}\n" + FAKE_GH, encoding="utf-8")
            shim.chmod(0o755)
        self.env = dict(os.environ)
        self.env["PATH"] = str(bindir) + os.pathsep + self.env.get("PATH", "")
        self.env["TELEGRAM_BOT_TOKEN"] = "test-token"
        self.env["TGNOTIFIER_API_BASE"] = f"http://127.0.0.1:{self.port}/bot{{token}}"
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"
        self.state = root / "state.json"

    def run_cli(self, *extra):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--chat-id", "12345", "--state", str(self.state), *extra],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=self.env, cwd=self.tmp.name, timeout=60, check=False,
        )

    def sent_messages(self):
        return [params for path, params in RECORDS if path.endswith("sendMessage")]

    def test_sweep_then_silent_then_digest(self):
        first = self.run_cli("--once")
        self.assertEqual(first.returncode, 0, first.stderr)
        sent = self.sent_messages()
        self.assertEqual(len(sent), 2)  # failing + clean; authored duplicate deduped
        critical = [m for m in sent if "CRITICAL" in m.get("text", "")]
        self.assertEqual(len(critical), 1)
        self.assertIn("demo/repo#7", critical[0]["text"])
        self.assertIn("Broken build", critical[0]["text"])
        self.assertEqual(critical[0].get("parse_mode"), "HTML")
        markup = json.loads(critical[0]["reply_markup"])
        buttons = [b for row in markup["inline_keyboard"] for b in row]
        self.assertTrue(any(b.get("text") == "Ack" for b in buttons))

        second = self.run_cli("--once")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(len(self.sent_messages()), 2)  # silent: nothing changed

        digest = self.run_cli("--digest")
        self.assertEqual(digest.returncode, 0, digest.stderr)
        sent = self.sent_messages()
        self.assertEqual(len(sent), 3)
        self.assertIn("Morning digest", sent[-1]["text"])
        self.assertIn("Needs attention (1)", sent[-1]["text"])


if __name__ == "__main__":
    unittest.main()
