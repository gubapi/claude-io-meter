"""
Backups (H5): what the dashboard hands out holds no keys; restoring keeps this
computer's keys; the complete state stays in data/recovery. Keys here are synthetic
markers, never real ones.
"""
import http.client
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("IOMETER_CLAUDE", "none")
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "tests"))

import backup  # noqa: E402
import server  # noqa: E402
from test_insights import FakeNotifier, req  # noqa: E402

ADMIN = "SYNTHETIC-ADMIN-KEY-0001"
LAB = "SYNTHETIC-LAB-KEY-0002"
OLD = "SYNTHETIC-OLD-KEY-0003"
UNKNOWN = "SYNTHETIC-UNKNOWN-SETTING"


class BackupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.t = Path(self.tmp.name)
        home = self.t / "home"
        home.mkdir()
        self.envpatch = mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)})
        self.envpatch.start()
        self.data = self.t / "data"
        self.data.mkdir()
        self.accounts = self.data / "accounts.json"
        self.accounts.write_text(json.dumps({
            "tokens": {ADMIN: {"admin": True, "role": "admin"},
                       LAB: {"account": "lab", "role": "collector"}},
            "aliases": {"me@example.com": "lab"}}), encoding="utf-8")
        (self.data / "config.json").write_text(json.dumps({
            "data": {"retention_days": 30}, "updates": {"mode": "off", "verify": "strict"},
            "experimental": {"token": UNKNOWN}}), encoding="utf-8")
        self.start()

    def start(self):
        self.auth = server.Auth("", self.accounts)
        self.srv = server.Server(("127.0.0.1", 0), server.Store(str(self.t / "t.db")), self.auth, False,
                                 data_dir=self.data, notifier=FakeNotifier())
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.srv.store.db.close()

    def tearDown(self):
        self.stop()
        self.envpatch.stop()
        self.tmp.cleanup()

    def call(self, method, path, body=None, raw=None, ctype="application/json", token=ADMIN):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Content-Type": ctype}
        if token:
            h["Authorization"] = f"Bearer {token}"
        c.request(method, path, body=raw if raw is not None else (json.dumps(body).encode() if body is not None else None),
                  headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        if r.headers.get("Content-Type", "").startswith("application/json"):
            return r.status, json.loads(data)
        return r.status, data

    def seed(self, n, account="lab"):
        start = self.srv.store.stats()["requests"]
        now = time.time()
        self.srv.store.add_requests([req(f"r-{account}-{start + i}", f"s-{account}", now - 60 + i, account=account)
                                     for i in range(n)])

    def members(self, blob):
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            return {n: z.read(n) for n in z.namelist()}

    def assert_no_secrets(self, blob):
        for name, data in self.members(blob).items():
            for marker in (ADMIN, LAB, OLD, UNKNOWN):
                self.assertNotIn(marker.encode(), data, f"{marker} in {name}")

    # ---- what leaves the computer ------------------------------------------
    def test_downloaded_backup_has_no_keys(self):
        self.seed(2)
        status, blob = self.call("GET", "/api/admin/backup.zip")
        self.assertEqual(status, 200)
        self.assert_no_secrets(blob)
        m = self.members(blob)
        self.assertNotIn("accounts.json", m)
        man = json.loads(m["manifest.json"])
        self.assertEqual((man["format"], man["mode"], man["has_credentials"]), (2, "portable", False))
        self.assertEqual(man["components"], ["database", "settings", "names"])
        self.assertIn("private", man)
        self.assertEqual(json.loads(m["names.json"]), {"aliases": {"me@example.com": "lab"}})
        cfg = json.loads(m["config.json"])
        self.assertEqual(cfg["data"]["retention_days"], 30)
        self.assertNotIn("updates", cfg)          # this computer's own policy
        self.assertNotIn("experimental", cfg)     # unknown settings stay out

    def test_saved_and_weekly_backups_are_portable_too(self):
        status, r = self.call("POST", "/api/admin/backups", {})
        self.assertEqual(status, 201)
        self.assert_no_secrets((self.srv.backups_dir / r["created"]).read_bytes())
        auto = backup.snapshot(self.srv.store, self.accounts, self.srv.config.path, server.VERSION,
                               self.srv.backups_dir)
        self.assert_no_secrets(auto.read_bytes())
        status, blob = self.call("GET", f"/api/admin/backups/{r['created']}")
        self.assertEqual(status, 200)
        self.assert_no_secrets(blob)

    # ---- restoring ---------------------------------------------------------
    def test_restore_brings_history_back_and_keeps_these_keys(self):
        self.seed(3)
        self.seed(1, account="gone")   # an account whose key won't exist here
        snap = backup.snapshot(self.srv.store, self.accounts, self.srv.config.path, server.VERSION,
                               self.srv.backups_dir)
        # later: a new account, settings changed, history lost
        new = self.call("POST", "/api/admin/accounts", {"name": "new"})[1]["manual"]["token"]
        self.srv.config.update({"data": {"retention_days": 14}, "updates": {"mode": "weekly"}})
        self.srv.store.db.execute("DELETE FROM requests")
        self.srv.store.db.commit()
        res = self.srv.restore(str(snap))
        self.assertEqual(self.srv.store.stats()["requests"], 4)
        self.assertEqual((res["keys"], res["credentials_in_backup"]), ("kept", False))
        self.assertIn("gone", res["relink"])
        self.assertNotIn("lab", res["relink"])
        for key in (ADMIN, LAB, new):  # every key of this computer still works
            self.assertIsNotNone(self.auth.principal("Bearer " + key), key)
        self.assertEqual(self.srv.config.get("data", "retention_days"), 30)   # from the backup
        self.assertEqual(self.srv.config.load()["updates"]["mode"], "weekly")  # this computer's
        raw = json.loads(self.srv.config.path.read_text(encoding="utf-8"))
        self.assertEqual(raw["experimental"]["token"], UNKNOWN)                # kept, not dropped

    def test_recovery_copy_is_complete_and_never_served(self):
        self.seed(1)
        snap = backup.snapshot(self.srv.store, self.accounts, self.srv.config.path, server.VERSION,
                               self.srv.backups_dir)
        self.srv.restore(str(snap))
        rec = sorted(self.srv.recovery_dir.glob("before-restore-*.zip"))
        self.assertEqual(len(rec), 1)
        m = self.members(rec[0].read_bytes())
        self.assertIn(ADMIN, json.loads(m["accounts.json"])["tokens"])
        self.assertEqual(json.loads(m["manifest.json"])["mode"], "local")
        listed = self.call("GET", "/api/admin/settings")[1]["backups"]
        self.assertTrue(listed)
        self.assertFalse(any(b["has_credentials"] for b in listed))  # only portable ones are listed
        self.assertEqual(self.call("GET", f"/api/admin/backups/..%2Frecovery%2F{rec[0].name}")[0], 404)
        if os.name != "nt":
            self.assertEqual(rec[0].stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.srv.recovery_dir.stat().st_mode & 0o777, 0o700)

    def old_backup(self, tokens, aliases=None):
        db = self.t / "old.db"
        s = server.Store(str(db))
        s.add_requests([req(f"old-{i}", "s-old", time.time() - 60 + i, account="lab") for i in range(5)])
        s.db.close()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.write(db, "iometer.db")
            z.writestr("accounts.json", json.dumps({"tokens": tokens, "aliases": aliases or {}}))
            z.writestr("config.json", json.dumps({"data": {"retention_days": 60},
                                                  "updates": {"mode": "release"}}))
            z.writestr("manifest.json", json.dumps({"app": "claude-io-meter", "version": "0.6.1",
                                                    "created": time.time(), "requests": 5}))
        return buf.getvalue()

    def test_older_backup_keys_are_imported_only_when_asked(self):
        blob = self.old_backup({OLD: {"admin": True}}, {"old@example.com": "lab"})
        status, res = self.call("POST", "/api/admin/restore", raw=blob, ctype="application/zip")
        self.assertEqual(status, 200, res)
        self.assertEqual((res["keys"], res["credentials_in_backup"], res["mode"]), ("kept", True, "legacy"))
        self.assertEqual(self.srv.store.stats()["requests"], 5)
        self.assertIsNone(self.auth.principal("Bearer " + OLD))
        self.assertIsNotNone(self.auth.principal("Bearer " + ADMIN))
        self.assertEqual(self.auth.alias("old@example.com"), "lab")      # names come along
        self.assertEqual(self.srv.config.load()["updates"].get("mode"), "off")  # not its policy
        # an explicit choice imports them (and the state before is in data/recovery)
        status, res = self.call("POST", "/api/admin/restore?import_keys=1", raw=blob, ctype="application/zip")
        self.assertEqual(status, 200, res)
        self.assertEqual(res["keys"], "imported")
        self.assertIsNotNone(self.auth.principal("Bearer " + OLD))
        self.assertIsNone(self.auth.principal("Bearer " + ADMIN))
        newest = sorted(self.srv.recovery_dir.glob("before-restore-*.zip"))[-1]
        self.assertIn(ADMIN, json.loads(self.members(newest.read_bytes())["accounts.json"])["tokens"])

    def test_older_backups_with_keys_leave_the_dashboard_folder(self):
        self.srv.backups_dir.mkdir(parents=True, exist_ok=True)
        (self.srv.backups_dir / "auto-20261201-000000.zip").write_bytes(self.old_backup({OLD: {"admin": True}}))
        self.stop()
        self.start()  # separated at start
        kept = self.srv.backups_dir / "auto-20261201-000000.zip"
        self.assert_no_secrets(kept.read_bytes())
        self.assertEqual(json.loads(self.members(kept.read_bytes())["manifest.json"])["mode"], "portable")
        legacy = self.srv.recovery_dir / "legacy" / "auto-20261201-000000.zip"
        self.assertIn(OLD, json.loads(self.members(legacy.read_bytes())["accounts.json"])["tokens"])
        status, blob = self.call("GET", "/api/admin/backups/auto-20261201-000000.zip")
        self.assertEqual(status, 200)
        self.assert_no_secrets(blob)
        # the portable copy still restores the history
        self.assertEqual(self.srv.restore(str(kept))["requests"], 5)

    def test_unknown_format_is_refused(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            sqlite3.connect(self.t / "x.db").close()
            z.write(self.t / "x.db", "iometer.db")
            z.writestr("manifest.json", json.dumps({"app": "claude-io-meter", "format": 3}))
        status, res = self.call("POST", "/api/admin/restore", raw=buf.getvalue(), ctype="application/zip")
        self.assertEqual(status, 400)
        self.assertIn("format 3", res["error"])


if __name__ == "__main__":
    unittest.main()
