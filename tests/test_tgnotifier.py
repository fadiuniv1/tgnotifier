import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tgnotifier as tg


def sample_pr(number=1, title="Fix thing", checks=None, **overrides):
    pr = {
        "number": number,
        "title": title,
        "url": f"https://github.com/me/repo/pull/{number}",
        "isDraft": False,
        "reviewDecision": "",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "updatedAt": "2026-12-06T00:00:00Z",
        "statusCheckRollup": checks or [],
    }
    pr.update(overrides)
    return pr


class FakeTelegram:
    def __init__(self):
        self.sent = []

    def send(self, chat_id, text):
        self.sent.append((chat_id, text))


class TestClassify(unittest.TestCase):
    def test_clean_is_mergeable(self):
        self.assertEqual(tg.classify(sample_pr()), "mergeable")

    def test_failing_check_needs_attention(self):
        pr = sample_pr(checks=[{"name": "test", "status": "COMPLETED", "conclusion": "FAILURE"}])
        self.assertEqual(tg.classify(pr), "needs-attention")

    def test_draft_wins(self):
        pr = sample_pr(isDraft=True)
        self.assertEqual(tg.classify(pr), "draft")


class TestSweep(unittest.TestCase):
    def test_new_pr_alerts_once_then_silent(self):
        state = tg.load_state(Path(tempfile.mktemp()))
        fake = FakeTelegram()
        with patch.object(tg, "open_prs", return_value=[sample_pr()]):
            sent, _ = tg.sweep_once(state, "me", "123", fake)
        self.assertEqual(sent, 1)
        self.assertEqual(len(fake.sent), 1)

        fake2 = FakeTelegram()
        with patch.object(tg, "open_prs", return_value=[sample_pr()]):
            sent2, _ = tg.sweep_once(state, "me", "123", fake2)
        self.assertEqual(sent2, 0)
        self.assertEqual(fake2.sent, [])

    def test_check_failure_alerts_with_changed_checks(self):
        state = tg.load_state(Path(tempfile.mktemp()))
        fake = FakeTelegram()
        with patch.object(tg, "open_prs", return_value=[sample_pr()]):
            tg.sweep_once(state, "me", "123", fake)
        failing = sample_pr(checks=[{"name": "test", "status": "COMPLETED", "conclusion": "FAILURE"}])
        fake2 = FakeTelegram()
        with patch.object(tg, "open_prs", return_value=[failing]):
            sent, lines = tg.sweep_once(state, "me", "123", fake2)
        self.assertEqual(sent, 1)
        self.assertIn("checks:", lines[0])

    def test_muted_suppresses_alerts_but_updates_state(self):
        state = tg.load_state(Path(tempfile.mktemp()))
        state["muted_until"] = 9999999999
        fake = FakeTelegram()
        with patch.object(tg, "open_prs", return_value=[sample_pr()]):
            sent, _ = tg.sweep_once(state, "me", "123", fake)
        self.assertEqual(sent, 0)
        self.assertEqual(fake.sent, [])
        self.assertIn("me#1", state["prs"])


class TestCommands(unittest.TestCase):
    def test_status_from_allowlisted_chat(self):
        state = {"prs": {"me#1": {"status": "waiting", "title": "x"}}, "muted_until": 0}
        fake = FakeTelegram()
        msgs = [{"message": {"chat": {"id": 123}, "text": "/status"}}]
        tg.handle_commands(state, fake, "123", msgs)
        self.assertEqual(len(fake.sent), 1)
        self.assertIn("tgnotifier", fake.sent[0][1])

    def test_ignores_other_chat(self):
        state = {"prs": {}, "muted_until": 0}
        fake = FakeTelegram()
        msgs = [{"message": {"chat": {"id": 999}, "text": "/status"}}]
        tg.handle_commands(state, fake, "123", msgs)
        self.assertEqual(fake.sent, [])


class TestState(unittest.TestCase):
    def test_corrupt_state_resets(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "s.json"
            p.write_text("{not json", encoding="utf-8")
            state = tg.load_state(p)
            self.assertEqual(state["prs"], {})


if __name__ == "__main__":
    unittest.main()
