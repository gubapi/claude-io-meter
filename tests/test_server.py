"""
End-to-end tests: start the real server on a free port and talk HTTP to it.

    python3 -m unittest discover -s tests -v
"""
import gzip
import http.client
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

import server  # noqa: E402

ADMIN, WORK_TOK, HOME_TOK = "admin-token", "work-token", "home-token"


def s(v):
    return {"stringValue": str(v)}


def i(v):
    return {"intValue": str(int(v))}


def otlp(records, resource=None):
    return {"resourceLogs": [{
        "resource": {"attributes": [{"key": k, "value": s(v)} for k, v in (resource or {}).items()]},
        "scopeLogs": [{"logRecords": records}]}]}


def req_event(rid, sid, inp=100, out=50, email=None, ts=None):
    attrs = {"event.name": s("api_request"), "session.id": s(sid), "request_id": s(rid),
             "input_tokens": i(inp), "output_tokens": i(out), "cache_read_tokens": i(1000),
             "model": s("claude-opus-5-5"), "cost_usd": {"doubleValue": 0.01}}
    if email:
        attrs["user.email"] = s(email)
    return {"timeUnixNano": str(int((ts or time.time()) * 1e9)),
            "attributes": [{"key": k, "value": v} for k, v in attrs.items()]}


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmp.name)
        cls.accounts = tmp / "accounts.json"
        cls.accounts.write_text(json.dumps({
            "tokens": {WORK_TOK: {"account": "work"}, HOME_TOK: {"account": "personal"}},
            "aliases": {"Me@Home.example": "personal"},
        }))
        cls.db = str(tmp / "t.db")
        auth = server.Auth(ADMIN, cls.accounts)
        cls.srv = server.Server(("127.0.0.1", 0), server.Store(cls.db), auth, False)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.srv.store.db.close()
        cls.tmp.cleanup()

    def call(self, method, path, body=None, token=ADMIN, headers=None, raw=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = {"Content-Type": "application/json", **(headers or {})}
        if token:
            h["Authorization"] = f"Bearer {token}"
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        payload = r.read()
        c.close()
        try:
            return r.status, json.loads(payload or b"null")
        except ValueError:
            return r.status, payload

    def summary(self, token=ADMIN, **q):
        qs = "&".join(f"{k}={v}" for k, v in {"hours": 24, **q}.items())
        status, body = self.call("GET", f"/api/summary?{qs}", token=token)
        self.assertEqual(status, 200, body)
        return body

    # ------------------------------------------------------------------
    def test_auth(self):
        self.assertEqual(self.call("GET", "/api/summary", token=None)[0], 401)
        self.assertEqual(self.call("GET", "/api/summary", token="nope")[0], 401)
        self.assertEqual(self.call("GET", "/healthz", token=None)[0], 200)
        self.assertEqual(self.call("GET", "/", token=None)[0], 200)

    def test_protobuf_rejected(self):
        status, body = self.call("POST", "/v1/logs", raw=b"\x0a\x00",
                                 headers={"Content-Type": "application/x-protobuf"})
        self.assertEqual(status, 415)
        self.assertIn("http/json", body["error"])

    def test_dedupe_gzip_chunked(self):
        body = gzip.compress(json.dumps(otlp([req_event("r-dup", "s-dup", 7, 3)])).encode())
        for _ in range(3):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            c.putrequest("POST", "/v1/logs")
            for k, v in {"Content-Type": "application/json", "Content-Encoding": "gzip",
                         "Transfer-Encoding": "chunked", "Authorization": f"Bearer {ADMIN}"}.items():
                c.putheader(k, v)
            c.endheaders()
            half = len(body) // 2
            for part in (body[:half], body[half:]):
                c.send(b"%x\r\n" % len(part) + part + b"\r\n")
            c.send(b"0\r\n\r\n")
            self.assertEqual(c.getresponse().status, 200)
            c.close()
        status, d = self.call("GET", "/api/sessions/s-dup")
        self.assertEqual(len(d["requests"]), 1)
        self.assertEqual(d["requests"][0]["input_tokens"], 7)

    def test_token_bound_account(self):
        # the event claims another account; the work token wins
        self.call("POST", "/v1/logs", otlp([req_event("r-w1", "s-w1", email="me@home.example")],
                                           {"iometer.account": "personal"}), token=WORK_TOK)
        status, d = self.call("GET", "/api/sessions/s-w1")
        self.assertEqual(d["requests"][0]["account"], "work")

    def test_identity_alias_and_session_join(self):
        # identity only, mapped through the case-insensitive alias
        self.call("POST", "/v1/logs", otlp([req_event("r-a1", "s-a1", email="ME@HOME.EXAMPLE")]))
        # status line with no label picks up the session's account
        self.call("POST", "/ingest/statusline", {
            "session_id": "s-a1", "rate_limits": {"five_hour": {"used_percentage": 12,
                                                                "resets_at": time.time() + 999}}})
        d = self.summary(account="personal")
        self.assertIn("s-a1", [x["session_id"] for x in d["sessions"]])
        self.assertEqual(d["limits"]["five_hour_pct"], 12)

    def test_label_retags_history(self):
        # telemetry arrives first under an email identity...
        self.call("POST", "/v1/logs", otlp([req_event("r-l1", "s-l1", email="x@corp.example")]))
        self.call("POST", "/ingest/statusline", {"session_id": "s-l1", "rate_limits": {
            "seven_day": {"used_percentage": 40, "resets_at": time.time() + 9999}}})
        # ...then the status line labels the session; history follows the label
        self.call("POST", "/ingest/statusline", {"session_id": "s-l1", "account": "client-a"})
        self.call("POST", "/v1/logs", otlp([req_event("r-l2", "s-l1", email="x@corp.example")]))
        d = self.summary(account="client-a")
        self.assertEqual(d["totals"]["requests"], 2)
        self.assertEqual(d["limits"]["seven_day_pct"], 40)
        self.assertEqual(self.summary(account="x@corp.example")["totals"]["requests"], 0)

    def test_scoped_token_reads(self):
        self.call("POST", "/v1/logs", otlp([req_event("r-h1", "s-h1")]), token=HOME_TOK)
        self.call("POST", "/v1/logs", otlp([req_event("r-w9", "s-w9")]), token=WORK_TOK)
        d = self.summary(token=HOME_TOK, account="work")  # asking for work is ignored
        self.assertTrue(d["scoped"])
        self.assertEqual({a["account"] for a in d["accounts"]}, {"personal"})
        self.assertTrue(all(x["account"] == "personal" for x in d["sessions"]))
        self.assertEqual(self.call("GET", "/api/sessions/s-w9", token=HOME_TOK)[0], 404)
        self.assertEqual(self.call("GET", "/api/sessions/s-h1", token=HOME_TOK)[0], 200)
        admin = self.summary()
        self.assertFalse(admin["scoped"])
        self.assertTrue({"personal", "work"} <= {a["account"] for a in admin["accounts"]})

    def test_series_matches_totals(self):
        d = self.summary(hours=168, tz=-300)
        self.assertEqual(sum(r["requests"] for r in d["series"]), d["totals"]["requests"])
        self.assertEqual(d["step"], 86400)


class MigrationTest(unittest.TestCase):
    def test_v01_database_upgrades(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "old.db")
            con = sqlite3.connect(db)
            con.executescript("""
                CREATE TABLE requests (request_id TEXT PRIMARY KEY, ts REAL NOT NULL,
                  session_id TEXT, prompt_id TEXT, model TEXT,
                  input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
                  cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                  cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
                  cost_usd REAL NOT NULL DEFAULT 0, duration_ms INTEGER,
                  query_source TEXT, agent_name TEXT);
                CREATE TABLE sessions (session_id TEXT PRIMARY KEY, first_seen REAL, last_seen REAL,
                  name TEXT, project TEXT, model TEXT, version TEXT, ctx_used_pct REAL,
                  ctx_window INTEGER, ctx_input_tokens INTEGER, cost_total_usd REAL);
                CREATE TABLE limits (ts REAL NOT NULL, five_hour_pct REAL, five_hour_resets REAL,
                  seven_day_pct REAL, seven_day_resets REAL);
                INSERT INTO requests (request_id, ts, session_id, input_tokens) VALUES ('old', 1, 's', 5);
            """)
            con.commit()
            con.close()
            store = server.Store(db)
            d = store.summary(24 * 90, 0)
            store.db.close()
            self.assertEqual(d["accounts"][0]["account"], "default")


class StatuslineTest(unittest.TestCase):
    def run_sl(self, payload, *args, env=None):
        e = {**os.environ, "NO_COLOR": "1", "IOMETER_DISABLE": "1", **(env or {})}
        out = subprocess.run([sys.executable, str(ROOT / "app" / "statusline.py"), *args],
                             input=json.dumps(payload), capture_output=True, text=True, env=e,
                             encoding="utf-8")
        return out.stdout.strip()

    def test_render(self):
        line = self.run_sl({
            "model": {"display_name": "Opus"},
            "context_window": {"used_percentage": 34, "current_usage": {
                "input_tokens": 1200, "output_tokens": 850,
                "cache_read_input_tokens": 45000, "cache_creation_input_tokens": 3000}},
            "rate_limits": {"five_hour": {"used_percentage": 83.4, "resets_at": time.time() + 7800}},
        }, "--account", "work")
        self.assertTrue(line.startswith("[work] Opus │ ctx 34% │ 5h 83% ↻2h"), line)
        self.assertTrue(line.endswith("last ↑1.2k+48.0kc ↓850"), line)

    def test_utf8_input_with_accents(self):
        payload = json.dumps({"model": {"display_name": "Opus"}, "session_name": "Año nuevo",
                              "workspace": {"project_dir": "C:/Users/José/Proyectos/Café"}},
                             ensure_ascii=False).encode("utf-8")
        e = {**os.environ, "NO_COLOR": "1", "IOMETER_DISABLE": "1"}
        out = subprocess.run([sys.executable, str(ROOT / "app" / "statusline.py")], input=payload,
                             capture_output=True, env=e)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(out.stdout.decode("utf-8").startswith("Opus"))
        import statusline
        self.assertEqual(statusline.trim(json.loads(payload), None)["project"], "Café")

    def test_config_file_and_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "c.json"
            cfg.write_text(json.dumps({"account": "from-file", "url": "http://x"}))
            self.assertTrue(self.run_sl({}, "--config", str(cfg)).startswith("[from-file]"))
            self.assertTrue(self.run_sl({}, "--config", str(cfg),
                                        env={"IOMETER_ACCOUNT": "from-env"}).startswith("[from-env]"))
            self.assertTrue(self.run_sl({}, "--config", str(cfg), "--account=cli",
                                        env={"IOMETER_ACCOUNT": "from-env"}).startswith("[cli]"))

    def test_trim_keeps_no_paths(self):
        import statusline
        t = statusline.trim({"cwd": "/home/me/secret/proj", "transcript_path": "/x.jsonl",
                             "workspace": {"project_dir": "/home/me/secret/proj"}}, "a")
        blob = json.dumps(t)
        self.assertNotIn("/home/me", blob)
        self.assertNotIn("transcript", blob)
        self.assertEqual(t["project"], "proj")


if __name__ == "__main__":
    unittest.main()
