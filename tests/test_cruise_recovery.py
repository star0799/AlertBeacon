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
        self.tick(3600)
        self.send.assert_called_once()
        self.write_monitor(200)
        self.tick(3601)
        self.assertEqual(recovery.read(recovery.STATE), {})
        self.write_monitor(406)
        self.tick(3602)
        self.tick(5402)
        self.assertEqual(self.send.call_count, 2)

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
