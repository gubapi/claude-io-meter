"""
Key roles (H2): a collector key only sends, a reader key only reads its own account,
the admin key manages and reads everything but no longer sends. Keys from before roles
keep working during the transition. All keys here are made up for the test.
"""
import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("IOMETER_CLAUDE", "none")  # never run a real `claude` from tests
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "tests"))

import connect  # noqa: E402
import server  # noqa: E402
from test_insights import FakeNotifier  # noqa: E402

ADMIN = "test-admin-key-0001"
OLD_ADMIN = "test-old-admin-key-0002"


def s(v):
    return {"stringValue": str(v)}


def logs(rid, sid, **extra):
    attrs = {"event.name": s("api_request"), "session.id": s(sid), "request_id": s(rid),
             "input_tokens": {"intValue": "10"}, "output_tokens": {"intValue": "5"},
             "model": s("claude-test"), **{k: s(v) for k, v in extra.items()}}
    return {"resourceLogs": [{"scopeLogs": [{"logRecords": [{
        "timeUnixNano": str(int(time.time() * 1e9)),
        "attributes": [{"key": k, "value": v} for k, v in attrs.items()]}]}]}]}


def limits(sid, pct, account=None):
    body = {"session_id": sid, "rate_limits": {
        "five_hour": {"used_percentage": pct, "resets_at": int(time.time()) + 3600}}}
    if account:
        body["account"] = account
    return body


class RolesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        t = Path(self.tmp.name)
        self.home = t / "home"
        self.home.mkdir()
        self.envpatch = mock.patch.dict(os.environ, {"HOME": str(self.home),
                                                     "USERPROFILE": str(self.home)})
        self.envpatch.start()
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        self.accounts = t / "accounts.json"
        self.accounts.write_text(json.dumps({"tokens": {
            ADMIN: {"admin": True, "role": "admin", "note": "dashboard"},
            OLD_ADMIN: {"admin": True, "note": "from v0.6.1"},
        }}), encoding="utf-8")
        self.data = t / "data"
        self.auth = server.Auth("", self.accounts)
        self.notifier = FakeNotifier()
        self.srv = server.Server(("127.0.0.1", 0), server.Store(str(t / "t.db")), self.auth, False,
                                 data_dir=self.data, notifier=self.notifier)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.srv.store.db.close()
        self.envpatch.stop()
        self.tmp.cleanup()

    def call(self, method, path, body=None, token=ADMIN):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Content-Type": "application/json"}
        if token:
            h["Authorization"] = f"Bearer {token}"
        c.request(method, path, body=json.dumps(body).encode() if body is not None else None,
                  headers=h)
        r = c.getresponse()
        raw = r.read()
        c.close()
        try:
            return r.status, json.loads(raw)
        except ValueError:
            return r.status, raw.decode("utf-8-sig")

    def add(self, name):
        status, body = self.call("POST", "/api/admin/accounts", {"name": name})
        self.assertEqual(status, 201, body)
        return body["manual"]["token"]

    def view_key(self, name):
        status, body = self.call("POST", f"/api/admin/accounts/{name}/view-link", {})
        self.assertEqual(status, 200, body)
        return body["url"].split("#token=", 1)[1]

    # ---- 401 vs 403 --------------------------------------------------------
    def test_no_key_or_a_wrong_key_is_401(self):
        for token in (None, "not-a-key"):
            with self.subTest(token=token):
                self.assertEqual(self.call("GET", "/api/summary", token=token)[0], 401)
                self.assertEqual(self.call("POST", "/v1/logs", logs("r1", "s1"), token=token)[0], 401)
                self.assertEqual(self.call("POST", "/ingest/statusline", limits("s1", 5),
                                           token=token)[0], 401)
                self.assertEqual(self.call("GET", "/api/admin/accounts", token=token)[0], 401)

    def test_collector_sends_but_cannot_read_or_manage(self):
        key = self.add("work")
        self.assertEqual(self.call("POST", "/v1/logs", logs("r1", "s1"), token=key)[0], 200)
        status, reply = self.call("POST", "/ingest/statusline", limits("s1", 20), token=key)
        self.assertEqual(status, 200)
        self.assertIn("prefs", reply)  # the status line still gets its settings back
        for path in ("/api/summary", "/api/glance", "/api/alerts", "/api/export.csv",
                     "/api/sessions/s1", "/api/admin/accounts", "/api/admin/settings",
                     "/api/admin/backup.zip"):
            with self.subTest(path=path):
                status, body = self.call("GET", path, token=key)
                self.assertEqual(status, 403, path)
        self.assertEqual(self.call("POST", "/api/admin/accounts", {"name": "x"}, token=key)[0], 403)
        self.assertEqual(self.call("DELETE", "/api/admin/accounts/work", token=key)[0], 403)

    def test_reader_reads_its_account_but_cannot_send_or_manage(self):
        self.add("work")
        reader = self.view_key("work")
        self.assertEqual(self.call("GET", "/api/summary", token=reader)[0], 200)
        self.assertEqual(self.call("POST", "/v1/logs", logs("r1", "s1"), token=reader)[0], 403)
        self.assertEqual(self.call("POST", "/ingest/statusline", limits("s1", 5),
                                   token=reader)[0], 403)
        self.assertEqual(self.call("GET", "/api/admin/accounts", token=reader)[0], 403)
        self.assertEqual(self.call("POST", "/api/admin/settings", {}, token=reader)[0], 403)
        self.assertEqual(self.call("POST", "/api/admin/accounts/work/view-link", {},
                                   token=reader)[0], 403)

    def test_admin_key_no_longer_sends(self):
        status, body = self.call("POST", "/v1/logs", logs("r1", "s1"))
        self.assertEqual(status, 403)
        self.assertNotIn(ADMIN, json.dumps(body))
        self.assertEqual(self.call("POST", "/ingest/statusline", limits("s1", 5))[0], 403)
        self.assertEqual(self.call("GET", "/api/summary")[0], 200)

    def test_old_admin_key_still_sends_and_the_dashboard_warns(self):
        self.assertFalse(any(h["key"] == "legacy-send" for h in self.call("GET", "/api/summary")[1]["health"]))
        self.assertEqual(self.call("POST", "/v1/logs", logs("r1", "s1"), token=OLD_ADMIN)[0], 200)
        health = self.call("GET", "/api/summary")[1]["health"]
        warn = [h for h in health if h["key"] == "legacy-send"]
        self.assertEqual(len(warn), 1)
        self.assertNotIn(OLD_ADMIN, json.dumps(health))
        # a view link doesn't see a warning about the server's own keys
        self.add("work")
        reader = self.view_key("work")
        self.assertFalse(any(h["key"] == "legacy-send"
                             for h in self.call("GET", "/api/summary", token=reader)[1]["health"]))

    def test_admin_access_survives_removing_every_account(self):
        self.add("work")
        self.add("home")
        for a in ("work", "home"):
            self.assertEqual(self.call("DELETE", f"/api/admin/accounts/{a}")[0], 200)
        self.assertEqual(self.call("GET", "/api/admin/accounts")[0], 200)

    # ---- account separation ------------------------------------------------
    def test_two_accounts_are_kept_apart(self):
        work, home = self.add("work"), self.add("home")
        self.call("POST", "/v1/logs", logs("w1", "s-work"), token=work)
        self.call("POST", "/v1/logs", logs("h1", "s-home"), token=home)
        self.call("POST", "/v1/logs", logs("h2", "s-home"), token=home)
        # a limit past the first alert threshold on each account
        self.assertEqual(self.call("POST", "/ingest/statusline", limits("s-work", 91), token=work)[0], 200)
        self.assertEqual(self.call("POST", "/ingest/statusline", limits("s-home", 92), token=home)[0], 200)
        rw, rh = self.view_key("work"), self.view_key("home")
        self.assertNotEqual(rw, rh)

        now = time.time()
        q = f"from={now - 3600}&to={now + 60}"
        for key, mine, other, n in ((rw, "work", "home", 1), (rh, "home", "work", 2)):
            with self.subTest(account=mine):
                d = self.call("GET", f"/api/summary?{q}", token=key)[1]
                self.assertTrue(d["scoped"])
                self.assertFalse(d["admin"])
                self.assertEqual(d["totals"]["requests"], n)
                self.assertEqual({x["session_id"] for x in d["sessions"]}, {f"s-{mine}"})
                # asking for the other account changes nothing
                d2 = self.call("GET", f"/api/summary?{q}&account={other}", token=key)[1]
                self.assertEqual(d2["totals"]["requests"], n)
                # sessions
                self.assertEqual(self.call("GET", f"/api/sessions/s-{mine}", token=key)[0], 200)
                self.assertEqual(self.call("GET", f"/api/sessions/s-{other}", token=key)[0], 404)
                # alerts
                alerts = self.call("GET", "/api/alerts", token=key)[1]["alerts"]
                self.assertTrue(alerts)
                self.assertEqual({a["account"] for a in alerts}, {mine})
                self.assertEqual({a["account"] for a in d["alerts"]}, {mine})
                # CSV export, even when asking for the other account
                csv = self.call("GET", f"/api/export.csv?{q}&account={other}", token=key)[1]
                rows = [r for r in csv.splitlines()[1:] if r.strip()]
                self.assertEqual(len(rows), n)
                self.assertTrue(all(mine in r and other not in r for r in rows), rows)
                # glance
                g = self.call("GET", "/api/glance", token=key)[1]
                self.assertEqual(g["worst"]["account"], mine)
        # the admin sees both
        d = self.call("GET", f"/api/summary?{q}")[1]
        self.assertEqual(d["totals"]["requests"], 3)

    def test_shared_sending_key_cannot_write_into_a_keyed_account(self):
        self.add("work")
        shared = self.auth.collector_for_profile(None)
        status, body = self.call("POST", "/ingest/statusline", limits("s1", 50, account="work"),
                                 token=shared)
        self.assertEqual(status, 403)
        self.assertNotIn("forecast", body)
        self.assertEqual(self.call("POST", "/v1/logs", logs("r1", "s1", **{"iometer.account": "work"}),
                                   token=shared)[0], 403)
        # an account without a key of its own is fine, and so is no label at all
        self.assertEqual(self.call("POST", "/ingest/statusline", limits("s2", 50, account="lab"),
                                   token=shared)[0], 200)
        self.assertEqual(self.call("POST", "/v1/logs", logs("r2", "s3"), token=shared)[0], 200)
        d = self.call("GET", "/api/summary?hours=1")[1]
        self.assertEqual(d["totals"]["requests"], 1)

    def test_account_key_ignores_the_label_it_sends(self):
        work = self.add("work")
        self.add("home")
        self.call("POST", "/v1/logs", logs("r1", "s1", **{"iometer.account": "home"}), token=work)
        rh = self.view_key("home")
        self.assertEqual(self.call("GET", "/api/summary?hours=1", token=rh)[1]["totals"]["requests"], 0)

    def test_view_link_can_be_turned_off(self):
        self.add("work")
        reader = self.view_key("work")
        self.assertEqual(self.view_key("work"), reader)  # one link per account
        rows = self.call("GET", "/api/admin/accounts")[1]["accounts"]
        self.assertTrue(next(a for a in rows if a["account"] == "work")["view_link"])
        status, body = self.call("POST", "/api/admin/accounts/work/view-link", {"off": True})
        self.assertEqual((status, body["removed"]), (200, True))
        self.assertEqual(self.call("GET", "/api/summary", token=reader)[0], 401)
        self.assertNotEqual(self.view_key("work"), reader)
        self.assertEqual(self.call("POST", "/api/admin/accounts/nobody/view-link", {})[0], 404)

    def test_link_for_another_computer_carries_a_sending_key(self):
        self.add("work")
        body = self.call("POST", "/api/admin/accounts/work/link", {})[1]
        key = body["manual"]["token"]
        self.assertEqual(self.call("POST", "/v1/logs", logs("r1", "s1"), token=key)[0], 200)
        self.assertEqual(self.call("GET", "/api/summary", token=key)[0], 403)
        self.assertNotIn(ADMIN, json.dumps(body))

    def test_old_account_keys_keep_reading_and_sending(self):
        spec = json.loads(self.accounts.read_text(encoding="utf-8"))
        spec["tokens"]["test-old-account-key"] = {"account": "legacy"}
        self.accounts.write_text(json.dumps(spec), encoding="utf-8")
        self.assertEqual(self.call("POST", "/v1/logs", logs("r1", "s1"),
                                   token="test-old-account-key")[0], 200)
        d = self.call("GET", "/api/summary?hours=1", token="test-old-account-key")[1]
        self.assertEqual(d["totals"]["requests"], 1)
        self.assertTrue(d["scoped"])

    # ---- moving profiles off the dashboard key -----------------------------
    def wire(self, name, token, account=None, **kw):
        d = self.home / name
        connect.wire("http://127.0.0.1:1", token, account, config_dir=d, data_dir=self.data,
                     mod=False, launcher=False, **kw)
        return d

    def settings(self, d):
        return json.loads((d / "settings.json").read_text(encoding="utf-8"))

    def client(self, d, account=None):
        return json.loads((self.data / "clients" / f"{connect.safe_key(account)}.json")
                          .read_text(encoding="utf-8"))

    def test_profiles_move_off_the_admin_key(self):
        plain = self.wire(".claude", OLD_ADMIN)
        named = self.wire(".claude-work", OLD_ADMIN, account="work")
        changed = server.migrate_profile_keys(self.data, self.auth)
        self.assertEqual(len(changed), 2)

        for d, account in ((plain, None), (named, "work")):
            with self.subTest(profile=d.name):
                key = self.client(d, account)["token"]
                self.assertNotEqual(key, OLD_ADMIN)
                p = self.auth.principal("Bearer " + key)
                self.assertEqual((p["role"], p["can_send"], p["can_read"]), ("collector", True, False))
                self.assertEqual(p["account"], account)
                header = self.settings(d)["env"]["OTEL_EXPORTER_OTLP_LOGS_HEADERS"]
                self.assertEqual(header, f"Authorization=Bearer {key}")
                rec = next(r for r in connect.load_profiles(self.data) if r["account"] == account)
                self.assertEqual(rec["envSet"]["OTEL_EXPORTER_OTLP_LOGS_HEADERS"], header)
                self.assertEqual(self.call("POST", "/v1/logs", logs(f"r-{d.name}", "s1"), token=key)[0], 200)
        # nothing more to do the second time; the old key still sends while other
        # computers move over
        self.assertEqual(server.migrate_profile_keys(self.data, self.auth), [])
        self.assertEqual(self.call("POST", "/v1/logs", logs("r-old", "s2"), token=OLD_ADMIN)[0], 200)
        # disconnecting still takes everything back out
        connect.unwire(config_dir=plain, data_dir=self.data)
        self.assertNotIn("env", self.settings(plain))

    def test_migration_reuses_the_account_key_and_keeps_hand_edits(self):
        work = self.add("work")
        d = self.wire(".claude-work", OLD_ADMIN, account="work")
        s = self.settings(d)
        s["env"]["OTEL_EXPORTER_OTLP_LOGS_HEADERS"] = "Authorization=Bearer my-own-collector"
        (d / "settings.json").write_text(json.dumps(s), encoding="utf-8")
        server.migrate_profile_keys(self.data, self.auth)
        self.assertEqual(self.client(d, "work")["token"], work)
        self.assertEqual(self.settings(d)["env"]["OTEL_EXPORTER_OTLP_LOGS_HEADERS"],
                         "Authorization=Bearer my-own-collector")

    def test_migration_leaves_send_only_and_new_keys_alone(self):
        work = self.add("work")
        d = self.wire(".claude-work", work, account="work")
        before = self.settings(d)
        self.assertEqual(server.migrate_profile_keys(self.data, self.auth), [])
        self.assertEqual(self.settings(d), before)
        # never turns a limited key into an admin one, nor reuses the admin key
        spec = json.loads(self.accounts.read_text(encoding="utf-8"))["tokens"]
        self.assertFalse(any(v.get("admin") for k, v in spec.items() if k not in (ADMIN, OLD_ADMIN)))

    def test_open_server_has_nothing_to_move(self):
        open_auth = server.Auth("", Path(self.tmp.name) / "none.json")
        self.wire(".claude", "")
        self.assertEqual(server.migrate_profile_keys(self.data, open_auth), [])


if __name__ == "__main__":
    unittest.main()
