import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import cruise_recovery as recovery


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp)
        self.state = self.root / "state"
        self.state.mkdir()
        self.enterContext(patch.multiple(recovery, ROOT=self.root,
                                         CONFIG=self.state / "config.json",
                                         STATE=self.state / "incident.json"))
        recovery.CONFIG.write_text('{"enabled":true}')
        self.now = 1800000000
        self.clock = self.enterContext(patch.object(recovery.time, "time", return_value=self.now))
        self.send = self.enterContext(patch.object(recovery, "dispatch", return_value="queued_only"))
        self.features = {"cruise_daemon": True, "bot_server": True}
        self.events = self.state / "token_events.jsonl"
        self.write_monitor(406)

    def write_monitor(self, status):
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.clock.return_value))
        (self.root / "monitors_cruise.json").write_text(json.dumps([
            {"date": "2099-01-01", "enabled": True, "last_http": status, "last_check_at": stamp}
        ]))

    def tick(self, seconds, enabled=True, phase="running"):
        self.clock.return_value = self.now + seconds
        (self.state / "heartbeat_cruise_daemon.json").write_text(json.dumps(
            {"ts": self.clock.return_value, "status": phase}))
        recovery.check(dict(self.features, cruise_daemon=enabled), True)

    def test_one_call_after_30_min_and_reset_after_success(self):
        self.tick(0)
        self.tick(1799)
        self.send.assert_not_called()
        self.tick(1800)
        incident = recovery.read(recovery.STATE)["incident"]
        self.assertTrue(recovery.claim(incident))
        self.assertFalse(recovery.claim(incident))
        self.tick(3600)
        self.send.assert_called_once()
        self.write_monitor(200)
        self.tick(3601)
        self.assertEqual(recovery.read(recovery.STATE), {})
        self.write_monitor(406)
        self.tick(3602)
        self.tick(5402)
        self.assertEqual(self.send.call_count, 2)
        self.assertFalse(recovery.claim(incident))

    def test_unconfirmed_queue_retries_once_with_same_id(self):
        self.tick(0)
        self.tick(1800)
        self.tick(2099)
        self.send.assert_called_once()
        self.tick(2100)
        self.tick(5400)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args_list[0], self.send.call_args_list[1])

    def test_failure_then_ack_during_retry(self):
        def receive(config, incident):
            if self.send.call_count == 1:
                raise FileNotFoundError()
            self.assertTrue(recovery.claim(incident))
            return "queued_only"
        self.send.side_effect = receive
        self.tick(0)
        self.tick(1800)
        self.tick(2100)
        state = recovery.read(recovery.STATE)
        self.assertIn("claimed_at", state)
        self.assertFalse(recovery.claim(state["incident"]))

    def test_recovery_before_retry(self):
        self.tick(0)
        self.tick(1800)
        incident = recovery.read(recovery.STATE)["incident"]
        self.write_monitor(200)
        self.tick(1810)
        self.assertFalse(recovery.claim(incident))
        self.tick(2100)
        self.send.assert_called_once()

    def test_partial_failure(self):
        for seconds in (0, 900, 1800):
            self.clock.return_value = self.now + seconds
            self.write_monitor(200)
            path = self.root / "monitors_cruise.json"
            path.write_text(json.dumps(recovery.read(path) + [
                {"date": "2099-01-02", "enabled": True, "last_http": 406}]))
            self.tick(seconds)
        self.send.assert_called_once()

    def test_resume_does_not_count_paused_time(self):
        self.tick(0, enabled=False)
        self.events.write_text(json.dumps({"event": "tokens_cleared", "ts": self.now + 100}))
        self.tick(4000)
        self.tick(5799)
        self.send.assert_not_called()
        self.tick(5800)
        self.send.assert_called_once()

    def test_stale_paused_heartbeat(self):
        self.tick(0, phase="paused")
        self.clock.return_value += 200
        recovery.check(self.features, True)
        self.assertIn("heartbeat", recovery.read(recovery.STATE)["issues"])

    def test_new_auth_loss_after_claim(self):
        self.tick(0)
        self.tick(1800)
        old = recovery.read(recovery.STATE)["incident"]
        self.assertTrue(recovery.claim(old))
        self.events.write_text(json.dumps({"event": "tokens_cleared", "ts": self.now + 2000}))
        self.tick(2050)
        self.tick(3799)
        self.send.assert_called_once()
        self.tick(3800)
        self.assertEqual(self.send.call_count, 2)
        self.assertNotEqual(old, recovery.read(recovery.STATE)["incident"])

    def test_alternating_failures_do_not_accumulate(self):
        self.tick(0)
        path = self.root / "monitors_cruise.json"
        path.write_text(json.dumps([{"date": "2099-01-02", "enabled": True, "last_http": 406}]))
        self.tick(1799)
        self.tick(1800)
        self.send.assert_not_called()

    def test_backdate_token_loss(self):
        self.events.write_text(json.dumps({"event": "tokens_cleared", "ts": self.now}))
        self.tick(1700)
        self.send.assert_not_called()
        self.tick(1801)
        self.send.assert_called_once()

    def test_pause_and_disable(self):
        self.events.write_text(json.dumps({"event": "tokens_cleared", "ts": self.now}))
        self.tick(2000, enabled=False)
        self.tick(4100, phase="paused")
        self.tick(4110)
        self.send.assert_not_called()

    def test_healthy_then_stale(self):
        self.write_monitor(200)
        self.tick(0)
        self.tick(180)
        self.tick(1979)
        self.send.assert_not_called()
        self.tick(1980)
        self.send.assert_called_once()
