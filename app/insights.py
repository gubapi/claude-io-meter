"""
Read-side analysis for claude-io-meter: limit forecasts, per-session hints,
the most expensive prompts, feed health, and CSV export rows.

Everything here works from data the server already stores; nothing is fetched.
"""
from __future__ import annotations

import time
from datetime import datetime

DEFAULT_ACCOUNT = "default"
WINDOWS = {"five_hour": 3600, "seven_day": 24 * 3600}   # how far back the pace is measured
MIN_SPAN = {"five_hour": 300, "seven_day": 3600}          # need at least this much history
RESET_JITTER = 300


# ---------------------------------------------------------------------------
# forecast: when will the current pace hit 100%?
# ---------------------------------------------------------------------------
def forecast_from(samples, now=None, resets_at=None, min_span=300):
    """
    samples: [(ts, pct)] for one account and one limit window, oldest first.
    Returns None when there's too little history, else
      {"current", "rate_per_hour", "eta", "minutes", "before_reset"}
    eta is when 100% is reached at the fitted pace (None if usage isn't rising).
    """
    now = now or time.time()
    pts = [(float(t), float(p)) for t, p in samples if t is not None and p is not None]
    if len(pts) < 2 or pts[-1][0] - pts[0][0] < min_span:
        return None
    current = pts[-1][1]
    if current >= 100:
        return {"current": current, "rate_per_hour": None, "eta": pts[-1][0], "minutes": 0,
                "before_reset": True}
    n = len(pts)
    mt = sum(t for t, _ in pts) / n
    mp = sum(p for _, p in pts) / n
    var = sum((t - mt) ** 2 for t, _ in pts)
    if var <= 0:
        return None
    slope = sum((t - mt) * (p - mp) for t, p in pts) / var   # % per second
    rate = round(slope * 3600, 2)
    if slope * 3600 < 0.5:  # flat or falling: no meaningful ETA
        return {"current": current, "rate_per_hour": rate, "eta": None, "minutes": None,
                "before_reset": False}
    eta = now + (100 - current) / slope
    return {"current": current, "rate_per_hour": rate, "eta": eta,
            "minutes": max(0, round((eta - now) / 60)),
            "before_reset": bool(resets_at and eta < resets_at)}


def forecast(store, account, window, now=None):
    """Forecast one window for one account from the stored limit samples."""
    now = now or time.time()
    col_p, col_r = f"{window}_pct", f"{window}_resets"
    rows = store._q(
        f"""SELECT ts, {col_p} AS pct, {col_r} AS resets FROM limits
            WHERE COALESCE(account,'{DEFAULT_ACCOUNT}') = ? AND ts >= ? AND {col_p} IS NOT NULL
            ORDER BY ts""", (account, now - WINDOWS[window]))
    if not rows:
        return None
    resets = rows[-1]["resets"]
    if resets and resets < now:
        return None  # the window already reset
    same = [(r["ts"], r["pct"]) for r in rows
            if not resets or not r["resets"] or abs(r["resets"] - resets) < RESET_JITTER]
    fc = forecast_from(same, now, resets, MIN_SPAN[window])
    if fc:
        fc["resets_at"] = resets
    return fc


def forecasts(store, accounts, now=None) -> dict:
    out = {}
    for a in accounts:
        f5, f7 = forecast(store, a, "five_hour", now), forecast(store, a, "seven_day", now)
        if f5 or f7:
            out[a] = {"five_hour": f5, "seven_day": f7}
    return out


# ---------------------------------------------------------------------------
# per-session hints
# ---------------------------------------------------------------------------
def _fmt(n):
    n = float(n or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.0f}k"
    return str(int(n))


def cache_ratio(s) -> float | None:
    total = (s.get("input_tokens") or 0) + (s.get("cache_read_tokens") or 0) + \
            (s.get("cache_creation_tokens") or 0)
    return round(100 * (s.get("cache_read_tokens") or 0) / total, 1) if total else None


def session_hints(s) -> list[dict]:
    hints = []
    ctx = s.get("ctx_used_pct")
    reqs = s.get("requests") or 0
    cr = s.get("cache_read_tokens") or 0
    if ctx is not None and ctx >= 80:
        hints.append({"kind": "context",
                      "text": f"Context is {ctx:.0f}% full. /compact, or a fresh session for a new "
                              "task, shrinks what every request has to re-read."})
    if reqs >= 20 and cr / reqs >= 100_000:
        hints.append({"kind": "heavy",
                      "text": f"Each request re-reads about {_fmt(cr / reqs)} cached tokens. "
                              "Starting a fresh session for unrelated work is cheaper."})
    ratio = cache_ratio(s)
    if reqs >= 10 and ratio is not None and ratio < 50:
        hints.append({"kind": "cache",
                      "text": f"Only {ratio:.0f}% of input came from cache. Long pauses between "
                              "messages can let the prompt cache expire."})
    return hints


# ---------------------------------------------------------------------------
# most expensive prompts
# ---------------------------------------------------------------------------
def top_prompts(store, since, until, account=None, limit=10) -> list[dict]:
    flt = f"(? IS NULL OR COALESCE(r.account,'{DEFAULT_ACCOUNT}') = ?)"
    return store._q(
        f"""SELECT r.prompt_id, MIN(r.ts) AS first_ts, MAX(r.ts) AS last_ts, COUNT(*) AS requests,
                   SUM(r.input_tokens) AS input_tokens, SUM(r.output_tokens) AS output_tokens,
                   SUM(r.cache_read_tokens) AS cache_read_tokens,
                   SUM(r.cache_creation_tokens) AS cache_creation_tokens,
                   SUM(r.cost_usd) AS cost_usd, MAX(r.session_id) AS session_id,
                   GROUP_CONCAT(DISTINCT r.model) AS models,
                   COUNT(DISTINCT COALESCE(r.agent_name, r.query_source)) AS sources,
                   COALESCE(MAX(r.account),'{DEFAULT_ACCOUNT}') AS account,
                   MAX(s.name) AS session_name, MAX(s.project) AS project, MAX(p.length) AS prompt_length
            FROM requests r
            LEFT JOIN sessions s ON s.session_id = r.session_id
            LEFT JOIN prompts p ON p.prompt_id = r.prompt_id
            WHERE r.prompt_id IS NOT NULL AND r.ts >= ? AND r.ts <= ? AND {flt}
            GROUP BY r.prompt_id
            ORDER BY SUM(r.cost_usd) DESC,
                     SUM(r.input_tokens + r.output_tokens + r.cache_creation_tokens) DESC
            LIMIT ?""", (since, until, account, account, limit))


# ---------------------------------------------------------------------------
# feed health
# ---------------------------------------------------------------------------
def _parse_iso(s):
    try:
        return datetime.fromisoformat(str(s)).timestamp()
    except (TypeError, ValueError):
        return None


def health(store, keyed_accounts, quiet_days=3, update_status=None, visible=None, now=None) -> list:
    """
    Problems worth telling the user about, most serious first.
    keyed_accounts: [{"account", "created"}] for accounts that have their own key.
    """
    now = now or time.time()
    issues = []

    # 1. the status line reports, but per-request telemetry never arrives
    rows = store._q(
        f"""SELECT COALESCE(s.account,'{DEFAULT_ACCOUNT}') AS account, COUNT(*) AS n,
                   MAX(s.last_statusline) AS last
            FROM sessions s
            WHERE s.statusline_seen >= 3 AND s.last_statusline >= ?
              AND s.last_statusline - s.first_seen >= 600
              AND NOT EXISTS (SELECT 1 FROM requests r WHERE r.session_id = s.session_id)
            GROUP BY 1""", (now - 48 * 3600,))
    for r in rows:
        a = r["account"]
        if visible and a != visible:
            continue
        label = "" if a == DEFAULT_ACCOUNT else f"{a}: "
        issues.append({
            "key": f"telemetry:{a}", "level": "warning", "account": a, "since": r["last"],
            "title": f"{label}no per-request token counts",
            "text": f"The status line is reporting for {r['n']} session(s), but Claude Code's "
                    "telemetry isn't arriving, so input and output counts are missing. Re-run the "
                    "setup for this profile (Accounts → Set up another computer), or check that its "
                    "settings.json still has the OTEL_* entries."})

    # 2. accounts with their own key that went quiet, or never reported
    seen = store.last_seen()
    for k in keyed_accounts:
        a = k["account"]
        if visible and a != visible:
            continue
        last = seen.get(a)
        created = _parse_iso(k.get("created"))
        if last is None:
            if created and now - created > 86400:
                issues.append({
                    "key": f"never:{a}", "level": "info", "account": a, "since": created,
                    "title": f"{a} has never sent data",
                    "text": "Its key was created more than a day ago. If the setup command didn't "
                            "run on that computer, make a fresh one under Accounts."})
        elif now - last > quiet_days * 86400:
            days = int((now - last) // 86400)
            issues.append({
                "key": f"quiet:{a}", "level": "info", "account": a, "since": last,
                "title": f"{a} hasn't reported in {days} days",
                "text": "If that's expected, dismiss this. Otherwise check that Claude Code on that "
                        "computer still starts with the connected profile."})

    # 3. updates
    if update_status and not visible:
        lr = update_status.get("last_result") or {}
        if lr and not lr.get("ok") and now - (lr.get("at") or 0) < 14 * 86400:
            issues.append({
                "key": f"update-failed:{lr.get('tag')}", "level": "warning", "since": lr.get("at"),
                "title": f"Update to {lr.get('tag') or 'the new version'} didn't install",
                "text": (lr.get("error") or "") + " The previous version is still running."})
        if update_status.get("check_error"):
            issues.append({
                "key": "update-check", "level": "info", "since": update_status.get("last_check"),
                "title": "Couldn't check for updates",
                "text": update_status["check_error"]})

    order = {"warning": 0, "info": 1}
    return sorted(issues, key=lambda i: (order.get(i["level"], 2), -(i.get("since") or 0)))


# ---------------------------------------------------------------------------
# CSV export
# ---------------------------------------------------------------------------
CSV_COLUMNS = ("time", "account", "session", "project", "model", "input_tokens", "output_tokens",
               "cache_read_tokens", "cache_creation_tokens", "cost_usd", "duration_ms", "source",
               "prompt_id", "request_id")


def export_rows(store, since, until, account=None):
    flt = f"(? IS NULL OR COALESCE(r.account,'{DEFAULT_ACCOUNT}') = ?)"
    rows = store._q(
        f"""SELECT r.ts, COALESCE(r.account,'{DEFAULT_ACCOUNT}') AS account,
                   COALESCE(s.name, r.session_id) AS session, s.project, r.model,
                   r.input_tokens, r.output_tokens, r.cache_read_tokens, r.cache_creation_tokens,
                   r.cost_usd, r.duration_ms, COALESCE(r.agent_name, r.query_source) AS source,
                   r.prompt_id, r.request_id
            FROM requests r LEFT JOIN sessions s ON s.session_id = r.session_id
            WHERE r.ts >= ? AND r.ts <= ? AND {flt}
            ORDER BY r.ts""", (since, until, account, account))
    for r in rows:
        r["time"] = datetime.fromtimestamp(r.pop("ts")).astimezone().isoformat(timespec="seconds")
        yield [r.get(c) for c in CSV_COLUMNS]
