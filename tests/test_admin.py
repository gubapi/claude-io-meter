"""The dashboard's account manager: hot add, links, aliases, revoke, local wiring."""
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

import server  # noqa: E402


def s(v):
    return {"stringValue": str(v)}


def event(rid, sid, email=None):
    attrs = {"event.name": s("api_request"), "session.id": s(sid), "request_id": s(rid),
             "input_tokens": {"intValue": "10"}, "output_tokens": {"intValue": "5"}}
    if email:
        attrs["user.email"] = s(email)
    return {"resourceLogs": [{"scopeLogs": [{"logRecords": [{
        "timeUnixNano": str(int(time.time() * 1e9)),
        "attributes": [{"key": k, "value": v} for k, v in attrs.items()]}]}]}]}


class AdminTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.home = t / "home"
        self.home.mkdir()
        self.envpatch = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        self.envpatch.start()
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        self.accounts = t / "accounts.json"
        # an open server: no tokens at all, like a fresh local install
        auth = server.Auth("", self.accounts)
        self.srv = server.Server(("127.0.0.1", 0), server.Store(str(t / "t.db")), auth, False,
                                 data_dir=t / "data")
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.token = None

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.srv.store.db.close()
        self.envpatch.stop()
        self.tmp.cleanup()

    def call(self, method, path, body=None, token="__self__", headers=None):
        token = self.token if token == "__self__" else token
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = {"Content-Type": "application/json", **(headers or {})}
        if token:
            h["Authorization"] = f"Bearer {token}"
        c.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=h)
        r = c.getresponse()
        raw = r.read()
        c.close()
        try:
            return r.status, json.loads(raw)
        except ValueError:
            return r.status, raw.decode()

    def add(self, name, **kw):
        status, body = self.call("POST", "/api/admin/accounts", {"name": name, **kw})
        self.assertEqual(status, 201, body)
        if body.get("admin_token"):
            self.token = body["admin_token"]
        return body

    # ------------------------------------------------------------------
    def test_first_account_secures_an_open_server(self):
        self.assertEqual(self.call("GET", "/api/admin/accounts")[0], 200)  # open
        body = self.add("personal")
        self.assertTrue(body["admin_token"])
        self.assertEqual(self.call("GET", "/api/summary", token=None)[0], 401)
        self.assertEqual(self.call("GET", "/api/summary")[0], 200)
        # second account: no new admin token
        self.assertIsNone(self.add("work")["admin_token"])

    def test_new_token_works_immediately(self):
        body = self.add("work")
        tok = body["manual"]["token"]
        status, _ = self.call("POST", "/v1/logs", event("r1", "s1"), token=tok)
        self.assertEqual(status, 200)
        _, d = self.call("GET", "/api/summary?account=work")
        self.assertEqual(d["totals"]["requests"], 1)
        # and that token is scoped: it can't manage accounts
        self.assertEqual(self.call("GET", "/api/admin/accounts", token=tok)[0], 403)

    def test_duplicate_and_bad_names(self):
        self.add("work")
        self.assertEqual(self.call("POST", "/api/admin/accounts", {"name": "work"})[0], 409)
        self.assertEqual(self.call("POST", "/api/admin/accounts", {"name": "has space"})[0], 400)
        self.assertEqual(self.call("POST", "/api/admin/accounts", {"name": "default"})[0], 400)

    def test_connect_links(self):
        body = self.add("work", remote_config_dir="~/.claude-work")
        code = body["link"]["windows"].split("/connect/")[1].split(".ps1")[0]
        status, ps = self.call("GET", f"/connect/{code}.ps1", token=None)
        self.assertEqual(status, 200)
        self.assertIn("-Account 'work'", ps)
        self.assertIn("-ClaudeConfigDir '~/.claude-work'", ps)
        self.assertIn(body["manual"]["token"], ps)
        # configuration only: the code comes from the GitHub release, never from /dist (H3)
        self.assertIn(server.INSTALLER_URL, ps)
        self.assertIn(f"-Ref 'v{server.VERSION}'", ps)
        self.assertNotIn("/dist/", ps)
        status, sh = self.call("GET", f"/connect/{code}.sh", token=None)
        self.assertEqual(status, 200)
        self.assertIn("connect.py\" wire", sh)
        self.assertNotIn("/dist/", sh)
        boot = sh.split("<<'IOMETER_SETUP'\n", 1)[1].split("IOMETER_SETUP\n", 1)[0]
        compile(boot, "setup", "exec")
        self.assertIn("install_client(app, sys.argv[2], fallback_latest=True)", boot)
        self.assertEqual(self.call("GET", "/connect/nope.ps1", token=None)[0], 410)
        # fresh link for an existing account
        status, again = self.call("POST", "/api/admin/accounts/work/link", {})
        self.assertEqual(status, 200)
        self.assertNotEqual(again["link"]["windows"], body["link"]["windows"])

    def test_dist_files(self):
        # still served for clients set up by v0.6.1 and earlier (see DIST_FILES)
        for f in ("statusline.py", "connect.py", "verify.py", "VERSION", "install.ps1", "uninstall.ps1"):
            self.assertEqual(self.call("GET", f"/dist/{f}", token=None)[0], 200, f)
        self.assertEqual(self.call("GET", "/dist/server.py", token=None)[0], 404)
        self.assertEqual(self.call("GET", "/dist/../app/server.py", token=None)[0], 404)

    def test_alias_names_an_identity_and_moves_history(self):
        self.add("personal")
        col = self.srv.auth.create_collector()  # a profile with no account name sends with this
        self.call("POST", "/v1/logs", event("r9", "s9", email="Me@Corp.example"), token=col)
        _, admin = self.call("GET", "/api/admin/accounts")
        self.assertIn("Me@Corp.example", [u["identity"] for u in admin["unlinked"]])
        status, _ = self.call("POST", "/api/admin/aliases", {"identity": "Me@Corp.example", "name": "work"})
        self.assertEqual(status, 200)
        _, d = self.call("GET", "/api/summary?account=work")
        self.assertEqual(d["totals"]["requests"], 1)
        # new data with that identity lands on the name too
        self.call("POST", "/v1/logs", event("r10", "s10", email="me@corp.example"), token=col)
        _, d = self.call("GET", "/api/summary?account=work")
        self.assertEqual(d["totals"]["requests"], 2)

    def test_revoke_takes_effect_immediately(self):
        tok = self.add("temp")["manual"]["token"]
        self.assertEqual(self.call("POST", "/v1/logs", event("r2", "s2"), token=tok)[0], 200)
        status, body = self.call("DELETE", "/api/admin/accounts/temp")
        self.assertEqual(status, 200, body)
        self.assertEqual(self.call("POST", "/v1/logs", event("r3", "s3"), token=tok)[0], 401)

    def test_wire_on_this_computer(self):
        body = self.add("work", wire_local=True, launcher=True)
        self.assertIsNone(body.get("wire_error"), body.get("wire_error"))
        settings = json.loads((self.home / ".claude-work" / "settings.json").read_text(encoding="utf-8"))
        self.assertIn("statusline.py", settings["statusLine"]["command"])
        self.assertIn("claude-work", Path(body["wired"]["launcher"]["path"]).name)
        _, admin = self.call("GET", "/api/admin/accounts")
        self.assertEqual(admin["local"]["profiles"][0]["account"], "work")
        # revoke + disconnect undoes the wiring
        self.call("DELETE", "/api/admin/accounts/work?disconnect=1")
        self.assertNotIn("statusLine",
                         json.loads((self.home / ".claude-work" / "settings.json").read_text(encoding="utf-8")))

    def test_wiring_outside_home_is_refused(self):
        body = self.add("x", wire_local=True, config_dir="/etc/claude")
        self.assertIn("inside", body["wire_error"])

    def test_browser_write_guards(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("POST", "/api/admin/accounts", body=b'{"name":"evil"}',
                  headers={"Content-Type": "text/plain"})
        self.assertEqual(c.getresponse().status, 415)
        c.close()
        status, _ = self.call("POST", "/api/admin/accounts", {"name": "evil"},
                              headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)


if __name__ == "__main__":
    unittest.main()
