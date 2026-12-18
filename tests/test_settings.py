"""Settings, backups and restore, CSV export, the glance feed, and status line preferences."""
import http.client
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "tests"))

import backup  # noqa: E402
import config as config_mod  # noqa: E402
import server  # noqa: E402
import statusline  # noqa: E402

from test_insights import FakeNotifier, req  # noqa: E402

ANSI = __import__("re").compile(r"\x1b\[[0-9;]*m")


class ConfigTest(unittest.TestCase):
    def test_defaults_merge_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            c = config_mod.Config(Path(tmp) / "config.json")
            self.assertEqual(c.get("alerts", "five_hour"), [80, 95])
            c.update({"alerts": {"five_hour": [70, 90]}, "statusline": {"segments": {"cost": True}}})
            self.assertEqual(c.get("alerts", "five_hour"), [70, 90])
            self.assertTrue(c.get("statusline", "segments", "cost"))
            self.assertTrue(c.get("statusline", "segments", "model"))  # untouched keys keep defaults
            for bad in ({"alerts": {"five_hour": [0]}}, {"alerts": {"five_hour": [1, 2, 3, 4, 5]}},
                        {"data": {"retention_days": 3}}, {"data": {"backups_keep": 0}},
                        {"health": {"quiet_days": 100}}, {"alerts": {"forecast_minutes": "x"}}):
                with self.assertRaises(config_mod.ConfigError, msg=bad):
                    c.update(bad)
            self.assertEqual(c.get("alerts", "five_hour"), [70, 90])
            raw = json.loads((Path(tmp) / "config.json").read_text(encoding="utf-8"))
            raw["future_key"] = 1
            (Path(tmp) / "config.json").write_text(json.dumps(raw), encoding="utf-8")
            c.update({"tray": {"enabled": False}})
            self.assertEqual(json.loads((Path(tmp) / "config.json").read_text(encoding="utf-8"))["future_key"], 1)


class EndpointTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        home = t / "home"
        home.mkdir()
        self.envpatch = mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)})
        self.envpatch.start()
        self.auth = server.Auth("", t / "accounts.json")
        self.notifier = FakeNotifier()
        self.srv = server.Server(("127.0.0.1", 0), server.Store(str(t / "t.db")), self.auth, False,
                                 data_dir=t / "data", notifier=self.notifier)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.token = None

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.srv.store.db.close()
        self.envpatch.stop()
        self.tmp.cleanup()

    def call(self, method, path, body=None, raw=None, ctype="application/json", token="__self__", headers=None):
        token = self.token if token == "__self__" else token
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Content-Type": ctype, **(headers or {})}
        if token:
            h["Authorization"] = f"Bearer {token}"
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        out = r.read()
        hdrs = dict(r.getheaders())
        c.close()
        if "json" in hdrs.get("Content-Type", ""):
            return r.status, json.loads(out)
        return r.status, out, hdrs

    def seed(self, n=3, account="work"):
        now = time.time()
        self.srv.store.add_requests([req(f"{account}-{i}", f"s-{account}", now - 600 + i, account=account,
                                         prompt=f"{account}-p{i}") for i in range(n)])

    # ------------------------------------------------------------------
    def test_settings_roundtrip(self):
        status, s = self.call("GET", "/api/admin/settings")
        self.assertEqual(status, 200)
        self.assertEqual(s["config"]["alerts"]["seven_day"], [80, 95])
        self.assertEqual(s["notifier"], "fake")
        self.assertFalse(s["port_editable"] and os.name != "nt")
        status, s = self.call("POST", "/api/admin/settings", {"statusline": {"compact": True}})
        self.assertEqual(status, 200)
        self.assertTrue(s["config"]["statusline"]["compact"])
        status, err = self.call("POST", "/api/admin/settings", {"alerts": {"five_hour": [500]}})
        self.assertEqual(status, 400)
        # the status line reply carries the preferences
        status, reply = self.call("POST", "/ingest/statusline", {"session_id": "x"})
        self.assertTrue(reply["prefs"]["compact"])
        # cross-site writes are refused
        status, _ = self.call("POST", "/api/admin/settings", {"tray": {"enabled": False}},
                              headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)

    def test_settings_need_admin(self):
        body = self.call("POST", "/api/admin/accounts", {"name": "work"})[1]  # first account turns auth on
        self.token = body["admin_token"]
        work = self.auth.token_for("work")
        self.assertEqual(self.call("GET", "/api/admin/settings", token=work)[0], 403)
        self.assertEqual(self.call("GET", "/api/admin/backup.zip", token=work)[0], 403)
        self.assertEqual(self.call("GET", "/api/admin/settings")[0], 200)

    def test_retention_change_prunes(self):
        now = time.time()
        self.srv.store.add_requests([req("old", "s", now - 100 * 86400), req("new", "s", now - 60)])
        self.call("POST", "/api/admin/settings", {"data": {"retention_days": 30}})
        self.assertEqual(self.srv.store.stats()["requests"], 1)

    def test_backup_download_and_restore(self):
        self.seed(5)
        self.call("POST", "/api/admin/settings", {"alerts": {"five_hour": [60]}})
        status, blob, hdrs = self.call("GET", "/api/admin/backup.zip")
        self.assertEqual(status, 200)
        self.assertIn("attachment", hdrs["Content-Disposition"])
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            self.assertEqual(json.loads(z.read("manifest.json"))["requests"], 5)
            self.assertIn("iometer.db", z.namelist())

        # change things, then restore the uploaded backup
        self.seed(2, account="later")
        self.call("POST", "/api/admin/settings", {"alerts": {"five_hour": [90]}})
        status, res = self.call("POST", "/api/admin/restore", raw=blob, ctype="application/zip")
        self.assertEqual(status, 200, res)
        self.assertEqual(self.srv.store.stats()["requests"], 5)
        self.assertEqual(self.srv.config.get("alerts", "five_hour"), [60])
        # the state before the restore was saved first
        names = [b["name"] for b in backup.list_backups(self.srv.backups_dir)]
        self.assertTrue(any(n.startswith("before-restore") for n in names), names)
        # the restored database still works for writes and new tables
        self.seed(1, account="after")
        self.assertEqual(self.srv.store.stats()["requests"], 6)

        status, err = self.call("POST", "/api/admin/restore", raw=b"not a zip", ctype="application/zip")
        self.assertEqual(status, 400)
        status, err = self.call("POST", "/api/admin/restore", raw=blob, ctype="application/zip",
                                headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)

    def test_restore_config_write_failure(self):
        srv = self.srv
        cfg = srv.config
        self.seed(1)
        cfg.update({"data": {"retention_days": 90}})
        snap = backup.snapshot(
            srv.store, self.auth.path, cfg.path,
            server.VERSION, srv.backups_dir)
        self.seed(1, account="later")
        cfg.update({"data": {"retention_days": 14}})
        real = os.replace
        failures = []

        def replace(src, dst, *a, **kw):
            if Path(dst) == cfg.path and not failures:
                failures.append(True)
                raise OSError("simulated write failure")
            return real(src, dst, *a, **kw)
        errors = (OSError, backup.BackupError, server.HTTPError)
        with mock.patch.object(os, "replace", replace):
            with self.assertRaises(errors):
                srv.restore(snap)
        self.assertEqual(failures, [True])
        self.assertEqual(cfg.get("data", "retention_days"), 14)
        self.assertEqual(srv.store.stats()["requests"], 2)

    def test_restore_failure_puts_keys_back(self):
        srv = self.srv
        alpha = self.call("POST", "/api/admin/accounts", {"name": "alpha"})[1]
        self.token = alpha["admin_token"]
        # since H5 only a backup with keys, restored with import_keys, writes keys at all
        snap = backup.snapshot(srv.store, self.auth.path, srv.config.path, server.VERSION,
                               srv.recovery_dir, mode="local")
        self.call("POST", "/api/admin/accounts", {"name": "beta"})
        before = Path(self.auth.path).read_bytes()
        beta_key = self.auth.token_for("beta")
        real = os.replace
        failures = []

        def replace(src, dst, *a, **kw):
            if Path(dst) == Path(self.auth.path) and not failures:
                failures.append(True)
                raise OSError("simulated write failure")
            return real(src, dst, *a, **kw)
        with mock.patch.object(os, "replace", replace):
            with self.assertRaises(server.HTTPError) as cm:
                srv.restore(snap, import_keys=True)
        self.assertEqual(failures, [True])
        self.assertEqual(cm.exception.code, 500)
        self.assertNotIn(str(srv.data_dir), cm.exception.msg)
        self.assertEqual(Path(self.auth.path).read_bytes(), before)
        self.assertEqual(self.auth.token_for("beta"), beta_key)  # still accepted
        self.assertEqual(self.call("GET", "/api/admin/accounts")[0], 200)
        self.assertFalse((srv.data_dir / backup.PENDING).exists())

    def test_restore_removes_a_file_that_was_not_there(self):
        srv = self.srv
        self.seed(1)
        srv.config.update({"tray": {"enabled": False}})
        snap = backup.snapshot(srv.store, self.auth.path, srv.config.path, server.VERSION, srv.backups_dir)
        srv.config.path.unlink()  # no settings file before the restore
        real = os.replace

        def replace(src, dst, *a, **kw):
            if Path(dst) == srv.config.path:
                real(src, dst, *a, **kw)
                raise OSError("disk full right after")
            return real(src, dst, *a, **kw)
        with mock.patch.object(os, "replace", replace):
            with self.assertRaises(server.HTTPError):
                srv.restore(snap)
        self.assertFalse(srv.config.path.exists())

    def test_invalid_backup_changes_nothing(self):
        srv = self.srv
        self.seed(2)
        good = backup.snapshot(srv.store, self.auth.path, srv.config.path, server.VERSION, srv.backups_dir)
        bad = Path(self.tmp.name) / "bad.zip"
        with zipfile.ZipFile(good) as z, zipfile.ZipFile(bad, "w") as out:
            for n in z.namelist():
                out.writestr(n, z.read(n))
            out.writestr("config.json", json.dumps({"alerts": {"five_hour": [500]}}))
        self.seed(1, account="later")
        with self.assertRaises(server.HTTPError) as cm:
            srv.restore(str(bad))
        self.assertEqual(cm.exception.code, 400)
        self.assertIn("settings", cm.exception.msg)
        self.assertEqual(srv.store.stats()["requests"], 3)

    def test_interrupted_restore_is_undone_at_start(self):
        srv = self.srv
        self.seed(1)
        srv.config.update({"data": {"retention_days": 90}})
        snap = backup.snapshot(srv.store, self.auth.path, srv.config.path, server.VERSION, srv.backups_dir)
        self.seed(2, account="later")
        srv.config.update({"data": {"retention_days": 30}})

        def crash():
            raise KeyboardInterrupt  # the process dies half way: no chance to undo
        with self.assertRaises(KeyboardInterrupt):
            backup.restore_backup(srv.store, self.auth.path, srv.config.path, snap, reload=crash,
                                  pending_dir=srv.data_dir / backup.PENDING)
        self.assertEqual(srv.config.get("data", "retention_days"), 90)  # half applied
        self.assertTrue((srv.data_dir / backup.PENDING / "journal.json").exists())
        srv._recover_restore()  # what the next start does
        self.assertEqual(srv.config.get("data", "retention_days"), 30)
        self.assertEqual(srv.store.stats()["requests"], 3)
        self.assertFalse((srv.data_dir / backup.PENDING).exists())

    def test_a_write_during_restore_is_not_lost(self):
        srv = self.srv
        self.seed(1)
        snap = backup.snapshot(srv.store, self.auth.path, srv.config.path, server.VERSION, srv.backups_dir)
        real_reload = srv._reload_state

        def slow_reload():
            time.sleep(0.6)
            real_reload()
        done = []
        with mock.patch.object(srv, "_reload_state", slow_reload):
            th = threading.Thread(target=lambda: done.append(srv.restore(snap)))
            th.start()
            time.sleep(0.2)  # the restore holds the database now
            status, _ = self.call("POST", "/ingest/statusline", {
                "session_id": "mid", "account": "work",
                "rate_limits": {"five_hour": {"used_percentage": 33, "resets_at": int(time.time()) + 3600}}})
            th.join(5)
        self.assertEqual(status, 200)
        self.assertTrue(done and done[0]["ok"])
        self.assertEqual(srv.store.latest_limits()["work"]["five_hour_pct"], 33)

    def test_saved_backups(self):
        self.seed(3)
        status, r = self.call("POST", "/api/admin/backups", {})
        self.assertEqual(status, 201)
        name = r["created"]
        self.seed(4, account="more")
        status, blob, _ = self.call("GET", f"/api/admin/backups/{name}")
        self.assertEqual(status, 200)
        self.assertEqual(self.call("GET", "/api/admin/backups/..%2Faccounts.json")[0], 404)
        self.assertEqual(self.call("POST", "/api/admin/restore", {"name": "../t.db"})[0], 404)
        status, res = self.call("POST", "/api/admin/restore", {"name": name})
        self.assertEqual(status, 200, res)
        self.assertEqual(self.srv.store.stats()["requests"], 3)
        s = self.call("GET", "/api/admin/settings")[1]
        self.assertGreaterEqual(len(s["backups"]), 2)

    def test_snapshot_rotation(self):
        d = Path(self.tmp.name) / "snaps"
        for _ in range(4):
            backup.snapshot(self.srv.store, self.auth.path, self.srv.config.path, "0.5.0", d, keep=2)
            time.sleep(1.05)  # names carry the second
        self.assertEqual(len(backup.list_backups(d)), 2)
        self.assertFalse(backup.due(d))

    def test_csv_export(self):
        self.seed(3)
        self.seed(2, account="home")
        status, body, hdrs = self.call("GET", "/api/export.csv")
        self.assertEqual(status, 200)
        self.assertIn("text/csv", hdrs["Content-Type"])
        lines = body.decode("utf-8-sig").strip().splitlines()
        self.assertEqual(lines[0].split(",")[0], "time")
        self.assertEqual(len(lines), 6)
        _, body, _ = self.call("GET", "/api/export.csv?account=home")
        self.assertEqual(len(body.decode("utf-8-sig").strip().splitlines()), 3)
        now = time.time()
        _, body, _ = self.call("GET", f"/api/export.csv?from={now - 5}&to={now}")
        self.assertEqual(len(body.decode("utf-8-sig").strip().splitlines()), 1)

    def test_summary_range_and_extras(self):
        self.seed(4)
        now = time.time()
        s = self.call("GET", f"/api/summary?from={now - 3600}&to={now}")[1]
        self.assertEqual(s["totals"]["requests"], 4)
        self.assertEqual(len(s["top_prompts"]), 4)
        self.assertIn("health", s)
        self.assertIn("alerts", s)
        s = self.call("GET", f"/api/summary?from={now - 7200}&to={now - 3600}")[1]
        self.assertEqual(s["totals"]["requests"], 0)

    def test_glance_and_alert_flow(self):
        resets = int(time.time() + 3600)
        status, reply = self.call("POST", "/ingest/statusline", {
            "session_id": "a", "account": "work",
            "rate_limits": {"five_hour": {"used_percentage": 91, "resets_at": resets},
                            "seven_day": {"used_percentage": 20, "resets_at": resets + 86400}}})
        self.assertEqual(status, 200)
        self.assertEqual(len(self.notifier.sent), 1)
        g = self.call("GET", "/api/glance")[1]
        self.assertEqual(g["worst"]["account"], "work")
        self.assertEqual(g["worst"]["five_hour_pct"], 91)
        a = self.call("GET", "/api/alerts")[1]["alerts"]
        self.assertEqual(len(a), 1)
        status, res = self.call("POST", "/api/admin/alerts/test", {})
        self.assertTrue(res["ok"])
        self.assertEqual(len(self.notifier.sent), 2)

    def test_tailscale_requests_are_not_local(self):
        # behind `tailscale serve`, requests arrive from 127.0.0.1 but must not count as this computer
        body = self.call("POST", "/api/admin/accounts", {"name": "phone", "wire_local": True},
                         headers={"Tailscale-User-Login": "me@example.com"})[1]
        self.assertIsNone(body["wired"])
        self.assertIn("only works from the computer", body["wire_error"])
        self.token = body["admin_token"]
        acc = self.call("GET", "/api/admin/accounts", headers={"X-Forwarded-For": "100.64.0.2"})[1]
        self.assertFalse(acc["local"]["can_wire"])

    def test_static_files(self):
        for path, ctype in (("/manifest.webmanifest", "manifest"), ("/sw.js", "javascript"),
                            ("/static/icon-192.png", "image/png")):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            c.request("GET", path)
            r = c.getresponse()
            r.read()
            c.close()
            self.assertEqual(r.status, 200, path)
            self.assertIn(ctype, r.getheader("Content-Type"))
        self.assertEqual(self.call("GET", "/static/../server.py", token=None)[0], 404)


class StatuslinePrefsTest(unittest.TestCase):
    P = {"model": {"display_name": "Opus 4"}, "context_window": {"used_percentage": 85},
         "rate_limits": {"five_hour": {"used_percentage": 72, "resets_at": None}},
         "cost": {"total_cost_usd": 1.5}}

    def r(self, **kw):
        return ANSI.sub("", statusline.render(self.P, **kw))

    def test_segments_and_compact(self):
        full = self.r(account="work")
        self.assertIn("[work] Opus 4", full)
        self.assertIn("/compact?", full)
        self.assertNotIn("$1.50", full)
        out = self.r(account="work", prefs={"segments": {"cost": True, "model": False, "hint": False}})
        self.assertIn("$1.50", out)
        self.assertNotIn("Opus", out)
        self.assertNotIn("/compact", out)
        compact = self.r(account="work", prefs={"compact": True})
        self.assertNotIn("│", compact)
        self.assertIn("[work]Opus", compact)
        self.assertLess(len(compact), len(full))

    def test_eta(self):
        now = time.time()
        resets = now + 2 * 3600
        p = {**self.P, "rate_limits": {"five_hour": {"used_percentage": 72, "resets_at": resets}}}
        fc = {"eta": now + 25 * 60 + 5, "before_reset": True, "resets_at": resets}
        self.assertIn("⚠25m", ANSI.sub("", statusline.render(p, forecast=fc)))
        self.assertEqual(statusline.eta_text({**fc, "eta": now + 100 * 60 + 5}, resets, now), "1h40m")
        self.assertEqual(statusline.eta_text({**fc, "before_reset": False}, resets, now), "")
        self.assertEqual(statusline.eta_text({**fc, "resets_at": resets - 5 * 3600}, resets, now), "")
        self.assertNotIn("⚠", ANSI.sub("", statusline.render(p, forecast=fc, prefs={"segments": {"eta": False}})))

    def test_cache_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = {"cache": Path(tmp) / "c.json"}
            self.assertEqual(statusline.read_cache(s), {})
            statusline.write_cache(s, {"prefs": {"compact": True}, "forecast": None})
            c = statusline.read_cache(s)
            self.assertTrue(c["prefs"]["compact"])
            self.assertLessEqual(time.time() - c["at"], 5)


if __name__ == "__main__":
    unittest.main()
