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
        "repo": "me/repo",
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
        self.edits = []
        self.callbacks = []
        self.actions = []

    def send(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text, kwargs))
        return {"message_id": len(self.sent)}

    def edit_message(self, chat_id, message_id, text, **kwargs):
        self.edits.append((chat_id, message_id, text, kwargs))
        return {"message_id": message_id}

    def answer_callback(self, callback_id, text=None):
        self.callbacks.append((callback_id, text))

    def send_chat_action(self, chat_id, action="typing"):
        self.actions.append((chat_id, action))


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
        with patch.object(tg, "fetch_prs", return_value=[sample_pr()]):
            sent, _ = tg.sweep_once(state, "me", "123", fake)
        self.assertEqual(sent, 1)
        self.assertEqual(len(fake.sent), 1)

        fake2 = FakeTelegram()
        with patch.object(tg, "fetch_prs", return_value=[sample_pr()]):
            sent2, _ = tg.sweep_once(state, "me", "123", fake2)
        self.assertEqual(sent2, 0)
        self.assertEqual(fake2.sent, [])

    def test_check_failure_alerts_with_changed_checks(self):
        state = tg.load_state(Path(tempfile.mktemp()))
        fake = FakeTelegram()
        with patch.object(tg, "fetch_prs", return_value=[sample_pr()]):
            tg.sweep_once(state, "me", "123", fake)
        failing = sample_pr(checks=[{"name": "test", "status": "COMPLETED", "conclusion": "FAILURE"}])
        fake2 = FakeTelegram()
        with patch.object(tg, "fetch_prs", return_value=[failing]):
            sent, lines = tg.sweep_once(state, "me", "123", fake2)
        self.assertEqual(sent, 1)
        self.assertIn("checks:", lines[0])

    def test_muted_suppresses_alerts_but_updates_state(self):
        state = tg.load_state(Path(tempfile.mktemp()))
        state["muted_until"] = 9999999999
        fake = FakeTelegram()
        with patch.object(tg, "fetch_prs", return_value=[sample_pr()]):
            sent, _ = tg.sweep_once(state, "me", "123", fake)
        self.assertEqual(sent, 0)
        self.assertEqual(fake.sent, [])
        self.assertIn("me/repo#1", state["prs"])


class TestCommands(unittest.TestCase):
    def test_status_from_allowlisted_chat(self):
        state = {"prs": {"me/repo#1": {"status": "waiting", "title": "x"}}, "muted_until": 0}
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
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "s.json"
            p.write_text("{not json", encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                state = tg.load_state(p)
            self.assertEqual(state["prs"], {})
            self.assertIn("warning", err.getvalue())
            self.assertIn("s.json", err.getvalue())


class TestRepoKeys(unittest.TestCase):
    def test_same_number_in_two_repos_does_not_collide(self):
        state = tg.load_state(Path(tempfile.mktemp()))
        fake = FakeTelegram()
        prs = [sample_pr(1, "A", repo="me/a"), sample_pr(1, "B", repo="me/b")]
        with patch.object(tg, "fetch_prs", return_value=prs):
            sent, lines = tg.sweep_once(state, "me", "123", fake)
        self.assertEqual(sent, 2)  # two alerts, one batched Telegram message
        self.assertIn("me/a#1", state["prs"])
        self.assertIn("me/b#1", state["prs"])
        self.assertEqual(len(fake.sent), 2)
        joined = " ".join(m[1] for m in fake.sent)
        self.assertIn("me/a#1", joined)
        self.assertIn("me/b#1", joined)

    def test_parse_graphql_dedupes_and_skips_private_authored(self):
        def node(num, repo, private=False):
            return {
                "number": num, "title": f"PR{num}", "url": "u", "isDraft": False,
                "reviewDecision": "", "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN", "updatedAt": "",
                "repository": {"nameWithOwner": repo, "isPrivate": private},
            }

        data = {
            "viewer": {"repositories": {"nodes": [
                {"nameWithOwner": "me/owned", "pullRequests": {"nodes": [node(2, "me/owned")]}},
            ]}},
            "authored": {"nodes": [node(2, "me/owned"), node(3, "other/pub"), node(4, "other/priv", private=True)]},
        }
        prs = tg.parse_prs_graphql(data)
        keys = [f"{p['repo']}#{p['number']}" for p in prs]
        self.assertEqual(keys, ["me/owned#2", "other/pub#3"])


class TestDigest(unittest.TestCase):
    NOW = None

    def setUp(self):
        from datetime import datetime, timezone
        self.NOW = datetime(2026, 12, 7, tzinfo=timezone.utc)

    def test_empty_digest_is_all_quiet(self):
        text = tg.build_digest([], now=self.NOW)
        self.assertIn("All quiet", text)

    def test_digest_groups_needs_stale_and_mergeable(self):
        failing = sample_pr(1, "Broken", checks=[{"name": "test", "status": "COMPLETED", "conclusion": "FAILURE"}], updatedAt="2026-12-07T00:00:00Z")
        clean = sample_pr(2, "Good", updatedAt="2026-12-07T00:00:00Z")
        old = sample_pr(3, "Old", updatedAt="2026-11-20T00:00:00Z")
        text = tg.build_digest([failing, clean, old], now=self.NOW, stale_days=7)
        self.assertIn("Needs attention (1)", text)
        self.assertIn("failing: test", text)
        self.assertIn("Mergeable (1)", text)
        self.assertIn("Stale >=7 days (1)", text)
        self.assertIn("17d quiet", text)

    def test_digest_command_sends_summary(self):
        state = {"prs": {}, "muted_until": 0}
        fake = FakeTelegram()
        msgs = [{"message": {"chat": {"id": 123}, "text": "/digest"}}]
        with patch.object(tg, "fetch_prs", return_value=[sample_pr()]):
            tg.handle_commands(state, fake, "123", msgs, login="me")
        self.assertEqual(len(fake.sent), 1)
        self.assertIn("Morning digest", fake.sent[0][1])
        self.assertIn("me/repo#1", state["prs"])


class TestTruncationWarnings(unittest.TestCase):
    def test_warns_on_each_truncated_connection(self):
        import contextlib
        import io

        data = {
            "viewer": {"repositories": {
                "pageInfo": {"hasNextPage": True},
                "nodes": [{"nameWithOwner": "me/big", "pullRequests": {"pageInfo": {"hasNextPage": True}, "nodes": []}}],
            }},
            "authored": {"pageInfo": {"hasNextPage": True}, "nodes": []},
        }
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            tg._warn_truncation(data)
        out = err.getvalue()
        self.assertIn("100 owned repositories", out)
        self.assertIn("me/big", out)
        self.assertIn("authored search", out)

    def test_no_warning_when_complete(self):
        import contextlib
        import io

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            tg._warn_truncation({"viewer": {"repositories": {"pageInfo": {"hasNextPage": False}, "nodes": []}}, "authored": {"pageInfo": {"hasNextPage": False}}})
        self.assertEqual(err.getvalue(), "")


class TestAtomicState(unittest.TestCase):
    def test_save_load_roundtrip_leaves_no_temp(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            state = {"version": tg.STATE_VERSION, "prs": {"me/repo#1": {"status": "waiting"}}, "muted_until": 0, "offset": 5}
            tg.save_state(path, state)
            loaded = tg.load_state(path)
            self.assertEqual(loaded["prs"]["me/repo#1"]["status"], "waiting")
            self.assertEqual([p.name for p in Path(td).iterdir()], ["state.json"])


class TestMuteParsing(unittest.TestCase):
    def test_suffixes(self):
        self.assertEqual(tg.parse_mute_hours("/mute"), 1.0)
        self.assertEqual(tg.parse_mute_hours("/mute 2"), 2.0)
        self.assertEqual(tg.parse_mute_hours("/mute 2h"), 2.0)
        self.assertEqual(tg.parse_mute_hours("/mute 30m"), 0.5)
        self.assertEqual(tg.parse_mute_hours("/mute 1d"), 24.0)

    def test_invalid_durations(self):
        self.assertIsNone(tg.parse_mute_hours("/mute soon"))
        self.assertIsNone(tg.parse_mute_hours("/mute 0"))
        self.assertIsNone(tg.parse_mute_hours("/mute -2h"))

    def test_invalid_mute_changes_nothing(self):
        state = {"prs": {}, "muted_until": 0}
        fake = FakeTelegram()
        msgs = [{"message": {"chat": {"id": 123}, "text": "/mute soon"}}]
        tg.handle_commands(state, fake, "123", msgs)
        self.assertEqual(state["muted_until"], 0)
        self.assertIn("Usage:", fake.sent[0][1])

    def test_offset_advances_when_reply_fails(self):
        class RaisingTelegram:
            def send(self, chat_id, text, **kwargs):
                raise tg.NotifyError("down")

        state = {"prs": {}, "muted_until": 0, "offset": None}
        msgs = [{"update_id": 41, "message": {"chat": {"id": 123}, "text": "/status"}}]
        tg.process_updates(state, RaisingTelegram(), "123", msgs)
        self.assertEqual(state["offset"], 42)


class TestAlertRetry(unittest.TestCase):
    def test_failed_send_does_not_advance_state(self):
        state = tg.load_state(Path(tempfile.mktemp()))

        class RaisingTelegram:
            def send(self, chat_id, text, **kwargs):
                raise tg.NotifyError("down")

        with patch.object(tg, "fetch_prs", return_value=[sample_pr()]):
            with self.assertRaises(tg.NotifyError):
                tg.sweep_once(state, "me", "123", RaisingTelegram())
        self.assertEqual(state["prs"], {})

        fake = FakeTelegram()
        with patch.object(tg, "fetch_prs", return_value=[sample_pr()]):
            sent, _ = tg.sweep_once(state, "me", "123", fake)
        self.assertEqual(sent, 1)
        self.assertIn("me/repo#1", state["prs"])


class TestAlarmEngine(unittest.TestCase):
    NOW = 1767225600.0  # 2026-01-01T00:00:00Z

    def decide(self, pr, old=None, records=None, now=None):
        return tg.decide_alerts(
            [pr], old or {}, records or {}, {}, now or self.NOW,
            stale_days=7, login="me",
        )

    def test_new_failing_pr_is_critical(self):
        pr = sample_pr(checks=[{"name": "t", "status": "COMPLETED", "conclusion": "FAILURE"}], updatedAt="2025-12-31T00:00:00Z")
        alerts, current = self.decide(pr)
        self.assertEqual(alerts[0]["level"], "critical")

    def test_stale_warning_then_no_immediate_repeat(self):
        pr = sample_pr(updatedAt="2025-12-20T00:00:00Z")  # 12 days before NOW
        alerts, current = self.decide(pr)
        self.assertEqual(alerts[0]["level"], "warning")
        fp = tg.fingerprint_snapshot(current["me/repo#1"])
        records = {"me/repo#1": {"fingerprint": fp, "last_level": "warning", "last_sent": self.NOW}}
        alerts2, _ = self.decide(pr, old=current, records=records, now=self.NOW + 3600)
        self.assertEqual(alerts2, [])

    def test_stale_escalates_to_critical_at_30d(self):
        pr = sample_pr(updatedAt="2025-11-20T00:00:00Z")
        alerts, _ = self.decide(pr)
        self.assertEqual(alerts[0]["level"], "critical")

    def test_ack_suppresses_until_fingerprint_changes(self):
        pr = sample_pr(checks=[{"name": "t", "status": "COMPLETED", "conclusion": "FAILURE"}], updatedAt="2025-12-31T00:00:00Z")
        _alerts, current = self.decide(pr)
        records = {"me/repo#1": {"ack_fingerprint": tg.fingerprint_snapshot(current["me/repo#1"]), "last_level": "critical", "last_sent": self.NOW}}
        alerts2, _ = self.decide(pr, old=current, records=records, now=self.NOW + 7200)
        self.assertEqual(alerts2, [])

    def test_snooze_suppresses(self):
        pr = sample_pr(checks=[{"name": "t", "status": "COMPLETED", "conclusion": "FAILURE"}])
        records = {"me/repo#1": {"snoozed_until": self.NOW + 86400}}
        alerts, _ = self.decide(pr, records=records)
        self.assertEqual(alerts, [])

    def test_ack_and_snooze_commands(self):
        state = {
            "prs": {"me/repo#1": tg.snapshot(sample_pr())},
            "alerts": {},
            "muted_until": 0,
        }
        fake = FakeTelegram()
        tg.handle_commands(state, fake, "123", [{"message": {"chat": {"id": 123}, "text": "/ack me/repo#1"}}])
        self.assertIn("ack_fingerprint", state["alerts"]["me/repo#1"])
        tg.handle_commands(state, fake, "123", [{"message": {"chat": {"id": 123}, "text": "/snooze 2h me/repo#1"}}])
        self.assertGreater(state["alerts"]["me/repo#1"]["snoozed_until"], 0)
        self.assertIn("Snoozed", fake.sent[-1][1])


class TestRichReplies(unittest.TestCase):
    def test_alerts_are_escaped_html_with_buttons(self):
        state = tg.load_state(Path(tempfile.mktemp()))
        fake = FakeTelegram()
        pr = sample_pr(title="<b>evil</b> & stuff")
        with patch.object(tg, "fetch_prs", return_value=[pr]):
            tg.sweep_once(state, "me", "123", fake)
        _chat, text, kwargs = fake.sent[0]
        self.assertIn("&lt;b&gt;evil&lt;/b&gt;", text)
        self.assertNotIn("<b>evil</b>", text)
        self.assertEqual(kwargs.get("parse_mode"), "HTML")
        buttons = kwargs["reply_markup"]["inline_keyboard"]
        flat = [b for row in buttons for b in row]
        self.assertTrue(any(b.get("text") == "Ack" for b in flat))
        self.assertTrue(any(b.get("text") == "Open PR" for b in flat))

    def test_status_change_edits_instead_of_sending(self):
        state = tg.load_state(Path(tempfile.mktemp()))
        fake = FakeTelegram()
        with patch.object(tg, "fetch_prs", return_value=[sample_pr()]):
            tg.sweep_once(state, "me", "123", fake)
        self.assertEqual(len(fake.sent), 1)
        failing = sample_pr(checks=[{"name": "t", "status": "COMPLETED", "conclusion": "FAILURE"}])
        with patch.object(tg, "fetch_prs", return_value=[failing]):
            tg.sweep_once(state, "me", "123", fake)
        self.assertEqual(len(fake.sent), 1)
        self.assertEqual(len(fake.edits), 1)
        self.assertIn("CRITICAL", fake.edits[0][2])

    def test_callback_ack_edits_message_and_answers(self):
        key = "me/repo#1"
        alias = tg.callback_alias(key)
        state = {
            "prs": {key: tg.snapshot(sample_pr())},
            "alerts": {key: {"last_text": "<b>hi</b>", "last_level": "critical"}},
            "callback_map": {alias: key},
            "repo_snoozed_until": {},
        }
        fake = FakeTelegram()
        updates = [{
            "update_id": 7,
            "callback_query": {
                "id": "cb1",
                "data": f"ack:{alias}",
                "message": {"message_id": 42, "chat": {"id": 123}},
            },
        }]
        tg.process_updates(state, fake, "123", updates)
        self.assertEqual(state["alerts"][key]["ack_fingerprint"], tg.fingerprint_snapshot(state["prs"][key]))
        self.assertEqual(fake.callbacks, [("cb1", "Acknowledged")])
        self.assertEqual(fake.edits[0][1], 42)
        self.assertIn("ACKED", fake.edits[0][2])
        self.assertEqual(state["offset"], 8)

    def test_callback_from_other_chat_ignored(self):
        key = "me/repo#1"
        alias = tg.callback_alias(key)
        state = {
            "prs": {key: tg.snapshot(sample_pr())},
            "alerts": {},
            "callback_map": {alias: key},
            "repo_snoozed_until": {},
        }
        fake = FakeTelegram()
        updates = [{
            "update_id": 7,
            "callback_query": {
                "id": "cb1",
                "data": f"ack:{alias}",
                "message": {"message_id": 42, "chat": {"id": 999}},
            },
        }]
        tg.process_updates(state, fake, "123", updates)
        self.assertEqual(fake.callbacks, [])
        self.assertEqual(state.get("alerts"), {})

    def test_help_unknown_and_bot_suffix_commands(self):
        state = {"prs": {}, "alerts": {}, "muted_until": 0}
        fake = FakeTelegram()
        tg.handle_commands(state, fake, "123", [{"message": {"chat": {"id": 123}, "text": "/help"}}])
        self.assertIn("/digest", fake.sent[-1][1])
        tg.handle_commands(state, fake, "123", [{"message": {"chat": {"id": 123}, "text": "/bogus"}}])
        self.assertIn("Unknown command", fake.sent[-1][1])
        tg.handle_commands(state, fake, "123", [{"message": {"chat": {"id": 123}, "text": "/ping@tgnotifier_bot"}}])
        self.assertIn("pong", fake.sent[-1][1])


class TestToolWarnings(unittest.TestCase):
    def test_warning_throttled_per_type_per_day(self):
        state = {"warnings": {}}
        fake = FakeTelegram()
        self.assertTrue(tg.notify_warning(state, fake, "123", "truncation", "cut off", now_ts=1000.0))
        self.assertFalse(tg.notify_warning(state, fake, "123", "truncation", "again", now_ts=2000.0))
        self.assertTrue(tg.notify_warning(state, fake, "123", "gh-auth", "expired", now_ts=2000.0))
        self.assertTrue(tg.notify_warning(state, fake, "123", "truncation", "next day", now_ts=1000.0 + 86400))
        self.assertIn("warning [truncation]", fake.sent[0][1])

    def test_sweep_routes_truncation_warning(self):
        def fake_fetch(login, warnings_out=None):
            if warnings_out is not None:
                warnings_out.append("more than 100 owned repositories")
            return [sample_pr()]

        state = tg.load_state(Path(tempfile.mktemp()))
        fake = FakeTelegram()
        with patch.object(tg, "fetch_prs", side_effect=fake_fetch):
            tg.sweep_once(state, "me", "123", fake)
        texts = [m[1] for m in fake.sent]
        self.assertTrue(any("warning [truncation]" in x for x in texts))
        self.assertIn("truncation", state["warnings"])

    def test_status_shows_last_error(self):
        state = {"prs": {}, "alerts": {}, "muted_until": 0, "last_error": {"message": "gh down", "at": 1}}
        fake = FakeTelegram()
        tg.handle_commands(state, fake, "123", [{"message": {"chat": {"id": 123}, "text": "/status"}}])
        self.assertIn("last error: gh down", fake.sent[0][1])


class TestConfig(unittest.TestCase):
    def write_cfg(self, text):
        fd, path = tempfile.mkstemp(suffix=".toml")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        return path

    def test_parse_full_config(self):
        path = self.write_cfg(
            'quiet_hours = "22:00-08:00"\n'
            'stale_days = 3\n'
            'repos = ["me/a"]\n'
            '[[watch]]\n'
            'repo = "me/a"\n'
            'stale_days = 14\n'
            'chat_id = "999"\n'
        )
        cfg = tg.load_config(path)
        self.assertEqual(cfg["quiet_hours"], (22 * 60, 8 * 60))
        self.assertEqual(cfg["stale_days"], 3.0)
        self.assertEqual(cfg["repos"], {"me/a"})
        self.assertEqual(cfg["rules"]["me/a"]["chat_id"], "999")
        self.assertEqual(cfg["rules"]["me/a"]["stale_days"], 14.0)

    def test_invalid_configs_raise(self):
        for text in ['quiet_hours = "25:00-08:00"', 'quiet_hours = "soon"', '[[watch]]\nstale_days = 3', 'repos = "me/a"']:
            with self.assertRaises(tg.NotifyError):
                tg.load_config(self.write_cfg(text))

    def test_quiet_window_wraps_midnight(self):
        window = (22 * 60, 8 * 60)
        self.assertTrue(tg._quiet_at(23 * 60, window))
        self.assertTrue(tg._quiet_at(3 * 60, window))
        self.assertFalse(tg._quiet_at(12 * 60, window))
        self.assertFalse(tg._quiet_at(8 * 60, window))

    def test_quiet_suppresses_warning_but_not_critical(self):
        warn_pr = sample_pr(updatedAt="2025-12-20T00:00:00Z")  # stale ~12d, clean checks
        alerts, _ = tg.decide_alerts([warn_pr], {}, {}, {}, tg.time.mktime((2026, 1, 1, 12, 0, 0, 0, 0, -1)), stale_days=7, login="me", quiet=True)
        self.assertEqual(alerts, [])
        crit_pr = sample_pr(number=2, checks=[{"name": "t", "status": "COMPLETED", "conclusion": "FAILURE"}])
        alerts, _ = tg.decide_alerts([crit_pr], {}, {}, {}, 1767225600.0, stale_days=7, login="me", quiet=True)
        self.assertEqual(alerts[0]["level"], "critical")

    def test_per_repo_stale_override(self):
        pr = sample_pr(updatedAt="2025-12-20T00:00:00Z")  # 12d before epoch below
        alerts, _ = tg.decide_alerts([pr], {}, {}, {}, 1767225600.0, stale_days=7, login="me", stale_by_repo={"me/repo": 30})
        self.assertEqual(alerts[0]["level"], "info")

    def test_sweep_routes_alert_to_rule_chat(self):
        state = tg.load_state(Path(tempfile.mktemp()))
        fake = FakeTelegram()
        cfg = {"quiet_hours": None, "stale_days": 7.0, "repos": None,
               "rules": {"me/repo": {"chat_id": "999"}}}
        with patch.object(tg, "fetch_prs", return_value=[sample_pr()]):
            tg.sweep_once(state, "me", "123", fake, config=cfg)
        self.assertEqual(fake.sent[0][0], "999")

    def test_sweep_repos_allowlist_filters(self):
        state = tg.load_state(Path(tempfile.mktemp()))
        fake = FakeTelegram()
        cfg = {"quiet_hours": None, "stale_days": 7.0, "repos": {"other/repo"}, "rules": {}}
        with patch.object(tg, "fetch_prs", return_value=[sample_pr()]):
            sent, _ = tg.sweep_once(state, "me", "123", fake, config=cfg)
        self.assertEqual(sent, 0)
        self.assertEqual(state["prs"], {})


class TestWatchers(unittest.TestCase):
    NOW = 1767225600.0

    def cfg(self, **kw):
        base = {"quiet_hours": None, "stale_days": 7.0, "repos": None, "rules": {}, "uptime": [], "logwatch": []}
        base.update(kw)
        return base

    def test_uptime_down_alerts_once_then_repeats_after_cooldown(self):
        state = tg.load_state(Path(tempfile.mktemp()))
        fake = FakeTelegram()
        cfg = self.cfg(uptime=[{"name": "site", "url": "https://example.com", "expected": 200}])
        with patch.object(tg, "fetch_url_status", return_value=500), patch.object(tg, "cert_days_remaining", return_value=90):
            self.assertEqual(tg.run_watchers(state, cfg, fake, "123", self.NOW), 1)
            self.assertEqual(tg.run_watchers(state, cfg, fake, "123", self.NOW + 60), 0)
            self.assertEqual(tg.run_watchers(state, cfg, fake, "123", self.NOW + 3601), 1)
        self.assertIn("UP site", fake.sent[0][1])

    def test_uptime_ok_first_sight_is_silent(self):
        state = tg.load_state(Path(tempfile.mktemp()))
        fake = FakeTelegram()
        cfg = self.cfg(uptime=[{"name": "site", "url": "http://example.com", "expected": 200}])
        with patch.object(tg, "fetch_url_status", return_value=200):
            self.assertEqual(tg.run_watchers(state, cfg, fake, "123", self.NOW), 0)

    def test_cert_expiry_warning(self):
        state = tg.load_state(Path(tempfile.mktemp()))
        fake = FakeTelegram()
        cfg = self.cfg(uptime=[{"name": "site", "url": "https://example.com", "expected": 200}])
        with patch.object(tg, "fetch_url_status", return_value=200), patch.object(tg, "cert_days_remaining", return_value=10):
            self.assertEqual(tg.run_watchers(state, cfg, fake, "123", self.NOW), 1)
        self.assertIn("CERT site", fake.sent[-1][1])
        self.assertIn("expires in 10", fake.sent[-1][1])

    def test_logwatch_baselines_then_alerts_on_new_matches(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "app.log"
            log.write_text("ERROR old\n", encoding="utf-8")
            state = tg.load_state(Path(tempfile.mktemp()))
            fake = FakeTelegram()
            cfg = self.cfg(logwatch=[{"name": "app", "path": str(log), "keyword": "ERROR", "ignore_case": False, "threshold": 1}])
            self.assertEqual(tg.run_watchers(state, cfg, fake, "123", self.NOW), 0)  # baseline
            with log.open("a", encoding="utf-8") as f:
                f.write("INFO ok\nERROR new\n")
            self.assertEqual(tg.run_watchers(state, cfg, fake, "123", self.NOW + 10), 1)
            self.assertIn("LOG app", fake.sent[-1][1])
            self.assertEqual(tg.run_watchers(state, cfg, fake, "123", self.NOW + 20), 0)


    def test_logwatch_muted_alert_fires_after_unmute(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "app.log"
            log.write_text("ok\n", encoding="utf-8")
            state = tg.load_state(Path(tempfile.mktemp()))
            state["muted_until"] = 2000.0
            fake = FakeTelegram()
            cfg = {"quiet_hours": None, "stale_days": 7.0, "repos": None, "rules": {},
                   "uptime": [], "logwatch": [{"name": "app", "path": str(log), "keyword": "ERROR", "ignore_case": False, "threshold": 1}]}
            self.assertEqual(tg.run_watchers(state, cfg, fake, "123", 1000.0), 0)  # baseline
            with log.open("a", encoding="utf-8") as f:
                f.write("ERROR new\n")
            self.assertEqual(tg.run_watchers(state, cfg, fake, "123", 1100.0), 0)  # muted
            state["muted_until"] = 0
            self.assertEqual(tg.run_watchers(state, cfg, fake, "123", 1200.0), 1)

    def test_config_parses_watchers(self):
        fd, path = tempfile.mkstemp(suffix=".toml")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write('[[uptime]]\nname = "site"\nurl = "https://example.com"\nexpected = 200\n'
                    '[[logwatch]]\nname = "app"\npath = "/var/log/app.log"\nkeyword = "ERROR"\n')
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        cfg = tg.load_config(path)
        self.assertEqual(cfg["uptime"][0]["name"], "site")
        self.assertEqual(cfg["logwatch"][0]["keyword"], "ERROR")


class TestWatcherSuppression(unittest.TestCase):
    def test_muted_down_alert_fires_after_unmute(self):
        state = tg.load_state(Path(tempfile.mktemp()))
        state["muted_until"] = 2000.0
        fake = FakeTelegram()
        cfg = {"quiet_hours": None, "stale_days": 7.0, "repos": None, "rules": {},
               "uptime": [{"name": "site", "url": "https://example.com", "expected": 200}], "logwatch": []}
        with patch.object(tg, "fetch_url_status", return_value=500), patch.object(tg, "cert_days_remaining", return_value=90):
            self.assertEqual(tg.run_watchers(state, cfg, fake, "123", 1000.0), 0)
            state["muted_until"] = 0
            self.assertEqual(tg.run_watchers(state, cfg, fake, "123", 1060.0), 1)

    def test_digest_respects_repos_allowlist(self):
        state = {}
        fake = FakeTelegram()
        cfg = {"repos": {"me/keep"}}
        prs = [sample_pr(1, "Keep", repo="me/keep"), sample_pr(2, "Drop", repo="me/drop")]
        with patch.object(tg, "fetch_prs", return_value=prs):
            text = tg.send_digest(state, "me", "123", fake, config=cfg)
        self.assertIn("me/keep#1", text)
        self.assertNotIn("me/drop#2", text)
        self.assertNotIn("me/drop#2", state["prs"])


class TestClosedAlerts(unittest.TestCase):
    def test_closed_alert_has_no_dead_buttons(self):
        state = tg.load_state(Path(tempfile.mktemp()))
        fake = FakeTelegram()
        with patch.object(tg, "fetch_prs", return_value=[sample_pr()]):
            tg.sweep_once(state, "me", "123", fake)
        with patch.object(tg, "fetch_prs", return_value=[]):
            sent, lines = tg.sweep_once(state, "me", "123", fake)
        self.assertEqual(sent, 1)
        self.assertIn("no longer open", lines[0])
        # Edited in place (or sent) without any button markup.
        if fake.edits:
            self.assertIsNone(fake.edits[-1][3].get("reply_markup"))
        else:
            self.assertIsNone(fake.sent[-1][2].get("reply_markup"))


class TestCaseInsensitiveKeys(unittest.TestCase):
    def test_ack_and_snooze_resolve_lowercase_keys(self):
        state = {
            "prs": {"Me/Repo#1": tg.snapshot(sample_pr())},
            "alerts": {},
            "muted_until": 0,
        }
        fake = FakeTelegram()
        tg.handle_commands(state, fake, "123", [{"message": {"chat": {"id": 123}, "text": "/ack me/repo#1"}}])
        self.assertIn("Acknowledged Me/Repo#1", fake.sent[-1][1])
        self.assertIn("ack_fingerprint", state["alerts"]["Me/Repo#1"])
        tg.handle_commands(state, fake, "123", [{"message": {"chat": {"id": 123}, "text": "/snooze 2h ME/REPO#1"}}])
        self.assertGreater(state["alerts"]["Me/Repo#1"]["snoozed_until"], 0)
        self.assertIn("Snoozed Me/Repo#1", fake.sent[-1][1])


if __name__ == "__main__":
    unittest.main()
