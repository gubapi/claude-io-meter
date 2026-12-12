#!/usr/bin/env python3
"""
claude-io-meter: a self-hosted token I/O meter for Claude Code.

It takes data from two first-party feeds. Both come from your own machine(s):

  1. OpenTelemetry log events that Claude Code exports itself.
     Each `claude_code.api_request` event carries that request's input, output
     and cache tokens, model, duration and an API-equivalent cost estimate.
  2. The status line JSON that Claude Code pipes to your statusLine script
     (see statusline.py). It adds context-window usage and the 5-hour / 7-day
     rate-limit percentages that Pro/Max/Ultra plans get.

Several accounts can share one server. Each request, session and rate-limit
sample is tagged with an account, resolved in this order:

  1. the account bound to the bearer token that sent it (accounts.json)
  2. an explicit label: IOMETER_ACCOUNT (status line) or the OTel resource
     attribute iometer.account
  3. the identity Claude Code puts on its telemetry (user.email,
     user.account_uuid), optionally renamed through "aliases" in accounts.json
  4. the account already known for that session_id
  5. "default"

The server never talks to Anthropic, never reads ~/.claude credentials, and
never sees prompt or response text (Claude Code redacts those from telemetry
by default; this server keeps only token counts anyway).

Stdlib only. Python 3.9+.

    python3 server.py                     # 127.0.0.1:8787, ./iometer.db
    IOMETER_TOKEN=secret python3 server.py --host 0.0.0.0
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import hmac
import json
import os
import sqlite3
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

HERE = Path(__file__).resolve().parent
try:
    VERSION = (HERE / "VERSION").read_text().strip()
except OSError:
    VERSION = "dev"
MAX_BODY = 5 * 1024 * 1024
LIMIT_SAMPLE_EVERY = 60  # seconds between unchanged rate-limit samples
DEFAULT_ACCOUNT = "default"
ACCT = f"COALESCE(account,'{DEFAULT_ACCOUNT}')"

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    request_id            TEXT PRIMARY KEY,
    ts                    REAL NOT NULL,
    session_id            TEXT,
    prompt_id             TEXT,
    model                 TEXT,
    input_tokens          INTEGER NOT NULL DEFAULT 0,
    output_tokens         INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens     INTEGER NOT NULL DEFAULT 0,
    cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd              REAL    NOT NULL DEFAULT 0,
    duration_ms           INTEGER,
    query_source          TEXT,
    agent_name            TEXT,
    account               TEXT
);
CREATE TABLE IF NOT EXISTS sessions (
    session_id        TEXT PRIMARY KEY,
    first_seen        REAL,
    last_seen         REAL,
    name              TEXT,
    project           TEXT,
    model             TEXT,
    version           TEXT,
    ctx_used_pct      REAL,
    ctx_window        INTEGER,
    ctx_input_tokens  INTEGER,
    cost_total_usd    REAL,
    account           TEXT,
    account_strong    INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS limits (
    ts                REAL NOT NULL,
    five_hour_pct     REAL,
    five_hour_resets  REAL,
    seven_day_pct     REAL,
    seven_day_resets  REAL,
    account           TEXT,
    session_id        TEXT
);
"""

# columns added after v0.1; applied to older databases on startup
MIGRATIONS = {
    "requests": [("account", "TEXT")],
    "sessions": [("account", "TEXT"), ("account_strong", "INTEGER NOT NULL DEFAULT 0")],
    "limits": [("account", "TEXT"), ("session_id", "TEXT")],
}

INDEXES = """
CREATE INDEX IF NOT EXISTS ix_requests_ts      ON requests(ts);
CREATE INDEX IF NOT EXISTS ix_requests_session ON requests(session_id, ts);
CREATE INDEX IF NOT EXISTS ix_requests_account ON requests(account, ts);
CREATE INDEX IF NOT EXISTS ix_sessions_account ON sessions(account, last_seen);
CREATE INDEX IF NOT EXISTS ix_limits_ts        ON limits(ts);
CREATE INDEX IF NOT EXISTS ix_limits_account   ON limits(account, ts);
CREATE INDEX IF NOT EXISTS ix_limits_session   ON limits(session_id);
"""

IDENTITY_KEYS = ("iometer.account", "user.email", "user.account_uuid", "user.account_id")


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def _int(x) -> int:
    try:
        return int(float(x))
    except (TypeError, ValueError):
        return 0


def _float(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _get(d, *path):
    for p in path:
        if not isinstance(d, dict):
            return None
        d = d.get(p)
    return d


def _clean(s, n=120):
    s = str(s).strip() if s is not None else ""
    return s[:n] or None


# --------------------------------------------------------------------------
# auth and account mapping
# --------------------------------------------------------------------------
class Auth:
    """
    Tokens:
      IOMETER_TOKEN (env)        admin: ingests anything, reads every account
      accounts.json "tokens"     per-token {"account": "work"} or {"admin": true}

    With no tokens at all the server is open (fine on 127.0.0.1).
    accounts.json is re-read whenever its modification time changes.
    """

    def __init__(self, admin_token: str, path: Path):
        self.admin_token = admin_token
        self.path = path
        self.mtime = None
        self.tokens: dict[str, dict] = {}
        self.aliases: dict[str, str] = {}
        self._lock = threading.Lock()
        self._reload()

    def _reload(self):
        with self._lock:
            try:
                mtime = self.path.stat().st_mtime
            except OSError:
                mtime = None
            if mtime == self.mtime and self.mtime is not None:
                return
            tokens, aliases = {}, {}
            if self.admin_token:
                tokens[self.admin_token] = {"admin": True, "account": None}
            if mtime is not None:
                try:
                    data = json.loads(self.path.read_text(encoding="utf-8"))
                    for tok, spec in (data.get("tokens") or {}).items():
                        spec = spec or {}
                        tokens[str(tok)] = {"admin": bool(spec.get("admin")),
                                            "account": _clean(spec.get("account"))}
                    aliases = {str(k).lower(): str(v)
                               for k, v in (data.get("aliases") or {}).items()}
                except (OSError, ValueError, AttributeError) as e:
                    sys.stderr.write(f"warning: could not read {self.path}: {e}\n")
            self.tokens, self.aliases, self.mtime = tokens, aliases, mtime

    @property
    def open(self) -> bool:
        return not self.tokens

    def principal(self, header: str):
        """Return {"admin": bool, "account": str|None}, or None when refused."""
        self._reload()
        if self.open:
            return {"admin": True, "account": None}
        if not header.startswith("Bearer "):
            return None
        got = header[7:].strip().encode()
        match = None
        for tok, p in self.tokens.items():
            if hmac.compare_digest(got, tok.encode()):
                match = p
        if match and (match["admin"] or match["account"]):
            return match
        return None

    def alias(self, value):
        if value is None:
            return None
        v = _clean(value)
        return self.aliases.get(v.lower(), v) if v else None

    def resolve(self, ident: dict, principal) -> tuple:
        """(account, strong) for one OTel event or status line snapshot."""
        if principal and principal.get("account"):
            return principal["account"], True
        label = self.alias(ident.get("iometer.account") or ident.get("account"))
        if label:
            return label, True
        for key in ("user.email", "user.account_uuid", "user.account_id"):
            v = self.alias(ident.get(key))
            if v:
                return v, False
        return None, False


# --------------------------------------------------------------------------
# OTLP/HTTP JSON parsing (logs signal)
# --------------------------------------------------------------------------
def _any_value(v):
    """Decode an OTLP AnyValue (proto3 JSON mapping)."""
    if not isinstance(v, dict):
        return v
    for key in ("stringValue", "boolValue", "doubleValue", "bytesValue"):
        if key in v:
            return v[key]
    if "intValue" in v:  # int64 arrives as a JSON string
        return _int(v["intValue"])
    if "arrayValue" in v:
        return [_any_value(x) for x in v["arrayValue"].get("values", [])]
    if "kvlistValue" in v:
        return _attrs(v["kvlistValue"].get("values", []))
    return None


def _attrs(items) -> dict:
    out = {}
    for a in items or []:
        if isinstance(a, dict) and "key" in a:
            out[a["key"]] = _any_value(a.get("value", {}))
    return out


def _record_ts(rec: dict, attrs: dict) -> float:
    for key in ("timeUnixNano", "observedTimeUnixNano"):
        n = _int(rec.get(key))
        if n > 0:
            return n / 1e9
    s = attrs.get("event.timestamp")
    if isinstance(s, str):
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return time.time()


def parse_api_requests(payload: dict) -> list[dict]:
    """Pull claude_code.api_request events out of an ExportLogsServiceRequest."""
    rows = []
    for rl in payload.get("resourceLogs") or []:
        resource = _attrs(_get(rl, "resource", "attributes"))
        for sl in rl.get("scopeLogs") or []:
            for rec in sl.get("logRecords") or []:
                a = dict(resource)
                a.update(_attrs(rec.get("attributes")))
                name = a.get("event.name") or _any_value(rec.get("body") or {}) or ""
                if str(name).split(".")[-1] != "api_request":
                    continue
                ts = _record_ts(rec, a)
                row = {
                    "ts": ts,
                    "session_id": a.get("session.id"),
                    "prompt_id": a.get("prompt.id"),
                    "model": a.get("model"),
                    "input_tokens": _int(a.get("input_tokens")),
                    "output_tokens": _int(a.get("output_tokens")),
                    "cache_read_tokens": _int(a.get("cache_read_tokens")),
                    "cache_creation_tokens": _int(a.get("cache_creation_tokens")),
                    "cost_usd": _float(a.get("cost_usd"))
                    or (_int(a.get("cost_usd_micros")) / 1e6),
                    "duration_ms": _int(a.get("duration_ms")) or None,
                    "query_source": a.get("query_source"),
                    "agent_name": a.get("agent.name"),
                    "_ident": {k: a.get(k) for k in IDENTITY_KEYS},
                }
                rid = a.get("request_id") or a.get("client_request_id")
                if not rid:  # should not happen, but keep re-sends idempotent
                    key = json.dumps([row["session_id"], ts, row["input_tokens"],
                                      row["output_tokens"]]).encode()
                    rid = "anon-" + hashlib.sha1(key).hexdigest()[:20]
                row["request_id"] = str(rid)
                rows.append(row)
    return rows


# --------------------------------------------------------------------------
# storage
# --------------------------------------------------------------------------
class Store:
    def __init__(self, path: str):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        for table, cols in MIGRATIONS.items():
            have = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
            for col, typ in cols:
                if col not in have:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        self.db.executescript(INDEXES)
        self.db.commit()
        self._last_limit: dict[str, tuple] = {}

    # ---- account bookkeeping (call with self.lock held) ------------------
    def _session_account(self, sid: str, acct, strong: bool, ts: float):
        """
        Make sure the session row exists and settle its account.
        Explicit labels (strong) win and re-tag the session's history; telemetry
        identity (weak) fills a gap but never overrides a label.
        Returns the account this session's data should carry.
        """
        cur = self.db.execute(
            "SELECT account, account_strong FROM sessions WHERE session_id = ?", (sid,)
        ).fetchone()
        if cur is None:
            self.db.execute(
                "INSERT INTO sessions (session_id, first_seen, last_seen, account, account_strong)"
                " VALUES (?,?,?,?,?)", (sid, ts, ts, acct, int(bool(strong and acct))))
            return acct
        old, old_strong = cur["account"], cur["account_strong"]
        if strong and acct:
            if old != acct or not old_strong:
                self.db.execute("UPDATE sessions SET account=?, account_strong=1 WHERE session_id=?",
                                (acct, sid))
                self.db.execute("UPDATE requests SET account=? WHERE session_id=?", (acct, sid))
                self.db.execute("UPDATE limits SET account=? WHERE session_id=?", (acct, sid))
            return acct
        if old_strong or not acct:
            return old
        if not old:
            self.db.execute("UPDATE sessions SET account=? WHERE session_id=?", (acct, sid))
            self.db.execute("UPDATE requests SET account=? WHERE session_id=? AND account IS NULL",
                            (acct, sid))
            self.db.execute("UPDATE limits SET account=? WHERE session_id=? AND account IS NULL",
                            (acct, sid))
        return acct

    # ---- writes ---------------------------------------------------------
    def add_requests(self, rows: list[dict]) -> int:
        """rows need 'account' and 'strong' keys (see Auth.resolve)."""
        if not rows:
            return 0
        cols = ("request_id", "ts", "session_id", "prompt_id", "model",
                "input_tokens", "output_tokens", "cache_read_tokens",
                "cache_creation_tokens", "cost_usd", "duration_ms",
                "query_source", "agent_name", "account")
        sql = (f"INSERT OR IGNORE INTO requests ({','.join(cols)}) "
               f"VALUES ({','.join('?' * len(cols))})")
        added = 0
        with self.lock:
            for r in rows:
                sid = r["session_id"]
                if sid:
                    r["account"] = self._session_account(sid, r["account"], r["strong"], r["ts"])
                    self.db.execute(
                        """UPDATE sessions SET first_seen = MIN(first_seen, ?),
                                               last_seen  = MAX(last_seen, ?),
                                               model      = COALESCE(model, ?)
                           WHERE session_id = ?""", (r["ts"], r["ts"], r["model"], sid))
                cur = self.db.execute(sql, tuple(r[c] for c in cols))
                added += cur.rowcount
            self.db.commit()
        return added

    def add_statusline(self, p: dict, acct, strong: bool) -> None:
        now = _float(p.get("ts")) or time.time()
        sid = _clean(p.get("session_id"))
        project = p.get("project")
        if not project:
            d = _get(p, "workspace", "project_dir") or p.get("cwd") or ""
            project = os.path.basename(str(d).rstrip("/\\")) or None
        model = _get(p, "model", "display_name") or _get(p, "model", "id")
        cw = p.get("context_window") or {}
        rl = p.get("rate_limits") or {}
        with self.lock:
            if sid:
                acct = self._session_account(sid, acct, strong, now)
                self.db.execute(
                    """UPDATE sessions SET
                         last_seen        = MAX(last_seen, ?),
                         name             = COALESCE(?, name),
                         project          = COALESCE(?, project),
                         model            = COALESCE(?, model),
                         version          = COALESCE(?, version),
                         ctx_used_pct     = COALESCE(?, ctx_used_pct),
                         ctx_window       = COALESCE(?, ctx_window),
                         ctx_input_tokens = COALESCE(?, ctx_input_tokens),
                         cost_total_usd   = COALESCE(?, cost_total_usd)
                       WHERE session_id = ?""",
                    (now, _clean(p.get("session_name"), 200), _clean(project), _clean(model),
                     _clean(p.get("version")), _float(cw.get("used_percentage")),
                     _int(cw.get("context_window_size")) or None,
                     _int(cw.get("total_input_tokens")) or None,
                     _float(_get(p, "cost", "total_cost_usd")), sid))
            five, week = rl.get("five_hour") or {}, rl.get("seven_day") or {}
            vals = (_float(five.get("used_percentage")), _float(five.get("resets_at")),
                    _float(week.get("used_percentage")), _float(week.get("resets_at")))
            if any(v is not None for v in vals):
                key = acct or sid or DEFAULT_ACCOUNT
                last = self._last_limit.get(key)
                if last is None or last[0] != vals or now - last[1] >= LIMIT_SAMPLE_EVERY:
                    self.db.execute(
                        """INSERT INTO limits (ts, five_hour_pct, five_hour_resets,
                                               seven_day_pct, seven_day_resets, account, session_id)
                           VALUES (?,?,?,?,?,?,?)""", (now, *vals, acct, sid))
                    self._last_limit[key] = (vals, now)
            self.db.commit()

    def prune(self, days: int) -> None:
        cutoff = time.time() - days * 86400
        with self.lock:
            self.db.execute("DELETE FROM requests WHERE ts < ?", (cutoff,))
            self.db.execute("DELETE FROM limits WHERE ts < ?", (cutoff,))
            self.db.execute("DELETE FROM sessions WHERE last_seen < ?", (cutoff,))
            self.db.commit()

    # ---- reads ----------------------------------------------------------
    def _q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    SUMS = """COUNT(*) AS requests,
              COALESCE(SUM(input_tokens),0)          AS input_tokens,
              COALESCE(SUM(output_tokens),0)         AS output_tokens,
              COALESCE(SUM(cache_read_tokens),0)     AS cache_read_tokens,
              COALESCE(SUM(cache_creation_tokens),0) AS cache_creation_tokens,
              COALESCE(SUM(cost_usd),0)              AS cost_usd"""

    def latest_limits(self, account=None) -> dict:
        """Newest rate-limit sample per account, with expired windows blanked."""
        now = time.time()
        rows = self._q(
            f"""SELECT {ACCT} AS account, ts, five_hour_pct, five_hour_resets,
                       seven_day_pct, seven_day_resets
                FROM limits l
                WHERE ts = (SELECT MAX(ts) FROM limits l2
                            WHERE COALESCE(l2.account,'{DEFAULT_ACCOUNT}') = {ACCT})
                  AND (? IS NULL OR {ACCT} = ?)""", (account, account))
        out = {}
        for r in rows:
            for w in ("five_hour", "seven_day"):
                if r.get(f"{w}_resets") and r[f"{w}_resets"] < now:
                    r[f"{w}_pct"] = None  # Claude Code drops a window once it resets
            out[r["account"]] = r
        return out

    def summary(self, hours: float, tz_offset_s: int, account=None, visible=None) -> dict:
        """
        account: filter to one account (None = all visible).
        visible: restrict the account list to this one account (scoped tokens).
        """
        now = time.time()
        since = now - hours * 3600
        step = 3600 if hours <= 48 else 86400
        flt = f"(? IS NULL OR {ACCT} = ?)"
        S = self.SUMS
        totals = self._q(f"SELECT {S} FROM requests WHERE ts >= ? AND {flt}",
                         (since, account, account))[0]

        # buckets aligned to the viewer's local hour / midnight
        rows = self._q(
            f"""SELECT CAST((ts + ?) / ? AS INTEGER) * ? - ? AS bucket, {S}
                FROM requests WHERE ts >= ? AND {flt} GROUP BY bucket ORDER BY bucket""",
            (tz_offset_s, step, step, tz_offset_s, since, account, account))
        by_bucket = {int(r["bucket"]): r for r in rows}
        first = int((since + tz_offset_s) // step) * step - tz_offset_s
        empty = {k: 0 for k in totals}
        series, b = [], first
        while b <= now:
            r = by_bucket.get(b, empty)
            series.append({**{k: r[k] for k in totals}, "bucket": b})
            b += step

        by_model = self._q(
            f"""SELECT COALESCE(model,'unknown') AS model, {S}
                FROM requests WHERE ts >= ? AND {flt} GROUP BY model
                ORDER BY SUM(output_tokens) DESC""", (since, account, account))

        sessions = self._q(
            f"""SELECT s.session_id, s.name, s.project, s.model, s.version,
                      COALESCE(s.account,'{DEFAULT_ACCOUNT}') AS account,
                      s.ctx_used_pct, s.ctx_window, s.ctx_input_tokens, s.cost_total_usd,
                      s.first_seen, s.last_seen,
                      COALESCE(r.requests,0) AS requests,
                      COALESCE(r.input_tokens,0) AS input_tokens,
                      COALESCE(r.output_tokens,0) AS output_tokens,
                      COALESCE(r.cache_read_tokens,0) AS cache_read_tokens,
                      COALESCE(r.cache_creation_tokens,0) AS cache_creation_tokens,
                      COALESCE(r.cost_usd,0) AS cost_usd
               FROM sessions s
               LEFT JOIN (SELECT session_id, {S} FROM requests
                          WHERE ts >= ? GROUP BY session_id) r
                 ON r.session_id = s.session_id
               WHERE s.last_seen >= ?
                 AND (? IS NULL OR COALESCE(s.account,'{DEFAULT_ACCOUNT}') = ?)
               ORDER BY s.last_seen DESC LIMIT 50""", (since, since, account, account))

        # every account the caller may see, with its own totals and limits
        acct_rows = self._q(
            f"""SELECT account, MAX(last_seen) AS last_seen FROM (
                    SELECT {ACCT} AS account, MAX(ts) AS last_seen FROM requests GROUP BY 1
                    UNION ALL
                    SELECT COALESCE(account,'{DEFAULT_ACCOUNT}'), MAX(last_seen) FROM sessions GROUP BY 1
                    UNION ALL
                    SELECT {ACCT}, MAX(ts) FROM limits GROUP BY 1)
                WHERE (? IS NULL OR account = ?)
                GROUP BY account ORDER BY last_seen DESC""", (visible, visible))
        acct_totals = {r["account"]: r for r in self._q(
            f"SELECT {ACCT} AS account, {S} FROM requests WHERE ts >= ? GROUP BY 1", (since,))}
        lim = self.latest_limits(visible)
        accounts = []
        for r in acct_rows:
            a = r["account"]
            t = acct_totals.get(a) or {**empty}
            t.pop("account", None)
            accounts.append({"account": a, "last_seen": r["last_seen"], **t,
                             "limits": lim.get(a)})

        if account:
            limits = lim.get(account) or self.latest_limits(account).get(account)
        elif len(accounts) == 1:
            limits = accounts[0]["limits"]
        else:
            limits = None  # several accounts: the dashboard shows one meter pair each

        return {"now": now, "since": since, "hours": hours, "step": step,
                "account": account, "totals": totals, "series": series,
                "by_model": by_model, "sessions": sessions, "accounts": accounts,
                "limits": limits}

    def session_detail(self, sid: str, visible=None, limit: int = 500):
        s = self._q(f"SELECT *, COALESCE(account,'{DEFAULT_ACCOUNT}') AS account "
                    "FROM sessions WHERE session_id = ?", (sid,))
        if visible and (not s or s[0]["account"] != visible):
            return None
        reqs = self._q("SELECT * FROM requests WHERE session_id = ? ORDER BY ts DESC LIMIT ?",
                       (sid, limit))
        return {"session": s[0] if s else None, "requests": reqs}


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
class HTTPError(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code, self.msg = code, msg


class Handler(BaseHTTPRequestHandler):
    server_version = "claude-io-meter/" + VERSION
    protocol_version = "HTTP/1.1"

    # -- plumbing ---------------------------------------------------------
    def log_message(self, fmt, *args):
        if self.server.verbose:
            sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _send(self, code: int, body: bytes, ctype: str = "application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code: int, obj):
        self._send(code, json.dumps(obj, separators=(",", ":")).encode())

    def _principal(self):
        p = self.server.auth.principal(self.headers.get("Authorization", ""))
        if p is None:
            raise HTTPError(401, "missing or wrong bearer token")
        return p

    def _read_body(self) -> bytes:
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            chunks, total = [], 0
            while True:
                size = int(self.rfile.readline(65537).split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline(65537) not in (b"\r\n", b"\n", b""):
                        pass
                    break
                total += size
                if total > MAX_BODY:
                    raise HTTPError(413, "body too large")
                chunks.append(self.rfile.read(size))
                self.rfile.readline()
            body = b"".join(chunks)
        else:
            n = _int(self.headers.get("Content-Length"))
            if n > MAX_BODY:
                raise HTTPError(413, "body too large")
            body = self.rfile.read(n) if n else b""
        if self.headers.get("Content-Encoding", "").lower() == "gzip":
            body = gzip.decompress(body)
            if len(body) > MAX_BODY:
                raise HTTPError(413, "body too large")
        return body

    def _read_json(self) -> dict:
        ctype = self.headers.get("Content-Type", "")
        body = self._read_body()
        if "protobuf" in ctype:
            raise HTTPError(415, "send OTLP as http/json "
                                 "(OTEL_EXPORTER_OTLP_LOGS_PROTOCOL=http/json)")
        try:
            data = json.loads(body or b"{}")
        except json.JSONDecodeError:
            raise HTTPError(400, "invalid JSON")
        if not isinstance(data, dict):
            raise HTTPError(400, "expected a JSON object")
        return data

    def _dispatch(self, fn):
        try:
            fn()
        except HTTPError as e:
            self.close_connection = True  # an unread request body must not leak into the next request
            self._json(e.code, {"error": e.msg})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # keep the server up whatever arrives
            sys.stderr.write(f"error handling {self.command} {self.path}: {e!r}\n")
            self.close_connection = True
            try:
                self._json(500, {"error": "internal error"})
            except Exception:
                pass

    # -- routes -----------------------------------------------------------
    def do_GET(self):
        self._dispatch(self._get)

    def do_HEAD(self):
        self._dispatch(self._get)

    def do_POST(self):
        self._dispatch(self._post)

    def _get(self):
        url = urlparse(self.path)
        path, qs = url.path.rstrip("/") or "/", parse_qs(url.query)
        if path in ("/", "/index.html"):
            self._send(200, (HERE / "dashboard.html").read_bytes(), "text/html; charset=utf-8")
            return
        if path == "/healthz":
            self._json(200, {"ok": True})
            return
        if not path.startswith("/api/"):
            raise HTTPError(404, "not found")
        p = self._principal()
        visible = None if p["admin"] else p["account"]
        store = self.server.store
        if path == "/api/summary":
            hours = min(max(_float(qs.get("hours", ["24"])[0]) or 24, 1), 24 * 90)
            tz = max(min(_int(qs.get("tz", ["0"])[0]), 14 * 60), -14 * 60) * 60
            account = visible or _clean(qs.get("account", [""])[0])
            body = store.summary(hours, tz, account=account, visible=visible)
            body["scoped"] = bool(visible)
            self._json(200, body)
        elif path.startswith("/api/sessions/"):
            sid = unquote(path[len("/api/sessions/"):])
            d = store.session_detail(sid, visible=visible)
            if d is None:
                raise HTTPError(404, "not found")
            self._json(200, d)
        else:
            raise HTTPError(404, "not found")

    def _post(self):
        path = urlparse(self.path).path.rstrip("/")
        if path not in ("/v1/logs", "/v1/metrics", "/ingest/statusline"):
            raise HTTPError(404, "not found")
        p = self._principal()
        data = self._read_json()
        auth, store = self.server.auth, self.server.store
        if path == "/v1/logs":
            rows = parse_api_requests(data)
            for r in rows:
                r["account"], r["strong"] = auth.resolve(r.pop("_ident"), p)
            added = store.add_requests(rows)
            if added and self.server.verbose:
                accts = sorted({r["account"] or DEFAULT_ACCOUNT for r in rows})
                sys.stderr.write(f"otlp: +{added} api_request ({', '.join(accts)})\n")
            self._json(200, {})  # ExportLogsServiceResponse (full success)
        elif path == "/v1/metrics":
            self._json(200, {})  # accepted and ignored; events are the source of truth
        else:
            acct, strong = auth.resolve({"account": data.get("account")}, p)
            store.add_statusline(data, acct, strong)
            self._json(200, {"ok": True})


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError, TimeoutError)):
            return  # clients closing keep-alive connections is normal
        super().handle_error(request, client_address)

    def __init__(self, addr, store: Store, auth: Auth, verbose: bool):
        super().__init__(addr, Handler)
        self.store, self.auth, self.verbose = store, auth, verbose


def main():
    ap = argparse.ArgumentParser(description="Self-hosted token I/O meter for Claude Code")
    ap.add_argument("--host", default=os.environ.get("IOMETER_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("IOMETER_PORT", "8787")))
    ap.add_argument("--db", default=os.environ.get("IOMETER_DB", str(HERE / "iometer.db")))
    ap.add_argument("--accounts", default=os.environ.get("IOMETER_ACCOUNTS",
                                                         str(HERE / "accounts.json")),
                    help="optional JSON file with per-account tokens and aliases")
    ap.add_argument("--retention-days", type=int,
                    default=int(os.environ.get("IOMETER_RETENTION_DAYS", "90")))
    ap.add_argument("--log", default=os.environ.get("IOMETER_LOG"),
                    help="append output to this file (rotated at 5 MB)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    # pythonw.exe (used by the Windows autostart) has no console: stdout/stderr are None
    if args.log:
        log = Path(args.log)
        log.parent.mkdir(parents=True, exist_ok=True)
        if log.exists() and log.stat().st_size > 5 * 1024 * 1024:
            log.replace(log.with_suffix(log.suffix + ".1"))
        sys.stdout = sys.stderr = open(log, "a", buffering=1, encoding="utf-8")
    elif sys.stderr is None or sys.stdout is None:
        sys.stdout = sys.stderr = open(os.devnull, "w")

    auth = Auth(os.environ.get("IOMETER_TOKEN", ""), Path(args.accounts))
    loopback = args.host in ("127.0.0.1", "localhost", "::1")
    if not loopback and auth.open:
        sys.stderr.write("warning: listening beyond localhost with no tokens configured; "
                         "anyone who can reach this port can read and write your data\n")

    store = Store(args.db)
    store.prune(args.retention_days)

    def pruner():
        while True:
            time.sleep(3600)
            store.prune(args.retention_days)

    threading.Thread(target=pruner, daemon=True).start()

    srv = Server((args.host, args.port), store, auth, args.verbose)
    print(time.strftime("%Y-%m-%d %H:%M:%S"), end="  ")
    n_scoped = sum(1 for t in auth.tokens.values() if not t["admin"])
    print(f"claude-io-meter on http://{args.host}:{args.port}  db={args.db}  "
          f"auth={'off' if auth.open else f'on ({n_scoped} account token(s))'}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
