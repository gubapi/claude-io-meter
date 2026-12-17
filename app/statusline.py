#!/usr/bin/env python3
"""
Claude Code statusLine command for claude-io-meter.

Claude Code runs this script and pipes its session JSON to stdin. The script
prints a compact meter line, then forwards a trimmed copy of the JSON to your
claude-io-meter server. Only these fields are sent: session id/name, model,
project folder name, context-window numbers, the cost estimate, the 5h/7d
rate-limit windows and the account label. No paths, prompts or code.

If the server is down, the status line still renders; the forward just times
out quietly after IOMETER_TIMEOUT seconds (default 0.4).

Settings come from, in order of precedence:
    command-line flags   --account NAME  --url URL  --config FILE
    environment          IOMETER_ACCOUNT IOMETER_URL IOMETER_TOKEN IOMETER_CONFIG
    a JSON config file   {"url": ..., "token": ..., "account": ...}
                         default: ../data/client.json next to this script

Which segments show (and a compact mode) is set in the dashboard: the server
sends those preferences, plus a forecast of when the 5-hour limit will be hit,
in its reply. They're cached next to the config file and used on the next
redraw, so the status line never waits for the network.

Other environment variables:
    IOMETER_TIMEOUT  forward timeout in seconds (default 0.4)
    IOMETER_DISABLE  set to 1 to render only, without forwarding
    NO_COLOR         set to disable ANSI colours
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_SEGMENTS = {"account": True, "model": True, "context": True, "five_hour": True,
                    "seven_day": True, "eta": True, "last": True, "cost": False, "hint": True}

TIMEOUT = float(os.environ.get("IOMETER_TIMEOUT", "0.4"))
COLOR = not os.environ.get("NO_COLOR")

# Catppuccin Mocha truecolour; most modern terminals support it
C = {
    "dim": "\033[38;2;108;112;134m",
    "text": "\033[38;2;205;214;244m",
    "green": "\033[38;2;166;227;161m",
    "yellow": "\033[38;2;249;226;175m",
    "red": "\033[38;2;243;139;168m",
    "blue": "\033[38;2;137;180;250m",
    "peach": "\033[38;2;250;179;135m",
    "mauve": "\033[38;2;203;166;247m",
    "reset": "\033[0m",
}


def paint(s, color):
    return f"{C[color]}{s}{C['reset']}" if COLOR else s


def g(d, *path):
    for p in path:
        if not isinstance(d, dict):
            return None
        d = d.get(p)
    return d


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def tok(n):
    n = num(n) or 0
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return f"{int(n)}"


def pct(p):
    color = "green" if p < 50 else "yellow" if p < 80 else "red"
    return paint(f"{p:.0f}%", color)


def until(epoch):
    secs = int((num(epoch) or 0) - time.time())
    if secs <= 0:
        return ""
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    return f"{d}d{h}h" if d else f"{h}h{m:02d}m" if h else f"{m}m"


# ---------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------
def parse_args(argv):
    opts, i = {}, 0
    while i < len(argv):
        a = argv[i]
        if a in ("--account", "--url", "--config") and i + 1 < len(argv):
            opts[a[2:]] = argv[i + 1]
            i += 2
            continue
        if a.startswith(("--account=", "--url=", "--config=")):
            k, v = a[2:].split("=", 1)
            opts[k] = v
        i += 1
    return opts


def load_settings(argv):
    cli = parse_args(argv)
    path = cli.get("config") or os.environ.get("IOMETER_CONFIG")
    if not path:
        default = Path(__file__).resolve().parent.parent / "data" / "client.json"
        path = str(default) if default.exists() else None
    cfg = {}
    if path:
        try:
            cfg = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cfg = {}

    def pick(key, env):
        return cli.get(key) or os.environ.get(env) or cfg.get(key) or None

    url = (pick("url", "IOMETER_URL") or "http://127.0.0.1:8787").rstrip("/")
    account = pick("account", "IOMETER_ACCOUNT")
    if path:
        cache = Path(path).with_suffix(".cache.json")
    else:
        key = hashlib.sha1(f"{url}|{account}".encode()).hexdigest()[:12]
        cache = Path(tempfile.gettempdir()) / f"claude-io-meter-{key}.json"
    return {"url": url, "token": pick("token", "IOMETER_TOKEN") or "", "account": account,
            "cache": cache}


def read_cache(settings):
    try:
        c = json.loads(settings["cache"].read_text(encoding="utf-8"))
        return c if isinstance(c, dict) else {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def write_cache(settings, reply):
    try:
        tmp = settings["cache"].with_name(settings["cache"].name + ".tmp")
        tmp.write_text(json.dumps({"at": time.time(), "prefs": reply.get("prefs"),
                                   "forecast": reply.get("forecast")}), encoding="utf-8")
        os.replace(tmp, settings["cache"])
    except (OSError, KeyError, TypeError):
        pass


# ---------------------------------------------------------------------------
# output
# ---------------------------------------------------------------------------
def eta_text(forecast, resets_at, now=None):
    """'25m' / '1h40m' until the 5-hour limit at the current pace, if before the reset."""
    now = now or time.time()
    if not isinstance(forecast, dict) or not forecast.get("before_reset") or not forecast.get("eta"):
        return ""
    if resets_at and forecast.get("resets_at") and abs(forecast["resets_at"] - resets_at) > 300:
        return ""  # forecast is for an older window
    secs = int(forecast["eta"] - now)
    if secs <= 0 or secs > 5 * 3600:
        return ""
    h, m = divmod(secs // 60, 60)
    return f"{h}h{m:02d}m" if h else f"{max(m, 1)}m"


def render(p, account=None, prefs=None, forecast=None):
    prefs = prefs if isinstance(prefs, dict) else {}
    seg = {**DEFAULT_SEGMENTS, **(prefs.get("segments") or {})}
    compact = bool(prefs.get("compact"))
    sep = paint(" │ " if not compact else " ", "dim")
    parts = []

    head = ""
    if seg["model"]:
        name = g(p, "model", "display_name") or g(p, "model", "id") or "claude"
        head = paint(name.split()[0] if compact else name, "text")
    if seg["account"] and account:
        head = paint(f"[{account}]" + ("" if compact or not head else " "), "mauve") + head
    if head:
        parts.append(head)

    ctx = num(g(p, "context_window", "used_percentage"))
    if seg["context"] and ctx is not None:
        hint = paint(" /compact?", "yellow") if seg["hint"] and ctx >= 80 else ""
        parts.append((paint("ctx ", "dim") if not compact else "") + pct(ctx) + hint)

    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        used = num(g(p, "rate_limits", key, "used_percentage"))
        if not seg[key] or used is None:
            continue
        resets = g(p, "rate_limits", key, "resets_at")
        text = paint(label + ("" if compact else " "), "dim") + pct(used)
        if not compact:
            left = until(resets)
            text += paint(f" ↻{left}", "dim") if left else ""
        if key == "five_hour" and seg["eta"]:
            eta = eta_text(forecast, num(resets))
            if eta:
                text += paint(f" ⚠{eta}" if not compact else f"⚠{eta}", "red")
        parts.append(text)

    if seg["last"] and not compact:
        cu = g(p, "context_window", "current_usage") or {}
        fresh_in = num(cu.get("input_tokens")) or 0
        cached_in = (num(cu.get("cache_read_input_tokens")) or 0) + \
                    (num(cu.get("cache_creation_input_tokens")) or 0)
        out = num(cu.get("output_tokens")) or 0
        if fresh_in or cached_in or out:
            parts.append(paint("last ", "dim")
                         + paint(f"↑{tok(fresh_in)}", "blue")
                         + paint(f"+{tok(cached_in)}c", "dim")
                         + " " + paint(f"↓{tok(out)}", "peach"))

    cost = num(g(p, "cost", "total_cost_usd"))
    if seg["cost"] and cost is not None:
        parts.append(paint(f"${cost:.2f}", "green"))
    return sep.join(parts)


def trim(p, account=None):
    project = g(p, "workspace", "project_dir") or p.get("cwd") or ""
    rl = p.get("rate_limits") or {}
    cw = p.get("context_window") or {}
    return {
        "ts": time.time(),
        "account": account,
        "session_id": p.get("session_id"),
        "session_name": p.get("session_name"),
        "version": p.get("version"),
        "model": {"id": g(p, "model", "id"), "display_name": g(p, "model", "display_name")},
        "project": os.path.basename(str(project).rstrip("/\\")) or None,
        "context_window": {k: cw.get(k) for k in (
            "used_percentage", "context_window_size",
            "total_input_tokens", "total_output_tokens")},
        "cost": {"total_cost_usd": g(p, "cost", "total_cost_usd")},
        "rate_limits": {k: rl[k] for k in ("five_hour", "seven_day") if k in rl},
    }


def forward(p, settings):
    headers = {"Content-Type": "application/json"}
    if settings["token"]:
        headers["Authorization"] = f"Bearer {settings['token']}"
    req = urllib.request.Request(f"{settings['url']}/ingest/statusline", method="POST",
                                 data=json.dumps(trim(p, settings["account"])).encode(),
                                 headers=headers)
    # bypass any HTTP(S)_PROXY so a local server isn't routed through it
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=TIMEOUT) as r:
            server_version = r.headers.get("X-IOMeter-Version")
            body = r.read(65536)
    except Exception:
        return  # never break the status line over telemetry
    try:
        reply = json.loads(body or b"{}")
        if isinstance(reply, dict) and ("prefs" in reply or "forecast" in reply):
            write_cache(settings, reply)
    except ValueError:
        pass
    try:
        follow_server(settings, server_version, opener)
    except Exception:
        pass


SYNC_EVERY = 6 * 3600


# the io-meter mod for the desktop app and VS Code (kept in step with connect.py's list)
MOD_FILES = ("mod/.claude-plugin/marketplace.json", "mod/io-meter/.claude-plugin/plugin.json",
             "mod/io-meter/hooks/hooks.json", "mod/io-meter/hooks/register.js")


def follow_server(settings, server_version, opener):
    """
    On a computer connected to someone else's server (no server.py here), keep
    this script and connect.py at the server's version. Checked at most every
    6 hours; files are swapped atomically and VERSION goes last.
    """
    here = Path(__file__).resolve().parent
    if not server_version or (here / "server.py").exists() or (here.parent / ".git").exists():
        return
    try:
        local = (here / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        local = ""
    if local == server_version.strip():
        return
    marker = here / ".last-sync"
    if marker.exists() and time.time() - marker.stat().st_mtime < SYNC_EVERY:
        return
    marker.touch()
    for name in ("statusline.py", "connect.py", *MOD_FILES, "VERSION"):
        try:
            with opener.open(f"{settings['url']}/dist/{name}", timeout=3) as r:
                body = r.read()
        except urllib.error.HTTPError:
            if name in MOD_FILES:
                continue  # an older server without the mod
            raise
        if not body:
            return
        if name.endswith(".py"):
            compile(body.decode("utf-8"), name, "exec")  # don't install something broken
        target = here / name
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".new")
        tmp.write_bytes(body)
        os.replace(tmp, target)
    if (here / "connect.py").exists():  # new versions can wire more (the mod): add it
        try:
            subprocess.Popen([sys.executable, str(here / "connect.py"), "refresh"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True,
                             creationflags=0x08000000 if os.name == "nt" else 0)
        except OSError:
            pass


def main():
    try:  # Windows pipes default to the ANSI code page; Claude Code reads UTF-8
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    settings = load_settings(sys.argv[1:])
    try:  # Claude Code sends UTF-8; don't let Windows decode it with the ANSI code page
        raw = sys.stdin.buffer.read().decode("utf-8-sig", errors="replace")
        p = json.loads(raw or "{}")
    except (json.JSONDecodeError, AttributeError):
        print("io-meter: unreadable status line input")
        return
    cache = read_cache(settings)
    fresh = time.time() - (cache.get("at") or 0) < 900  # a forecast older than 15 min is stale
    print(render(p, settings["account"], cache.get("prefs"),
                 cache.get("forecast") if fresh else None), flush=True)
    if os.environ.get("IOMETER_DISABLE") != "1":
        forward(p, settings)


if __name__ == "__main__":
    main()
