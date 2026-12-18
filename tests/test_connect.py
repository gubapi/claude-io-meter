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
        # no `claude` CLI unless a test provides one
        self.cli = mock.patch.object(connect, "find_claude", return_value=None)
        self.cli.start()

    def tearDown(self):
        self.cli.stop()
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

    def test_mod_is_declared_and_removed(self):
        d = self.home / ".claude"
        d.mkdir()
        (d / "settings.json").write_text(json.dumps({
            "extraKnownMarketplaces": {"team": {"source": {"source": "github", "repo": "acme/plugins"}}},
            "enabledPlugins": {"fmt@team": True}}))
        res = self.wire(config_dir=d)
        self.assertEqual(res["mod"], "next-session")  # no claude CLI here
        s = self.settings()
        self.assertEqual(s["extraKnownMarketplaces"]["claude-io-meter"],
                         {"source": {"source": "directory", "path": str(connect.mod_dir())}})
        self.assertIn("team", s["extraKnownMarketplaces"])
        self.assertEqual(s["enabledPlugins"], {"fmt@team": True, "io-meter@claude-io-meter": True})
        for f in connect.MOD_FILES:
            self.assertTrue((ROOT / "app" / f).is_file(), f)
        connect.unwire(config_dir=d, data_dir=self.data)
        s = self.settings()
        self.assertEqual(list(s["extraKnownMarketplaces"]), ["team"])
        self.assertEqual(s["enabledPlugins"], {"fmt@team": True})

    def test_no_mod(self):
        res = self.wire(config_dir=self.home / ".claude")
        self.assertIn("enabledPlugins", self.settings())
        res = self.wire(config_dir=self.home / ".claude", mod=False)  # turning it off later
        self.assertIsNone(res["mod"])
        self.assertNotIn("enabledPlugins", self.settings())
        self.assertNotIn("extraKnownMarketplaces", self.settings())

    def test_mod_installed_with_the_claude_cli(self):
        calls = []

        def fake_run(cli, args, config_dir, timeout=90):
            calls.append((args, Path(config_dir)))
            return True, "ok"
        prof = self.home / ".claude-work"
        with mock.patch.object(connect, "find_claude", return_value="/usr/bin/claude"), \
                mock.patch.object(connect, "run_claude", side_effect=fake_run):
            res = self.wire(account="work", config_dir=prof)
            self.assertEqual(res["mod"], "installed")
            self.assertEqual([c[0] for c in calls], [["plugin", "marketplace", "add", str(connect.mod_dir())],
                                                     ["plugin", "install", "io-meter@claude-io-meter"]])
            self.assertEqual(calls[0][1], prof.resolve())
            calls.clear()
            connect.unwire(account="work", data_dir=self.data)
            self.assertEqual([c[0] for c in calls], [["plugin", "uninstall", "io-meter@claude-io-meter"],
                                                     ["plugin", "marketplace", "remove", "claude-io-meter"]])
        self.assertNotIn("enabledPlugins", self.settings(".claude-work"))

    def test_run_claude_sets_the_profile(self):
        if os.name == "nt":
            self.skipTest("uses a shell script as the fake CLI")
        fake = Path(self.tmp.name) / "claude"
        out = Path(self.tmp.name) / "seen.txt"
        fake.write_text(f'#!/bin/sh\necho "$CLAUDE_CONFIG_DIR|$*" >> "{out}"\necho done\n')
        fake.chmod(0o755)
        ok, last = connect.run_claude(str(fake), ["plugin", "list"], self.home / ".claude-x")
        self.assertTrue(ok)
        self.assertEqual(last, "done")
        connect.run_claude(str(fake), ["plugin", "list"], self.home / ".claude")
        lines = out.read_text().splitlines()
        self.assertEqual(lines[0], f"{self.home / '.claude-x'}|plugin list")
        self.assertEqual(lines[1], "|plugin list")  # the default profile: no CLAUDE_CONFIG_DIR

    def test_mod_files_never_come_from_the_server(self):
        # replaces test_ensure_mod_fetches_from_the_server (H3): a missing mod is reported,
        # not completed from the server, and wiring still works without it
        import shutil
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        served = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                served.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            here = Path(self.tmp.name) / "client-app"
            here.mkdir()
            for f in ("connect.py", "statusline.py"):
                shutil.copy(ROOT / "app" / f, here)
            url = f"http://127.0.0.1:{srv.server_address[1]}"
            with mock.patch.object(connect, "HERE", here), \
                    mock.patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}):
                with self.assertRaises(connect.ConnectError) as cm:
                    connect.ensure_mod(url)
                self.assertIn("run the setup again", str(cm.exception))
                res = connect.wire(url, "k", config_dir=self.home / ".claude", data_dir=self.data,
                                   statusline=here / "statusline.py")
            self.assertIsNone(res["mod"])
            self.assertTrue(any("mod" in w for w in res["warnings"]))
            self.assertIn("statusLine", self.settings())
            self.assertEqual(served, [])
            self.assertFalse((here / "mod").exists())
        finally:
            srv.shutdown()
            srv.server_close()

    def test_refresh_adds_the_mod_to_older_profiles(self):
        self.wire(account="old", config_dir=self.home / ".claude-old")
        self.wire(account="optout", config_dir=self.home / ".claude-optout", mod=False)
        # make "old" look like a profile wired by v0.5: no mod record, no mod keys
        profiles = connect.load_profiles(self.data)
        for p in profiles:
            if p["account"] == "old":
                p.pop("mod")
        connect.save_profiles(self.data, profiles)
        s = self.settings(".claude-old")
        s.pop("extraKnownMarketplaces")
        s.pop("enabledPlugins")
        (self.home / ".claude-old" / "settings.json").write_text(json.dumps(s))

        res = connect.refresh(self.data)
        self.assertEqual(res["updated"], [str((self.home / ".claude-old").resolve())])
        self.assertIn("io-meter@claude-io-meter", self.settings(".claude-old")["enabledPlugins"])
        self.assertNotIn("enabledPlugins", self.settings(".claude-optout"))
        self.assertEqual(connect.refresh(self.data)["updated"], [])  # nothing left to do
        connect.unwire(all_profiles=True, data_dir=self.data)
        self.assertNotIn("enabledPlugins", self.settings(".claude-old"))

    def test_server_refreshes_profiles_once_per_version(self):
        import server
        self.wire(account="old", config_dir=self.home / ".claude-old")
        profiles = connect.load_profiles(self.data)
        profiles[0].pop("mod")
        connect.save_profiles(self.data, profiles)
        s = self.settings(".claude-old")
        s.pop("extraKnownMarketplaces")
        s.pop("enabledPlugins")
        (self.home / ".claude-old" / "settings.json").write_text(json.dumps(s))
        logs = []
        self.assertEqual(server.refresh_profiles(self.data, "0.6.1", logs.append),
                         [str((self.home / ".claude-old").resolve())])
        self.assertIn("io-meter@claude-io-meter", self.settings(".claude-old")["enabledPlugins"])
        self.assertTrue(any("io-meter" in m for m in logs))
        # once per version: a user who then removes it keeps it removed
        s = self.settings(".claude-old")
        s.pop("enabledPlugins")
        (self.home / ".claude-old" / "settings.json").write_text(json.dumps(s))
        self.assertEqual(server.refresh_profiles(self.data, "0.6.1"), [])
        self.assertNotIn("enabledPlugins", self.settings(".claude-old"))

    def test_opt_out_after_wire(self):
        d = self.home / ".claude"
        d.mkdir()
        original = {"env": {
            "KEEP": "yes",
            "OTEL_LOGS_EXPORT_INTERVAL": "1000",
        }}
        connect.write_json(d / "settings.json", original)
        self.wire(config_dir=d)
        result = self.wire(config_dir=d, telemetry=False)
        after = self.settings()
        connect.unwire(config_dir=d, data_dir=self.data)
        self.assertFalse(result["telemetry"])
        self.assertIn("statusLine", after)
        with self.subTest(step="opt_out"):
            self.assertEqual(after["env"], original["env"])
        with self.subTest(step="disconnect"):
            self.assertEqual(self.settings(), original)

    def test_opt_out_keeps_hand_edits(self):
        d = self.home / ".claude"
        d.mkdir()
        connect.write_json(d / "settings.json", {"env": {"KEEP": "yes"}})
        self.wire(config_dir=d)
        s = self.settings()
        s["env"]["OTEL_LOGS_EXPORT_INTERVAL"] = "2500"  # changed by hand after install
        connect.write_json(d / "settings.json", s)
        self.wire(config_dir=d, telemetry=False)
        self.assertEqual(self.settings()["env"], {"KEEP": "yes", "OTEL_LOGS_EXPORT_INTERVAL": "2500"})
        connect.unwire(config_dir=d, data_dir=self.data)
        self.assertEqual(self.settings()["env"], {"KEEP": "yes", "OTEL_LOGS_EXPORT_INTERVAL": "2500"})

    def test_opt_out_on_a_profile_without_env(self):
        d = self.home / ".claude"
        self.wire(config_dir=d)
        self.wire(config_dir=d, telemetry=False)
        self.assertNotIn("env", self.settings())
        self.assertIn("statusLine", self.settings())
        connect.unwire(config_dir=d, data_dir=self.data)
        self.assertEqual(self.settings(), {})

    def test_opt_out_twice_then_back_on(self):
        d = self.home / ".claude"
        d.mkdir()
        original = {"env": {"OTEL_LOGS_EXPORT_INTERVAL": "1000"}, "model": "opus"}
        connect.write_json(d / "settings.json", original)
        self.wire(config_dir=d)
        self.wire(config_dir=d, telemetry=False)
        once = self.settings()
        self.wire(config_dir=d, telemetry=False)
        self.assertEqual(self.settings(), once)
        res = self.wire(config_dir=d)  # back on
        self.assertTrue(res["telemetry"])
        self.assertEqual(self.settings()["env"]["OTEL_LOGS_EXPORT_INTERVAL"], "5000")
        connect.unwire(config_dir=d, data_dir=self.data)
        self.assertEqual(self.settings(), original)

    def test_opt_out_after_a_port_move(self):
        d = self.home / ".claude"
        d.mkdir()
        original = {"env": {"OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": ""}}  # empty, not absent
        connect.write_json(d / "settings.json", original)
        self.wire(config_dir=d)
        connect.move("http://127.0.0.1:8787", "http://127.0.0.1:8797", self.data)
        self.assertEqual(self.settings()["env"]["OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"],
                         "http://127.0.0.1:8797/v1/logs")
        connect.wire("http://127.0.0.1:8797", "tok", data_dir=self.data, python="/usr/bin/python3",
                     config_dir=d, telemetry=False)
        self.assertEqual(self.settings()["env"], {"OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": ""})
        connect.unwire(config_dir=d, data_dir=self.data)
        self.assertEqual(self.settings(), original)

    def test_a_value_equal_to_ours_survives_disconnect(self):
        d = self.home / ".claude"
        d.mkdir()
        original = {"env": {"OTEL_LOGS_EXPORTER": "otlp", "CLAUDE_CODE_ENABLE_TELEMETRY": "1"}}
        connect.write_json(d / "settings.json", original)
        self.wire(config_dir=d)
        connect.unwire(config_dir=d, data_dir=self.data)
        self.assertEqual(self.settings(), original)

    def test_failed_settings_write_keeps_the_old_record(self):
        d = self.home / ".claude"
        self.wire(config_dir=d)
        before = connect.load_profiles(self.data)
        real = connect.write_json

        def failing(path, obj):
            if Path(path).name == "settings.json":
                raise PermissionError(13, "Permission denied")
            return real(path, obj)
        with mock.patch.object(connect, "write_json", failing):
            with self.assertRaises(connect.ConnectError) as cm:
                self.wire(config_dir=d, telemetry=False)
        self.assertNotIn("Bearer", str(cm.exception))
        self.assertEqual(connect.load_profiles(self.data), before)
        self.assertIn("OTEL_LOGS_EXPORTER", self.settings()["env"])  # untouched
        self.wire(config_dir=d, telemetry=False)  # and it works on the next try
        self.assertNotIn("env", self.settings())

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
