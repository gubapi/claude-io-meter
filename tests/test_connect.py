"""Tests for app/connect.py: wiring a Claude Code profile and undoing it."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

import connect  # noqa: E402


class ConnectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        self.data = Path(self.tmp.name) / "data"
        env = {"HOME": str(self.home), "USERPROFILE": str(self.home), "PATH": os.environ.get("PATH", "")}
        self.env = mock.patch.dict(os.environ, env, clear=False)
        self.env.start()
        os.environ.pop("CLAUDE_CONFIG_DIR", None)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def settings(self, d=".claude"):
        return json.loads((self.home / d / "settings.json").read_text(encoding="utf-8"))

    def wire(self, **kw):
        return connect.wire("http://127.0.0.1:8787", kw.pop("token", "tok"),
                            data_dir=self.data, python="/usr/bin/python3", **kw)

    def test_wire_fresh_profile_and_unwire_leaves_no_trace(self):
        res = self.wire(account="personal", config_dir=self.home / ".claude")
        s = self.settings()
        self.assertIn("statusline.py", s["statusLine"]["command"])
        self.assertIn("--config", s["statusLine"]["command"])
        self.assertEqual(s["env"]["OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"], "http://127.0.0.1:8787/v1/logs")
        self.assertEqual(s["env"]["OTEL_EXPORTER_OTLP_LOGS_HEADERS"], "Authorization=Bearer tok")
        self.assertTrue(res["telemetry"])
        self.assertIsNone(res["launcher"])  # default profile: no extra command
        client = json.loads((self.data / "clients" / "personal.json").read_text(encoding="utf-8"))
        self.assertEqual(client, {"url": "http://127.0.0.1:8787", "token": "tok", "account": "personal"})

        connect.unwire(account="personal", data_dir=self.data)
        self.assertEqual(self.settings(), {})
        self.assertFalse((self.data / "clients" / "personal.json").exists())
        self.assertEqual(connect.load_profiles(self.data), [])

    def test_existing_settings_are_restored(self):
        d = self.home / ".claude"
        d.mkdir()
        original = {"model": "opus", "statusLine": {"type": "command", "command": "~/my-line.sh"},
                    "env": {"FOO": "1", "OTEL_LOGS_EXPORT_INTERVAL": "1000"}}
        (d / "settings.json").write_text(json.dumps(original))
        res = self.wire(config_dir=d)
        self.assertTrue(any("replaced an existing status line" in w for w in res["warnings"]))
        self.assertTrue((d / "settings.json.before-io-meter").exists())
        s = self.settings()
        self.assertEqual(s["model"], "opus")
        self.assertEqual(s["env"]["FOO"], "1")
        self.assertEqual(s["env"]["OTEL_LOGS_EXPORT_INTERVAL"], "5000")
        # re-wiring must not forget the user's originals
        self.wire(config_dir=d, token="tok2")
        connect.unwire(config_dir=d, data_dir=self.data)
        self.assertEqual(self.settings(), original)

    def test_foreign_telemetry_is_left_alone(self):
        d = self.home / ".claude"
        d.mkdir()
        (d / "settings.json").write_text(json.dumps({"env": {
            "OTEL_LOGS_EXPORTER": "otlp", "OTEL_EXPORTER_OTLP_ENDPOINT": "https://collector.corp:4318"}}))
        res = self.wire(config_dir=d)
        self.assertFalse(res["telemetry"])
        s = self.settings()
        self.assertNotIn("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", s["env"])
        self.assertIn("statusLine", s)

    def test_second_profile_gets_launcher(self):
        res = self.wire(account="work", config_dir="~/.claude-work")
        self.assertTrue((self.home / ".claude-work" / "settings.json").exists())
        launcher = Path(res["launcher"]["path"])
        self.assertEqual(launcher.stem if connect.IS_WIN else launcher.name, "claude-work")
        self.assertIn("CLAUDE_CONFIG_DIR=", launcher.read_text(encoding="utf-8"))
        if not connect.IS_WIN:
            self.assertTrue(os.access(launcher, os.X_OK))
        connect.unwire(account="work", data_dir=self.data)
        self.assertFalse(launcher.exists())

    def test_move_repoints_profiles(self):
        self.wire(account="a", config_dir="~/.claude")
        self.wire(account="b", config_dir="~/.claude-b", launcher=False)
        res = connect.move("http://127.0.0.1:8787", "http://127.0.0.1:8899", data_dir=self.data)
        self.assertEqual(len(res["moved"]), 2)
        self.assertEqual(self.settings(".claude-b")["env"]["OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"],
                         "http://127.0.0.1:8899/v1/logs")
        self.assertEqual(json.loads((self.data / "clients" / "b.json").read_text(encoding="utf-8"))["url"],
                         "http://127.0.0.1:8899")

    def test_bad_inputs(self):
        with self.assertRaises(connect.ConnectError):
            self.wire(account="no spaces please")
        d = self.home / ".claude"
        d.mkdir()
        (d / "settings.json").write_text("{ not json")
        with self.assertRaises(connect.ConnectError):
            self.wire(config_dir=d)

    def test_powershell_single_record_file(self):
        # PowerShell 5.1 may write a lone object instead of a 1-item array
        self.data.mkdir(parents=True)
        (self.data / "profiles.json").write_text(json.dumps({"claudeDir": "x", "account": "a"}))
        self.assertEqual(len(connect.load_profiles(self.data)), 1)

    def test_cli(self):
        rc = connect.main(["--data-dir", str(self.data), "--json", "wire", "--server", "http://h:1",
                           "--token", "t", "--account", "cli", "--config-dir", str(self.home / ".c"),
                           "--no-launcher"])
        self.assertEqual(rc, 0)
        self.assertEqual(connect.main(["--data-dir", str(self.data), "unwire", "--all"]), 0)


if __name__ == "__main__":
    unittest.main()
