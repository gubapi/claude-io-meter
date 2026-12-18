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
import base64
import csv
import gzip
import io
import socket
import tempfile
import subprocess
import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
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
sys.path.insert(0, str(HERE))
try:
    import connect  # profile wiring, shared with the installers
except Exception:  # pragma: no cover - server still runs without it
    connect = None
try:
    import updater
except Exception:  # pragma: no cover
    updater = None
import alerts as alerts_mod  # noqa: E402
import backup as backup_mod  # noqa: E402
import config as config_mod  # noqa: E402
import insights  # noqa: E402

STARTED = time.time()
MAX_BODY = 5 * 1024 * 1024
STATIC = {  # path -> (file, content type)
    "/manifest.webmanifest": ("static/manifest.webmanifest", "application/manifest+json"),
    "/sw.js": ("static/sw.js", "text/javascript; charset=utf-8"),
    "/static/icon-192.png": ("static/icon-192.png", "image/png"),
    "/static/icon-512.png": ("static/icon-512.png", "image/png"),
    "/static/icon-maskable.png": ("static/icon-maskable.png", "image/png"),
    "/static/apple-touch-icon.png": ("static/apple-touch-icon.png", "image/png"),
    "/favicon.ico": ("static/icon-192.png", "image/png"),
}
MAX_RESTORE = 1024 * 1024 * 1024
# Only for computers connected by v0.6.1 and earlier: their status line still copies
# these to follow the server's version. Copying them once brings verify.py and the new
# client, which from then on gets its updates from GitHub, verified, and never from
# here. New connect commands don't use /dist. To be removed in a later release.
DIST_FILES = {
    "statusline.py": [HERE / "statusline.py"],
    "connect.py": [HERE / "connect.py"],
    "verify.py": [HERE / "verify.py"],
    "VERSION": [HERE / "VERSION"],
    "install.ps1": [HERE.parent / "install" / "install.ps1", HERE.parent / "install.ps1"],
    "uninstall.ps1": [HERE.parent / "install" / "uninstall.ps1", HERE.parent / "uninstall.ps1"],
    **{f: [HERE / f] for f in ("mod/.claude-plugin/marketplace.json", "mod/io-meter/.claude-plugin/plugin.json",
                               "mod/io-meter/hooks/hooks.json", "mod/io-meter/hooks/register.js")},
}
INSTALLER_URL = "https://github.com/gubapi/claude-io-meter/releases/latest/download/install.ps1"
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
CREATE TABLE IF NOT EXISTS prompts (
    prompt_id   TEXT PRIMARY KEY,
    ts          REAL,
    session_id  TEXT,
    account     TEXT,
    length      INTEGER
);
CREATE TABLE IF NOT EXISTS alerts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    account     TEXT,
    window      TEXT,
    kind        TEXT,
    threshold   REAL,
    resets_at   REAL,
    title       TEXT,
    message     TEXT,
    delivered   TEXT
);
"""

# columns added after v0.1; applied to older databases on startup
MIGRATIONS = {
    "requests": [("account", "TEXT")],
    "sessions": [("account", "TEXT"), ("account_strong", "INTEGER NOT NULL DEFAULT 0"),
                 ("statusline_seen", "INTEGER NOT NULL DEFAULT 0"), ("last_statusline", "REAL")],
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
CREATE INDEX IF NOT EXISTS ix_prompts_session  ON prompts(session_id);
CREATE INDEX IF NOT EXISTS ix_alerts_ts        ON alerts(ts);
CREATE INDEX IF NOT EXISTS ix_alerts_key       ON alerts(account, window, kind);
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


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _clean(s, n=120):
    s = str(s).strip() if s is not None else ""
    return s[:n] or None


# --------------------------------------------------------------------------
# auth and account mapping
# --------------------------------------------------------------------------
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
RESERVED = {DEFAULT_ACCOUNT, "all", "admin"}


UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def looks_like_identity(name: str) -> bool:
    """Emails and account UUIDs come from telemetry; people pick plain names."""
    return "@" in name or bool(UUID_RE.match(name)) or not NAME_RE.match(name)


def new_token() -> str:
    return secrets.token_urlsafe(24)


class Auth:
    """
    Keys and what each may do:

      role        send data          read the dashboard / CSV      manage (accounts, settings, …)
      collector   yes, for its       no                            no
                  account if bound
      reader      no                 its own account only          no
      admin       no                 every account                 yes

    Keys from before roles existed keep working during a transition:
      {"admin": true} without a role   admin that may still send (the dashboard warns)
      {"account": "x"} without a role  sends and reads account x
      IOMETER_TOKEN (env)              admin that may still send (Docker setups use it)

    With no keys at all the server is open (fine on 127.0.0.1).
    accounts.json is re-read whenever it changes on disk, and the dashboard's
    account manager writes it through this class, so changes apply at once.
    """

    def __init__(self, admin_token: str, path: Path):
        self.admin_token = admin_token
        self.path = path
        self.mtime = None
        self.raw: dict = {"tokens": {}, "aliases": {}}
        self.tokens: dict[str, dict] = {}
        self.aliases: dict[str, str] = {}
        self._lock = threading.RLock()
        self._reload()

    # ---- file <-> memory ------------------------------------------------
    @staticmethod
    def _principal_of(spec: dict) -> dict:
        role = spec.get("role")
        account = _clean(spec.get("account"))
        if role == "admin" or (role is None and spec.get("admin")):
            legacy = role is None
            return {"role": "admin", "admin": True, "account": None, "can_read": True,
                    "can_send": legacy, "legacy": legacy}
        if role == "collector":
            return {"role": "collector", "admin": False, "account": account, "can_read": False,
                    "can_send": True, "legacy": False}
        if role == "reader" and account:
            return {"role": "reader", "admin": False, "account": account, "can_read": True,
                    "can_send": False, "legacy": False}
        if role is None and account:
            return {"role": "account", "admin": False, "account": account, "can_read": True,
                    "can_send": True, "legacy": True}
        return {"role": "none", "admin": False, "account": None, "can_read": False,
                "can_send": False, "legacy": False}

    def _derive(self):
        tokens = {}
        if self.admin_token:
            tokens[self.admin_token] = {**self._principal_of({"admin": True}), "env": True}
        for tok, spec in (self.raw.get("tokens") or {}).items():
            spec = spec if isinstance(spec, dict) else {}
            tokens[str(tok)] = self._principal_of(spec)
        self.tokens = tokens
        self.aliases = {str(k).lower(): str(v) for k, v in (self.raw.get("aliases") or {}).items()}

    def _reload(self):
        with self._lock:
            try:
                mtime = self.path.stat().st_mtime
            except OSError:
                mtime = None
            if mtime == self.mtime and (self.mtime is not None or self.tokens or not self.admin_token):
                return
            raw = {"tokens": {}, "aliases": {}}
            if mtime is not None:
                try:
                    data = json.loads(self.path.read_text(encoding="utf-8-sig") or "{}")
                    if isinstance(data, dict):
                        raw["tokens"] = dict(data.get("tokens") or {})
                        raw["aliases"] = dict(data.get("aliases") or {})
                except (OSError, ValueError) as e:
                    sys.stderr.write(f"warning: could not read {self.path}: {e}\n")
                    return  # keep the last good copy rather than locking everyone out
            self.raw, self.mtime = raw, mtime
            self._derive()

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.raw, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)
        self.mtime = self.path.stat().st_mtime
        self._derive()

    # ---- checks ---------------------------------------------------------
    @property
    def open(self) -> bool:
        return not self.tokens

    OPEN = {"role": "open", "admin": True, "account": None, "can_read": True, "can_send": True,
            "legacy": False}

    def principal(self, header: str):
        """What the bearer key may do (see the class notes), or None when refused."""
        self._reload()
        if self.open:
            return dict(self.OPEN)
        if not header.startswith("Bearer "):
            return None
        got = header[7:].strip().encode()
        match = None
        for tok, p in self.tokens.items():
            if hmac.compare_digest(got, tok.encode()):
                match = p
        if match and match["role"] != "none":
            return dict(match)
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
            if principal and principal.get("role") == "collector" and self.token_for(label):
                # a shared sending key can't write into (or read the forecast of) an
                # account that has a key of its own
                raise HTTPError(403, "this key can't send data for that account")
            return label, True
        for key in ("user.email", "user.account_uuid", "user.account_id"):
            v = self.alias(ident.get(key))
            if v:
                return v, False
        return None, False

    # ---- account management (dashboard) ---------------------------------
    def account_tokens(self) -> list[dict]:
        """One row per account that has a sending key, with whether a view link exists."""
        self._reload()
        rows, readers = {}, set()
        for tok, spec in (self.raw.get("tokens") or {}).items():
            if not isinstance(spec, dict) or not spec.get("account"):
                continue
            if spec.get("role") == "reader":
                readers.add(spec["account"])
                continue
            rows.setdefault(spec["account"], {"account": spec["account"], "hint": "…" + tok[-4:],
                                              "created": spec.get("created"),
                                              "legacy": spec.get("role") is None})
        for r in rows.values():
            r["view_link"] = r["account"] in readers
        return sorted(rows.values(), key=lambda a: a["account"].lower())

    def admin_count(self) -> int:
        return sum(1 for t in self.tokens.values() if t["admin"])

    def token_for(self, account: str):
        """The key a profile of this account sends with (never a view-only key)."""
        self._reload()
        for tok, spec in (self.raw.get("tokens") or {}).items():
            if isinstance(spec, dict) and spec.get("account") == account \
                    and spec.get("role") in (None, "collector"):
                return tok
        return None

    def admin_tokens(self, legacy_only=False) -> list:
        self._reload()
        return [t for t, s in (self.raw.get("tokens") or {}).items() if isinstance(s, dict)
                and (s.get("role") == "admin" or (s.get("role") is None and s.get("admin")))
                and not (legacy_only and s.get("role") == "admin")]

    def create_collector(self, account=None, note=None) -> str:
        """A key that can only send data (bound to `account` when given)."""
        with self._lock:
            self._reload()
            tok = new_token()
            spec = {"role": "collector", "created": _now_iso()}
            if account:
                spec["account"] = account
            if note:
                spec["note"] = note
            self.raw["tokens"][tok] = spec
            self._save()
            return tok

    def reader_for(self, account: str) -> str:
        """The view-only key for one account's dashboard, made on first use."""
        with self._lock:
            self._reload()
            for tok, spec in (self.raw.get("tokens") or {}).items():
                if isinstance(spec, dict) and spec.get("role") == "reader" \
                        and spec.get("account") == account:
                    return tok
            tok = new_token()
            self.raw["tokens"][tok] = {"role": "reader", "account": account, "created": _now_iso()}
            self._save()
            return tok

    def drop_reader(self, account: str) -> bool:
        """Turn off an account's view link (a new one can be made later)."""
        with self._lock:
            self._reload()
            doomed = [t for t, s in (self.raw.get("tokens") or {}).items()
                      if isinstance(s, dict) and s.get("role") == "reader"
                      and s.get("account") == account]
            for t in doomed:
                del self.raw["tokens"][t]
            if doomed:
                self._save()
            return bool(doomed)

    def is_legacy_admin(self, token: str) -> bool:
        self._reload()
        spec = (self.raw.get("tokens") or {}).get(token)
        return (isinstance(spec, dict) and spec.get("role") is None and bool(spec.get("admin"))) \
            or bool(token and token == self.admin_token)

    def collector_for_profile(self, account=None) -> str:
        """
        The send-only key for a profile that used to send with the dashboard key:
        the account's own key when it has one, else a shared 'default profile' key.
        """
        with self._lock:
            self._reload()
            if account:
                tok = self.token_for(account)
                if tok:
                    return tok
                return self.create_collector(account, note="profile")
            for tok, spec in (self.raw.get("tokens") or {}).items():
                if isinstance(spec, dict) and spec.get("role") == "collector" \
                        and not spec.get("account") and spec.get("note") == "default profile":
                    return tok
            return self.create_collector(None, note="default profile")

    def create_account(self, account: str) -> tuple:
        """New token bound to account. Returns (token, admin_token_if_created)."""
        with self._lock:
            self._reload()
            if self.token_for(account):
                raise HTTPError(409, f"'{account}' already exists")
            admin = None
            if self.open:  # first token would lock the dashboard out: give it one too
                admin = new_token()
                self.raw["tokens"][admin] = {"admin": True, "role": "admin", "note": "dashboard",
                                             "created": _now_iso()}
            tok = new_token()
            self.raw["tokens"][tok] = {"account": account, "role": "collector",
                                       "created": _now_iso()}
            self._save()
            return tok, admin

    def revoke(self, account: str) -> int:
        with self._lock:
            self._reload()
            doomed = [t for t, s in (self.raw.get("tokens") or {}).items()
                      if isinstance(s, dict) and s.get("account") == account]
            for t in doomed:
                del self.raw["tokens"][t]
            if doomed:
                self._save()
            return len(doomed)

    def set_alias(self, identity: str, account: str) -> None:
        with self._lock:
            self._reload()
            aliases = self.raw.setdefault("aliases", {})
            for k in [k for k in aliases if k.lower() == identity.lower()]:
                del aliases[k]
            aliases[identity] = account
            self._save()


class Links:
    """Short-lived connect links: /connect/<code>.ps1 and .sh carry an account token."""

    TTL = 15 * 60

    def __init__(self):
        self._lock = threading.Lock()
        self._links: dict[str, dict] = {}

    def create(self, **info) -> dict:
        code = secrets.token_urlsafe(18)
        with self._lock:
            now = time.time()
            self._links = {k: v for k, v in self._links.items() if v["expires"] > now}
            self._links[code] = {**info, "expires": now + self.TTL}
        return {"code": code, "expires": now + self.TTL}

    def get(self, code: str):
        with self._lock:
            v = self._links.get(code)
            if v and v["expires"] > time.time():
                return v
            return None

    def drop_account(self, account: str) -> None:
        with self._lock:
            self._links = {k: v for k, v in self._links.items() if v.get("account") != account}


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
    return parse_events(payload)[0]


def parse_events(payload: dict) -> tuple:
    """(api_request rows, user_prompt rows) from an ExportLogsServiceRequest."""
    rows, prompts = [], []
    for rl in payload.get("resourceLogs") or []:
        resource = _attrs(_get(rl, "resource", "attributes"))
        for sl in rl.get("scopeLogs") or []:
            for rec in sl.get("logRecords") or []:
                a = dict(resource)
                a.update(_attrs(rec.get("attributes")))
                name = str(a.get("event.name") or _any_value(rec.get("body") or {}) or "").split(".")[-1]
                if name == "user_prompt" and a.get("prompt.id"):
                    # only the length: prompt text is redacted by Claude Code and never stored
                    prompts.append({"prompt_id": str(a["prompt.id"]), "ts": _record_ts(rec, a),
                                    "session_id": a.get("session.id"),
                                    "length": _int(a.get("prompt_length")) or None,
                                    "_ident": {k: a.get(k) for k in IDENTITY_KEYS}})
                    continue
                if name != "api_request":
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
    return rows, prompts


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
        self.path = path
        self._last_limit: dict[str, tuple] = {}
        self.migrate()

    def migrate(self):
        """Create missing tables, columns and indexes (also after a restore)."""
        self.db.executescript(SCHEMA)
        for table, cols in MIGRATIONS.items():
            have = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
            for col, typ in cols:
                if col not in have:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        self.db.executescript(INDEXES)
        self.db.commit()
        self._last_limit.clear()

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
                self.db.execute("UPDATE prompts SET account=? WHERE session_id=?", (acct, sid))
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

    def add_prompts(self, rows: list[dict]) -> None:
        if not rows:
            return
        with self.lock:
            for r in rows:
                acct = r.get("account")
                if r.get("session_id"):
                    acct = self._session_account(r["session_id"], acct, r.get("strong"), r["ts"])
                self.db.execute(
                    """INSERT INTO prompts (prompt_id, ts, session_id, account, length) VALUES (?,?,?,?,?)
                       ON CONFLICT(prompt_id) DO UPDATE SET length = COALESCE(excluded.length, length)""",
                    (r["prompt_id"], r["ts"], r.get("session_id"), acct, r.get("length")))
            self.db.commit()

    def add_statusline(self, p: dict, acct, strong: bool):
        """Store a snapshot. Returns (account, limits sample or None)."""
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
                         cost_total_usd   = COALESCE(?, cost_total_usd),
                         statusline_seen  = statusline_seen + 1,
                         last_statusline  = ?
                       WHERE session_id = ?""",
                    (now, _clean(p.get("session_name"), 200), _clean(project), _clean(model),
                     _clean(p.get("version")), _float(cw.get("used_percentage")),
                     _int(cw.get("context_window_size")) or None,
                     _int(cw.get("total_input_tokens")) or None,
                     _float(_get(p, "cost", "total_cost_usd")), now, sid))
            five, week = rl.get("five_hour") or {}, rl.get("seven_day") or {}
            vals = (_float(five.get("used_percentage")), _float(five.get("resets_at")),
                    _float(week.get("used_percentage")), _float(week.get("resets_at")))
            sample = None
            if any(v is not None for v in vals):
                sample = dict(zip(("five_hour_pct", "five_hour_resets", "seven_day_pct",
                                   "seven_day_resets"), vals))
                key = acct or sid or DEFAULT_ACCOUNT
                last = self._last_limit.get(key)
                if last is None or last[0] != vals or now - last[1] >= LIMIT_SAMPLE_EVERY:
                    self.db.execute(
                        """INSERT INTO limits (ts, five_hour_pct, five_hour_resets,
                                               seven_day_pct, seven_day_resets, account, session_id)
                           VALUES (?,?,?,?,?,?,?)""", (now, *vals, acct, sid))
                    self._last_limit[key] = (vals, now)
            self.db.commit()
        return acct or DEFAULT_ACCOUNT, sample

    def retag(self, old: str, new: str) -> None:
        """Move everything filed under `old` (an identity) to account `new`."""
        with self.lock:
            for table in ("requests", "sessions", "limits", "prompts", "alerts"):
                self.db.execute(f"UPDATE {table} SET account = ? WHERE LOWER(account) = LOWER(?)",
                                (new, old))
            self.db.commit()
        self._last_limit.clear()

    def last_seen(self) -> dict:
        rows = self._q(
            f"""SELECT account, MAX(t) AS t FROM (
                    SELECT {ACCT} AS account, MAX(ts) AS t FROM requests GROUP BY 1
                    UNION ALL SELECT COALESCE(account,'{DEFAULT_ACCOUNT}'), MAX(last_seen) FROM sessions GROUP BY 1
                    UNION ALL SELECT {ACCT}, MAX(ts) FROM limits GROUP BY 1)
                GROUP BY account""")
        return {r["account"]: r["t"] for r in rows}

    def prune(self, days: int) -> None:
        cutoff = time.time() - days * 86400
        with self.lock:
            self.db.execute("DELETE FROM requests WHERE ts < ?", (cutoff,))
            self.db.execute("DELETE FROM limits WHERE ts < ?", (cutoff,))
            self.db.execute("DELETE FROM sessions WHERE last_seen < ?", (cutoff,))
            self.db.execute("DELETE FROM prompts WHERE ts < ?", (cutoff,))
            self.db.execute("DELETE FROM alerts WHERE ts < ?", (cutoff,))
            self.db.commit()

    def stats(self) -> dict:
        size = 0
        for suffix in ("", "-wal", "-shm"):
            try:
                size += os.path.getsize(f"{self.path}{suffix}")
            except OSError:
                pass
        r = self._q("SELECT COUNT(*) AS n, MIN(ts) AS oldest FROM requests")[0]
        return {"path": str(self.path), "size": size, "requests": r["n"], "oldest": r["oldest"]}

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
        """Newest value of each limit window per account, with expired windows blanked."""
        now = time.time()
        out = {}
        for w in ("five_hour", "seven_day"):
            rows = self._q(
                f"""SELECT {ACCT} AS account, ts, {w}_pct AS pct, {w}_resets AS resets
                    FROM limits l
                    WHERE {w}_pct IS NOT NULL AND (? IS NULL OR {ACCT} = ?)
                      AND ts = (SELECT MAX(l2.ts) FROM limits l2
                                WHERE COALESCE(l2.account,'{DEFAULT_ACCOUNT}')
                                      = COALESCE(l.account,'{DEFAULT_ACCOUNT}')
                                  AND l2.{w}_pct IS NOT NULL)""", (account, account))
            for r in rows:
                d = out.setdefault(r["account"], {"account": r["account"], "ts": r["ts"],
                                                  "five_hour_pct": None, "five_hour_resets": None,
                                                  "five_hour_ts": None, "seven_day_pct": None,
                                                  "seven_day_resets": None, "seven_day_ts": None})
                d["ts"] = max(d["ts"], r["ts"])
                expired = r["resets"] and r["resets"] < now  # Claude Code drops a window once it resets
                d[f"{w}_pct"] = None if expired else r["pct"]
                d[f"{w}_resets"] = r["resets"]
                d[f"{w}_ts"] = r["ts"]  # when Claude Code last reported it
        return out

    def summary(self, hours: float, tz_offset_s: int, account=None, visible=None,
                since=None, until=None) -> dict:
        """
        account: filter to one account (None = all visible).
        visible: restrict the account list to this one account (scoped tokens).
        since/until: an explicit range (epoch seconds) instead of the last `hours`.
        """
        now = time.time()
        until = min(until or now, now)
        since = since if since is not None else until - hours * 3600
        hours = (until - since) / 3600
        step = 3600 if hours <= 48 else 86400
        flt = f"(? IS NULL OR {ACCT} = ?)"
        rng = "ts >= ? AND ts <= ?"
        S = self.SUMS
        totals = self._q(f"SELECT {S} FROM requests WHERE {rng} AND {flt}",
                         (since, until, account, account))[0]

        # buckets aligned to the viewer's local hour / midnight
        rows = self._q(
            f"""SELECT CAST((ts + ?) / ? AS INTEGER) * ? - ? AS bucket, {S}
                FROM requests WHERE {rng} AND {flt} GROUP BY bucket ORDER BY bucket""",
            (tz_offset_s, step, step, tz_offset_s, since, until, account, account))
        by_bucket = {int(r["bucket"]): r for r in rows}
        first = int((since + tz_offset_s) // step) * step - tz_offset_s
        empty = {k: 0 for k in totals}
        series, b = [], first
        while b <= until:
            r = by_bucket.get(b, empty)
            series.append({**{k: r[k] for k in totals}, "bucket": b})
            b += step

        by_model = self._q(
            f"""SELECT COALESCE(model,'unknown') AS model, {S}
                FROM requests WHERE {rng} AND {flt} GROUP BY model
                ORDER BY SUM(output_tokens) DESC""", (since, until, account, account))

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
                          WHERE {rng} GROUP BY session_id) r
                 ON r.session_id = s.session_id
               WHERE s.last_seen >= ? AND s.first_seen <= ?
                 AND (? IS NULL OR COALESCE(s.account,'{DEFAULT_ACCOUNT}') = ?)
               ORDER BY s.last_seen DESC LIMIT 50""", (since, until, since, until, account, account))
        for s in sessions:
            s["cache_ratio"] = insights.cache_ratio(s)
            s["hints"] = insights.session_hints(s)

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
            f"SELECT {ACCT} AS account, {S} FROM requests WHERE {rng} GROUP BY 1", (since, until))}
        lim = self.latest_limits(visible)
        fcs = insights.forecasts(self, [r["account"] for r in acct_rows if lim.get(r["account"])])
        accounts = []
        for r in acct_rows:
            a = r["account"]
            t = acct_totals.get(a) or {**empty}
            t.pop("account", None)
            accounts.append({"account": a, "last_seen": r["last_seen"], **t,
                             "limits": lim.get(a), "forecast": fcs.get(a)})

        forecast = None
        if account:
            limits = lim.get(account) or self.latest_limits(account).get(account)
            forecast = fcs.get(account) or insights.forecasts(self, [account]).get(account)
        elif len(accounts) == 1:
            limits, forecast = accounts[0]["limits"], accounts[0]["forecast"]
        else:
            limits = None  # several accounts: the dashboard shows one meter pair each

        return {"now": now, "since": since, "until": until, "hours": hours, "step": step,
                "account": account, "totals": totals, "series": series,
                "by_model": by_model, "sessions": sessions, "accounts": accounts,
                "limits": limits, "forecast": forecast,
                "top_prompts": insights.top_prompts(self, since, until, account)}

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

    def _send(self, code: int, body: bytes, ctype: str = "application/json", headers=None,
              cache=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=86400" if cache else "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("X-IOMeter-Version", VERSION)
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

    def do_DELETE(self):
        self._dispatch(self._delete_locked)

    def _delete_locked(self):
        with self.server.maintenance:  # waits for a running restore
            self._delete()

    # -- helpers for the account manager --------------------------------
    def _is_local(self) -> bool:
        if self.headers.get("X-Forwarded-For") or self.headers.get("Tailscale-User-Login"):
            return False  # came through a proxy such as `tailscale serve`
        ip = self.client_address[0]
        return ip in ("127.0.0.1", "::1") or ip.startswith("::ffff:127.")

    def _range(self, qs):
        since = _float(qs.get("from", [None])[0])
        until = _float(qs.get("to", [None])[0])
        if since is not None and until is not None and until <= since:
            raise HTTPError(400, "'to' must be after 'from'")
        return since, until

    def _base_url(self) -> str:
        """The URL this request reached us at, for links the user will run."""
        host = self.headers.get("Host") or ""
        if not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]{1,255}", host):
            h, port = self.server.server_address[:2]
            host = f"127.0.0.1:{port}" if h in ("0.0.0.0", "::", "") else f"{h}:{port}"
        proto = "https" if self.headers.get("X-Forwarded-Proto", "").lower() == "https" else "http"
        return f"{proto}://{host}"

    def _local_url(self) -> str:
        """How a Claude Code profile on this same machine reaches the server."""
        h, port = self.server.server_address[:2]
        if h in ("0.0.0.0", "::", "", "::1", "127.0.0.1"):
            h = "127.0.0.1"
        return f"http://{h}:{port}"

    def _updater(self):
        if not getattr(self.server, "updater", None):
            raise HTTPError(501, "updates aren't available in this setup")
        return self.server.updater

    def _admin(self):
        p = self._principal()
        if not p["admin"]:
            raise HTTPError(403, "this needs the admin token")
        return p

    def _guard_browser_write(self):
        """Admin writes must be same-origin JSON: blocks cross-site form posts."""
        if "application/json" not in self.headers.get("Content-Type", ""):
            raise HTTPError(415, "send JSON")
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != (self.headers.get("Host") or ""):
            raise HTTPError(403, "cross-origin request refused")

    def _link_payload(self, account, token, config_dir=None, launcher=None) -> dict:
        link = self.server.links.create(account=account, token=token, base=self._base_url(),
                                        config_dir=config_dir or None, launcher=launcher)
        base = self._base_url()
        return {
            "expires": link["expires"],
            "windows": f"irm {base}/connect/{link['code']}.ps1 | iex",
            "unix": f"curl -fsSL {base}/connect/{link['code']}.sh | sh",
        }

    def _manual_payload(self, account, token) -> dict:
        base = self._base_url()
        return {
            "token": token,
            "env": {
                "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
                "OTEL_LOGS_EXPORTER": "otlp",
                "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "http/json",
                "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": f"{base}/v1/logs",
                "OTEL_EXPORTER_OTLP_LOGS_HEADERS": f"Authorization=Bearer {token}",
            },
            "statusline": f"python3 /path/to/statusline.py --url {base} --account {account}",
            "statusline_env": {"IOMETER_TOKEN": token},
        }

    def _wire_local(self, account, token, config_dir, launcher):
        if not self._is_local():
            raise HTTPError(403, "set up on this computer only works from the computer running the server")
        if connect is None:
            raise HTTPError(501, "connect.py is missing next to server.py")
        target = connect.expand(config_dir or f"~/.claude-{account}")
        home = Path.home().resolve()
        if target != home and home not in target.parents:
            raise HTTPError(400, f"the Claude Code folder must be inside {home}")
        try:
            return connect.wire(self._local_url(), token, account=account, config_dir=target,
                                data_dir=self.server.data_dir,
                                python=connect.console_python(sys.executable),
                                launcher=launcher)
        except connect.ConnectError as e:
            raise HTTPError(400, str(e))

    # -- routes -----------------------------------------------------------
    def _get(self):
        url = urlparse(self.path)
        path, qs = url.path.rstrip("/") or "/", parse_qs(url.query)
        if path in ("/", "/index.html"):
            self._send(200, (HERE / "dashboard.html").read_bytes(), "text/html; charset=utf-8")
            return
        if path == "/healthz":
            self._json(200, {"ok": True, "version": VERSION, "started": STARTED})
            return
        if path.startswith("/dist/"):
            name = path[len("/dist/"):]
            for f in DIST_FILES.get(name, []):
                if f.is_file():
                    self._send(200, f.read_bytes(), "text/plain; charset=utf-8")
                    return
            raise HTTPError(404, "not found")
        if path.startswith("/connect/"):
            self._connect_script(path[len("/connect/"):])
            return
        if path in STATIC:
            f, ctype = STATIC[path]
            fp = HERE / f
            if fp.is_file():
                extra = {"Service-Worker-Allowed": "/"} if path == "/sw.js" else None
                self._send(200, fp.read_bytes(), ctype, headers=extra, cache=path.startswith("/static/"))
                return
            raise HTTPError(404, "not found")
        if not path.startswith("/api/"):
            raise HTTPError(404, "not found")
        p = self._principal()
        if not p["can_read"]:
            raise HTTPError(403, "this key can only send data; open the dashboard with a view "
                                 "link or the admin key")
        visible = None if p["admin"] else p["account"]
        store = self.server.store
        srv = self.server
        if path == "/api/summary":
            hours = min(max(_float(qs.get("hours", ["24"])[0]) or 24, 1), 24 * 400)
            tz = max(min(_int(qs.get("tz", ["0"])[0]), 14 * 60), -14 * 60) * 60
            account = visible or _clean(qs.get("account", [""])[0])
            since, until = self._range(qs)
            body = store.summary(hours, tz, account=account, visible=visible, since=since, until=until)
            body["scoped"] = bool(visible)
            body["admin"] = bool(p["admin"])
            body["health"] = srv.health(visible)
            body["alerts"] = srv.alerts.recent(8, visible)
            self._json(200, body)
        elif path == "/api/glance":
            self._json(200, srv.glance(visible, bool(p["admin"])))
        elif path == "/api/alerts":
            self._json(200, {"alerts": srv.alerts.recent(min(_int(qs.get("limit", ["30"])[0]) or 30, 200),
                                                         visible)})
        elif path == "/api/export.csv":
            since, until = self._range(qs)
            now = time.time()
            since = since if since is not None else now - 30 * 86400
            account = visible or _clean(qs.get("account", [""])[0])
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(insights.CSV_COLUMNS)
            w.writerows(insights.export_rows(store, since, until or now, account))
            name = time.strftime("claude-io-meter-%Y%m%d", time.localtime(since))
            self._send(200, buf.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8",
                       headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})
        elif path == "/api/admin/settings":
            self._admin()
            self._json(200, srv.settings_payload())
        elif path == "/api/admin/backup.zip":
            self._admin()
            blob = backup_mod.make_backup(store, srv.accounts_path, srv.config.path, VERSION)
            name = time.strftime("claude-io-meter-backup-%Y%m%d-%H%M.zip")
            self._send(200, blob, "application/zip",
                       headers={"Content-Disposition": f'attachment; filename="{name}"'})
        elif path.startswith("/api/admin/backups/"):
            self._admin()
            name = unquote(path[len("/api/admin/backups/"):])
            f = srv.backups_dir / name
            if not re.fullmatch(r"[\w.-]+\.zip", name) or not f.is_file():
                raise HTTPError(404, "no such backup")
            try:  # only portable backups leave this computer
                blob = backup_mod.to_portable(f) if backup_mod.inspect(f).get("has_credentials") \
                    else f.read_bytes()
            except backup_mod.BackupError as e:
                raise HTTPError(400, str(e))
            self._send(200, blob, "application/zip",
                       headers={"Content-Disposition": f'attachment; filename="{name}"'})
        elif path.startswith("/api/sessions/"):
            sid = unquote(path[len("/api/sessions/"):])
            d = store.session_detail(sid, visible=visible)
            if d is None:
                raise HTTPError(404, "not found")
            self._json(200, d)
        elif path == "/api/admin/updates":
            self._admin()
            self._json(200, self._updater().status())
        elif path == "/api/admin/accounts":
            self._admin()
            auth = self.server.auth
            seen = store.last_seen()
            # named accounts: those with a key, alias targets, and plain labels seen in data;
            # identities (emails, account UUIDs) still waiting for a name are listed apart
            accounts = {a["account"]: {**a, "has_key": True} for a in auth.account_tokens()}
            for name in list(auth.raw.get("aliases", {}).values()) + list(seen):
                if name == DEFAULT_ACCOUNT or name in accounts or looks_like_identity(name):
                    continue
                accounts[name] = {"account": name, "hint": None, "created": None, "has_key": False}
            for a in accounts.values():
                a["last_seen"] = seen.get(a["account"])
            tokens = sorted(accounts.values(), key=lambda a: (not a["has_key"], a["account"].lower()))
            unlinked = sorted((a for a in seen if looks_like_identity(a)), key=lambda a: -(seen[a] or 0))
            profiles = []
            if connect is not None and self._is_local():
                try:
                    profiles = [{"account": r.get("account"), "claudeDir": r.get("claudeDir"),
                                 "launcher": r.get("launcher")}
                                for r in connect.load_profiles(self.server.data_dir)]
                except Exception:
                    profiles = []
            self._json(200, {
                "accounts": tokens,
                "unlinked": [{"identity": a, "last_seen": seen[a]} for a in unlinked],
                "open": auth.open,
                "local": {"can_wire": connect is not None and self._is_local(),
                          "home": str(Path.home()), "windows": os.name == "nt",
                          "profiles": profiles},
            })
        else:
            raise HTTPError(404, "not found")

    def _connect_script(self, name):
        code, _, ext = name.rpartition(".")
        info = self.server.links.get(code) if ext in ("ps1", "sh") else None
        if not info:
            self._send(410, b"echo 'This connect link has expired. Make a new one in the dashboard (Accounts).'\n",
                       "text/plain; charset=utf-8")
            return
        # The script carries configuration only (server, key, account, folder). The code
        # comes from the GitHub release matching this server's version, verified before it
        # is unpacked; the latest release if this version was never published.
        base, tok, acct = info["base"], info["token"], info["account"]
        cfg, launcher = info.get("config_dir"), info.get("launcher")
        tag = f"v{VERSION}"
        if ext == "ps1":
            q = lambda s: "'" + str(s).replace("'", "''") + "'"
            extra = (f" -ClaudeConfigDir {q(cfg)}" if cfg else "") + (" -NoLauncher" if launcher is False else "")
            body = (
                f"# claude-io-meter: connect this computer as {q(acct)} to {q(base)}\n"
                "# The installer comes from the GitHub release and verifies the app before using it.\n"
                "$ErrorActionPreference = 'Stop'\n"
                f"$s = Invoke-RestMethod -UseBasicParsing {q(INSTALLER_URL)}\n"
                f"& ([scriptblock]::Create($s)) -ServerUrl {q(base)} -Token {q(tok)} -Account {q(acct)} -Ref {q(tag)}{extra}\n"
            )
        else:
            q = shlex.quote
            extra = (f" --config-dir {q(cfg)}" if cfg else "") + (" --no-launcher" if launcher is False else "")
            # the setup code below (verify.py and connect.py, as this server has them) only
            # fetches and checks the release; nothing it installs comes from this server
            payload = {n: base64.b64encode((HERE / n).read_bytes()).decode() for n in ("verify.py", "connect.py")}
            boot = (
                "import base64, json, sys, types\n"
                "from pathlib import Path\n"
                f"SRC = {json.dumps(payload)}\n"
                "app = Path(sys.argv[1])\n"
                "for name in ('verify', 'connect'):\n"
                "    m = types.ModuleType(name)\n"
                "    m.__file__ = str(app / (name + '.py'))\n"
                "    sys.modules[name] = m\n"
                "    exec(compile(base64.b64decode(SRC[name + '.py']), name + '.py', 'exec'), m.__dict__)\n"
                "connect = sys.modules['connect']\n"
                "try:\n"
                "    res = connect.install_client(app, sys.argv[2], fallback_latest=True)\n"
                "except connect.ConnectError as e:\n"
                "    sys.exit('claude-io-meter: ' + str(e))\n"
                "print('Installed the client ' + res['version'] + ' from GitHub (verified: ' + res['evidence']['signature'] + ')')\n"
            )
            body = (
                "#!/bin/sh\n"
                f"# claude-io-meter: connect this computer as {q(acct)} to {q(base)}\n"
                "# Gets the client from the GitHub release and verifies it before using it.\n"
                "set -eu\n"
                f"U={q(base)}\n"
                "command -v python3 >/dev/null 2>&1 || { echo 'claude-io-meter needs python3; install it and run this again.'; exit 1; }\n"
                'D="${XDG_DATA_HOME:-$HOME/.local/share}/claude-io-meter/app"\n'
                'mkdir -p "$D"\n'
                f"python3 - \"$D\" {q(tag)} <<'IOMETER_SETUP'\n{boot}IOMETER_SETUP\n"
                f'python3 "$D/connect.py" wire --server "$U" --token {q(tok)} --account {q(acct)}{extra}\n'
            )
        self._send(200, body.encode(), "text/plain; charset=utf-8")

    def _post(self):
        path = urlparse(self.path).path.rstrip("/")
        if path == "/api/admin/restore" and "zip" in self.headers.get("Content-Type", ""):
            self._restore_upload()
            return
        if path.startswith("/api/admin/"):
            with self.server.maintenance:
                self._admin_post(path)
            return
        if path not in ("/v1/logs", "/v1/metrics", "/ingest/statusline"):
            raise HTTPError(404, "not found")
        p = self._principal()
        if not p["can_send"]:
            raise HTTPError(403, "this key can't send data; use the key the profile was set up with")
        if p["role"] == "admin" and p["legacy"]:
            self.server.legacy_send = time.time()  # shown as a health warning until migrated
        data = self._read_json()
        auth, store = self.server.auth, self.server.store
        if path == "/v1/logs":
            rows, prompts = parse_events(data)
            for r in rows + prompts:
                r["account"], r["strong"] = auth.resolve(r.pop("_ident"), p)
            added = store.add_requests(rows)
            store.add_prompts(prompts)
            if added and self.server.verbose:
                accts = sorted({r["account"] or DEFAULT_ACCOUNT for r in rows})
                sys.stderr.write(f"otlp: +{added} api_request ({', '.join(accts)})\n")
            self._json(200, {})  # ExportLogsServiceResponse (full success)
        elif path == "/v1/metrics":
            self._json(200, {})  # accepted and ignored; events are the source of truth
        else:
            acct, strong = auth.resolve({"account": data.get("account")}, p)
            acct, sample = store.add_statusline(data, acct, strong)
            srv = self.server
            if sample:
                try:
                    srv.alerts.on_limits(acct, sample)
                except Exception as e:
                    sys.stderr.write(f"alerts: {e!r}\n")
            fc = insights.forecast(store, acct, "five_hour") if sample else None
            self._json(200, {
                "ok": True, "prefs": srv.config.load()["statusline"],
                "forecast": {"eta": fc.get("eta"), "before_reset": fc["before_reset"],
                             "resets_at": fc.get("resets_at")} if fc else None})

    def _restore_upload(self):
        self._admin()
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != (self.headers.get("Host") or ""):
            raise HTTPError(403, "cross-origin request refused")
        n = _int(self.headers.get("Content-Length"))
        if not n or n > MAX_RESTORE:
            raise HTTPError(413, "send the backup zip (up to 1 GB)")
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as f:
            left = n
            while left:
                chunk = self.rfile.read(min(left, 1 << 20))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
            tmp = f.name
        try:
            qs = parse_qs(urlparse(self.path).query)
            self._json(200, self.server.restore(tmp, import_keys=qs.get("import_keys", [""])[0] == "1"))
        finally:
            os.unlink(tmp)

    def _admin_post(self, path):
        self._admin()
        self._guard_browser_write()
        data = self._read_json()
        auth = self.server.auth
        parts = path.split("/")  # ['', 'api', 'admin', 'accounts', name?, action?]

        if path == "/api/admin/accounts":
            name = (data.get("name") or "").strip()
            if not NAME_RE.match(name) or name.lower() in RESERVED:
                raise HTTPError(400, "use 1-40 letters, digits, '.', '_' or '-' (and not 'default')")
            token, admin_token = auth.create_account(name)
            body = {"account": name, "admin_token": admin_token,
                    "link": self._link_payload(name, token, data.get("remote_config_dir"),
                                               data.get("launcher")),
                    "manual": self._manual_payload(name, token), "wired": None}
            if data.get("wire_local"):
                try:
                    body["wired"] = self._wire_local(name, token, data.get("config_dir"),
                                                     data.get("launcher"))
                except HTTPError as e:
                    body["wire_error"] = e.msg
            self._json(201, body)
            return

        if len(parts) == 6 and parts[3] == "accounts" and parts[5] == "view-link":
            name = unquote(parts[4])
            known = auth.token_for(name) or name in self.server.store.last_seen() \
                or name in (auth.raw.get("aliases") or {}).values()
            if not NAME_RE.match(name) or not known:
                raise HTTPError(404, f"no account '{name}'")
            if data.get("off"):
                self._json(200, {"account": name, "removed": auth.drop_reader(name)})
                return
            tok = auth.reader_for(name)
            self._json(200, {"account": name, "url": f"{self._base_url()}/#token={tok}"})
            return

        if len(parts) == 6 and parts[3] == "accounts" and parts[5] in ("link", "wire"):
            name = unquote(parts[4])
            token = auth.token_for(name)
            if not token:
                raise HTTPError(404, f"no account '{name}'")
            if parts[5] == "link":
                self._json(200, {"account": name,
                                 "link": self._link_payload(name, token, data.get("remote_config_dir"),
                                                            data.get("launcher")),
                                 "manual": self._manual_payload(name, token)})
            else:
                self._json(200, {"account": name,
                                 "wired": self._wire_local(name, token, data.get("config_dir"),
                                                           data.get("launcher"))})
            return

        srv = self.server
        if path == "/api/admin/settings":
            self._json(200, srv.apply_settings(data))
            return
        if path == "/api/admin/settings/port":
            self._json(202, srv.change_port(data.get("port")))
            return
        if path == "/api/admin/alerts/test":
            res = srv.notifier.send("Claude I/O Meter test",
                                    "Notifications work. You'll see limit alerts like this one.",
                                    wait=True)
            self._json(200, res)
            return
        if path == "/api/admin/backups":
            f = backup_mod.snapshot(srv.store, srv.accounts_path, srv.config.path, VERSION,
                                    srv.backups_dir, prefix="manual", keep=10)
            self._json(201, {"created": f.name, "backups": backup_mod.list_backups(srv.backups_dir)})
            return
        if path == "/api/admin/restore":
            name = str(data.get("name") or "")
            f = srv.backups_dir / name
            if not re.fullmatch(r"[\w.-]+\.zip", name) or not f.is_file():
                raise HTTPError(404, "no such backup")
            self._json(200, srv.restore(str(f), import_keys=data.get("import_keys") is True))
            return

        if path.startswith("/api/admin/updates"):
            up = self._updater()
            try:
                if path == "/api/admin/updates/rollback":
                    self._json(202, up.rollback())
                    return
                if path == "/api/admin/updates":
                    if "mode" not in data and "verify" not in data:
                        raise updater.UpdateError("send mode and/or verify")
                    up.set_mode(data.get("mode"), data.get("verify"))
                    self._json(200, up.status())
                elif path == "/api/admin/updates/check":
                    self._json(200, up.check())
                elif path == "/api/admin/updates/apply":
                    if not up.can_apply:
                        raise updater.UpdateError(up.reason)
                    if up.busy:
                        raise updater.UpdateError("an update is already running")

                    def run():
                        try:
                            up.apply()
                        except Exception:
                            pass  # recorded in the update state
                    threading.Thread(target=run, daemon=True).start()
                    self._json(202, {"ok": True, "started": True})
                else:
                    raise HTTPError(404, "not found")
            except updater.UpdateError as e:
                raise HTTPError(409, str(e))
            return

        if path == "/api/admin/aliases":
            identity = _clean(data.get("identity"), 200)
            name = (data.get("name") or "").strip()
            if not identity or not NAME_RE.match(name) or name.lower() in RESERVED:
                raise HTTPError(400, "need an identity and a valid account name")
            auth.set_alias(identity, name)
            self.server.store.retag(identity, name)
            self._json(200, {"ok": True, "identity": identity, "account": name})
            return
        raise HTTPError(404, "not found")

    def _delete(self):
        url = urlparse(self.path)
        parts = url.path.rstrip("/").split("/")
        if len(parts) != 5 or parts[:4] != ["", "api", "admin", "accounts"]:
            raise HTTPError(404, "not found")
        self._admin()
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != (self.headers.get("Host") or ""):
            raise HTTPError(403, "cross-origin request refused")
        name = unquote(parts[4])
        removed = self.server.auth.revoke(name)
        self.server.links.drop_account(name)
        if not removed:
            raise HTTPError(404, f"no account '{name}'")
        disconnected = None
        if parse_qs(url.query).get("disconnect", ["0"])[0] == "1" and connect and self._is_local():
            disconnected = connect.unwire(account=name, data_dir=self.server.data_dir)["removed"]
        self._json(200, {"ok": True, "revoked": removed, "disconnected": disconnected})


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError, TimeoutError)):
            return  # clients closing keep-alive connections is normal
        super().handle_error(request, client_address)

    def __init__(self, addr, store: Store, auth: Auth, verbose: bool, data_dir=None,
                 config=None, notifier=None, retention_days=90):
        super().__init__(addr, Handler)
        self.store, self.auth, self.verbose = store, auth, verbose
        self.links = Links()
        self.updater = None
        self.restart = None  # set by main(): re-exec this process (updates, port change)
        # where profile wiring keeps its records (shared with the installers)
        self.data_dir = Path(data_dir) if data_dir else (
            connect.default_data_dir() if connect else HERE.parent / "data")
        self.accounts_path = auth.path
        self.config = config or config_mod.Config(self.data_dir / "config.json")
        self.backups_dir = self.data_dir / "backups"      # portable: listed and served by the dashboard
        self.recovery_dir = self.data_dir / "recovery"    # complete, keys included: never served
        self.retention_default = retention_days
        self.notifier = notifier or alerts_mod.Notifier(lambda: self.dashboard_url())
        self.alerts = alerts_mod.AlertEngine(store, self.config, self.notifier,
                                             log=lambda m: verbose and sys.stderr.write(m + "\n"))
        # held by a restore; other admin writes wait for it (ingestion waits on the store lock)
        self.maintenance = threading.RLock()
        self.legacy_send = None  # last time data came in with an old admin key
        self._recover_restore()  # before serving anything
        try:  # older backups with keys don't stay where the dashboard serves them
            moved = backup_mod.separate_legacy(self.backups_dir, self.recovery_dir)
            if moved:
                sys.stderr.write(f"backups: moved {len(moved)} older backup(s) with keys to "
                                 "recovery/legacy; portable copies stay in backups\n")
        except Exception as e:
            sys.stderr.write(f"backups: couldn't separate older backups ({e.__class__.__name__})\n")

    # ---- addresses -----------------------------------------------------------
    @property
    def port(self) -> int:
        return self.server_address[1]

    def local_url(self) -> str:
        h = self.server_address[0]
        if h in ("0.0.0.0", "::", "", "::1", "127.0.0.1"):
            h = "127.0.0.1"
        return f"http://{h}:{self.port}"

    def admin_token(self):
        return next((t for t, p in self.auth.tokens.items() if p["admin"]), None)

    def dashboard_url(self, open_=None) -> str:
        frag = {}
        tok = self.admin_token()
        if tok:
            frag["token"] = tok
        if open_:
            frag["open"] = open_
        return self.local_url() + "/" + ("#" + "&".join(f"{k}={v}" for k, v in frag.items()) if frag else "")

    def kind(self) -> str:
        return self.updater.kind if self.updater else "files"

    def retention_days(self) -> int:
        return self.config.get("data", "retention_days") or self.retention_default

    # ---- views ---------------------------------------------------------------
    def health(self, visible=None) -> list:
        keyed = [{"account": a["account"], "created": a.get("created")}
                 for a in self.auth.account_tokens()]
        try:
            up = self.updater.status() if self.updater and not visible else None
        except Exception:
            up = None
        issues = insights.health(self.store, keyed, self.config.get("health", "quiet_days") or 3,
                                 up, visible)
        if not visible and self.legacy_send and time.time() - self.legacy_send < 7 * 86400:
            issues.insert(0, {
                "key": "legacy-send", "level": "warning", "since": self.legacy_send,
                "title": "Something still sends data with the dashboard key",
                "text": "A Claude Code profile or another tool sends with the admin key. That still "
                        "works for now, but a later version stops accepting it. Run the setup "
                        "again on that computer (Accounts → Set up another computer), or give it "
                        "an account's key."})
        return issues

    def glance(self, visible=None, admin=False) -> dict:
        lim = self.store.latest_limits(visible)
        fcs = insights.forecasts(self.store, list(lim))
        rows = []
        for a, l in lim.items():
            f5 = (fcs.get(a) or {}).get("five_hour") or {}
            rows.append({"account": a, "five_hour_pct": l.get("five_hour_pct"),
                         "five_hour_resets": l.get("five_hour_resets"),
                         "five_hour_ts": l.get("five_hour_ts"),
                         "seven_day_pct": l.get("seven_day_pct"),
                         "seven_day_resets": l.get("seven_day_resets"),
                         "eta": f5.get("eta") if f5.get("before_reset") else None})
        rows.sort(key=lambda r: -(r["five_hour_pct"] if r["five_hour_pct"] is not None else -1))
        avail = False
        if admin and self.updater:
            try:
                avail = self.updater.status()["available"]
            except Exception:
                pass
        return {"version": VERSION, "now": time.time(), "accounts": rows,
                "worst": rows[0] if rows else None, "issues": len(self.health(visible)),
                "update_available": avail, "tray": {"enabled": bool(self.config.get("tray", "enabled"))},
                "dashboard": self.dashboard_url() if admin else self.local_url() + "/"}

    def settings_payload(self) -> dict:
        cfg = self.config.load()
        return {
            "config": cfg, "version": VERSION, "kind": self.kind(), "windows": os.name == "nt",
            "port": self.port, "port_editable": os.name == "nt" and self.kind() == "windows",
            "retention_effective": self.retention_days(), "retention_default": self.retention_default,
            "db": self.store.stats(), "backups": backup_mod.list_backups(self.backups_dir),
            "tray": {"available": self.tray_available(), "enabled": cfg["tray"]["enabled"]},
            "notifier": self.notifier.method, "dashboard_url": self.dashboard_url(),
        }

    # ---- changes -------------------------------------------------------------
    def apply_settings(self, patch: dict) -> dict:
        before = self.retention_days()
        try:
            self.config.update(patch)
        except config_mod.ConfigError as e:
            raise HTTPError(400, str(e))
        if self.retention_days() < before:
            self.store.prune(self.retention_days())
        if (patch.get("tray") or {}).get("enabled"):
            self.start_tray()
        return self.settings_payload()

    def _reload_state(self) -> None:
        """After the database, keys or settings were replaced underneath us."""
        self.store._last_limit.clear()
        self.auth.mtime = None  # force a re-read even within the same second
        self.auth._reload()
        self.config.load()

    def _recover_restore(self) -> None:
        pending = self.data_dir / backup_mod.PENDING
        try:
            if backup_mod.recover(self.store, self.accounts_path, self.config.path, pending,
                                  reload=self._reload_state, migrate=self.store.migrate):
                sys.stderr.write("restore: an interrupted restore was undone\n")
        except Exception as e:
            sys.stderr.write(f"restore: couldn't undo an interrupted restore ({e.__class__.__name__}); "
                             f"the saved state stays in {backup_mod.PENDING}\n")

    def restore(self, zip_path, import_keys=False) -> dict:
        """
        Restore history and settings; this computer's keys stay unless import_keys and
        the backup holds keys (only backups from v0.6.1 and earlier, or local recovery
        copies, do). The complete current state is saved to data/recovery first, and a
        portable copy to data/backups, so the restore can be undone from the dashboard.
        """
        if not self.maintenance.acquire(blocking=False):
            raise HTTPError(409, "a restore is already running")
        try:
            backup_mod.inspect(zip_path)
            backup_mod.snapshot(self.store, self.accounts_path, self.config.path, VERSION,
                                self.recovery_dir, prefix="before-restore", keep=3, mode="local")
            backup_mod.snapshot(self.store, self.accounts_path, self.config.path, VERSION,
                                self.backups_dir, prefix="before-restore", keep=3)
            res = backup_mod.restore_backup(
                self.store, self.accounts_path, self.config.path, zip_path,
                migrate=self.store.migrate, validate_config=config_mod.validate,
                prepare_db=lambda path: Store(str(path)).db.close(),
                reload=self._reload_state, pending_dir=self.data_dir / backup_mod.PENDING,
                import_keys=import_keys)
            # accounts in the restored history with no sending key here: set them up again
            res["relink"] = sorted(a for a in self.store.last_seen()
                                   if a != DEFAULT_ACCOUNT and not looks_like_identity(a)
                                   and not self.auth.token_for(a))
            return res
        except backup_mod.RestoreFailed as e:
            raise HTTPError(500, str(e))
        except backup_mod.BackupError as e:
            raise HTTPError(400, str(e))
        finally:
            self.maintenance.release()

    def tray_available(self) -> bool:
        return os.name == "nt" and (HERE / "tray.ps1").is_file()

    def start_tray(self) -> bool:
        """Windows: start the tray icon (it exits by itself if one is already running)."""
        if not self.tray_available() or not self.config.get("tray", "enabled"):
            return False
        env = {**os.environ, "IOMETER_TRAY_TOKEN": self.admin_token() or ""}
        try:
            subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
                 "-File", str(HERE / "tray.ps1"), "-Port", str(self.port),
                 "-DataDir", str(self.data_dir), "-Accounts", str(self.accounts_path)],
                env=env, close_fds=True, creationflags=0x08000000 | 0x00000200)
            return True
        except OSError as e:
            sys.stderr.write(f"tray: {e}\n")
            return False

    def change_port(self, new_port) -> dict:
        if not (os.name == "nt" and self.kind() == "windows"):
            raise HTTPError(409, "Changing the port here works on the Windows install. "
                                 "Elsewhere, start the server with --port or IOMETER_PORT.")
        try:
            new_port = int(new_port)
        except (TypeError, ValueError):
            raise HTTPError(400, "port must be a number")
        if not 1024 <= new_port <= 65535 or new_port == self.port:
            raise HTTPError(400, "pick a different port between 1024 and 65535")
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", new_port))
            except OSError:
                raise HTTPError(409, f"port {new_port} is already in use")
        old_url, new_url = self.local_url(), f"http://127.0.0.1:{new_port}"
        if connect:
            connect.move(old_url, new_url, self.data_dir)
        import winreg
        run = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, run, 0, winreg.KEY_READ | winreg.KEY_WRITE) as k:
            value, typ = winreg.QueryValueEx(k, "ClaudeIoMeter")
            winreg.SetValueEx(k, "ClaudeIoMeter", 0, typ,
                              re.sub(r"--port\s+\d+", f"--port {new_port}", value))
        inst = self.data_dir / "install.json"
        try:
            state = json.loads(inst.read_text(encoding="utf-8-sig"))
            state["port"] = new_port
            inst.write_text(json.dumps(state, indent=2), encoding="utf-8")
        except (OSError, ValueError):
            pass
        shortcut = Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs/Claude IO Meter.url"
        try:
            shortcut.write_text(shortcut.read_text(encoding="utf-8").replace(
                f"127.0.0.1:{self.port}/", f"127.0.0.1:{new_port}/"), encoding="utf-8")
        except OSError:
            pass
        if "--port" in sys.argv:
            sys.argv[sys.argv.index("--port") + 1] = str(new_port)
        else:
            sys.argv += ["--port", str(new_port)]
        if self.restart:
            self.restart()
        tok = self.admin_token()
        return {"ok": True, "port": new_port, "url": f"{new_url}/" + (f"#token={tok}" if tok else "")}


def refresh_profiles(data_dir, version=None, log=None) -> list:
    """
    Once per version: add what this version wires (the io-meter mod) to the Claude Code
    profiles this computer connected earlier. Updates don't re-run the profile setup, and
    leave everything else in settings.json alone; connect.refresh only adds the mod where
    it's missing, skips profiles set up with --no-mod and ones that aren't ours any more.
    """
    version = version or VERSION
    log = log or (lambda m: None)
    if connect is None:
        return []
    marker = Path(data_dir) / "profiles-refreshed"
    try:
        if marker.read_text(encoding="utf-8").strip() == version:
            return []
    except OSError:
        pass
    res = connect.refresh(data_dir)
    for n in res.get("notes") or []:
        log(f"profiles: {n}")
    if res.get("updated"):
        log("profiles: turned on the io-meter mod for " + ", ".join(map(str, res["updated"])))
    try:
        marker.write_text(version, encoding="utf-8")
    except OSError:
        pass
    return res.get("updated") or []


def migrate_profile_keys(data_dir, auth, log=None) -> list:
    """
    Profiles on this computer that send with the dashboard key (set up before keys had
    roles) move to a send-only key, so a key sitting in settings.json can't open the
    dashboard. Runs at every start; does nothing once they're moved. Profiles on other
    computers keep working with the old key, and the dashboard shows a warning.
    """
    log = log or (lambda m: None)
    if connect is None or auth.open:
        return []
    def pick(old, account):
        if not auth.is_legacy_admin(old):
            return None
        new = auth.collector_for_profile(account)
        p = auth.principal("Bearer " + new)  # make sure it works before handing it out
        return new if p and p["can_send"] and not p["admin"] else None

    res = connect.rekey(data_dir, pick)
    for n in res.get("notes") or []:
        log(f"profiles: couldn't move to a send-only key: {n}")
    if res.get("changed"):
        log("profiles: now sending with a send-only key: " + ", ".join(map(str, res["changed"])))
    return res.get("changed") or []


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
    ap.add_argument("--data-dir", default=os.environ.get("IOMETER_DATA_DIR"),
                    help="settings, backups and profile records (default: data/ next to app/)")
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
    srv = Server((args.host, args.port), store, auth, args.verbose, args.data_dir,
                 retention_days=args.retention_days)
    store.prune(srv.retention_days())

    def housekeeping():
        while True:
            time.sleep(3600)
            try:
                store.prune(srv.retention_days())
                cfg = srv.config.get("data")
                if cfg.get("auto_backup") and backup_mod.due(srv.backups_dir):
                    backup_mod.snapshot(store, srv.accounts_path, srv.config.path, VERSION,
                                        srv.backups_dir, keep=cfg.get("backups_keep") or 4)
            except Exception as e:
                sys.stderr.write(f"housekeeping: {e!r}\n")

    threading.Thread(target=housekeeping, daemon=True).start()
    srv.alerts.start()

    restarting = threading.Event()

    def restart():
        restarting.set()
        threading.Thread(target=lambda: (time.sleep(0.5), srv.shutdown()), daemon=True).start()

    srv.restart = restart
    if updater is not None:
        try:
            srv.updater = updater.Updater(app_dir=HERE, data_dir=srv.data_dir, restart=restart,
                                          self_check=lambda: srv.store.summary(1, 0))
            srv.updater.start()
        except Exception as e:
            sys.stderr.write(f"updates disabled: {e}\n")
    threading.Timer(2.0, srv.start_tray).start()

    def profiles_once():
        log = lambda m: print(time.strftime("%Y-%m-%d %H:%M:%S"), m, flush=True)  # noqa: E731
        try:
            refresh_profiles(srv.data_dir, log=log)
        except Exception as e:
            sys.stderr.write(f"profiles: {e!r}\n")
        try:
            migrate_profile_keys(srv.data_dir, srv.auth, log=log)
        except Exception as e:
            sys.stderr.write(f"profiles: {type(e).__name__}\n")
    threading.Thread(target=profiles_once, name="profiles", daemon=True).start()
    print(time.strftime("%Y-%m-%d %H:%M:%S"), end="  ")
    n_scoped = sum(1 for t in auth.tokens.values() if not t["admin"])
    print(f"claude-io-meter on http://{args.host}:{args.port}  db={args.db}  "
          f"auth={'off' if auth.open else f'on ({n_scoped} account token(s))'}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    if restarting.is_set():  # new files (update, rollback) or a new port: come back
        srv.server_close()
        store.db.close()
        print(time.strftime("%Y-%m-%d %H:%M:%S"), " restarting", flush=True)
        if os.name == "nt":
            subprocess.Popen([sys.executable] + sys.argv, close_fds=True,
                             creationflags=0x00000008 | 0x00000200)
        else:
            os.execv(sys.executable, [sys.executable] + sys.argv)

if __name__ == "__main__":
    main()
