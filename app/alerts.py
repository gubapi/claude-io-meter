"""
Limit alerts for claude-io-meter.

Per account and per window (5-hour, 7-day) the engine raises:
  threshold  usage crossed a configured % (default 80 and 95), once per window
  forecast   at the current pace the 5-hour limit is reached within N minutes,
             before the window resets (once per window)
  reset      a window you were warned about has reset

Alerts are stored (the dashboard lists them) and shown as desktop notifications:
a Windows toast, a macOS notification, or notify-send on Linux.
"""
from __future__ import annotations

import base64
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from xml.sax.saxutils import escape

import insights

DEFAULT_ACCOUNT = "default"
NAMES = {"five_hour": "5-hour", "seven_day": "7-day"}
JITTER = 300  # resets_at values within this many seconds are the same window


def _clock(ts) -> str:
    t = datetime.fromtimestamp(ts)
    h = t.hour % 12 or 12
    return f"{h}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


def _until(ts, now) -> str:
    s = max(0, int(ts - now))
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m = s // 60
    return f"{d}d {h}h" if d else f"{h}h {m}m" if h else f"{m}m"


# ---------------------------------------------------------------------------
# desktop notifications
# ---------------------------------------------------------------------------
class Notifier:
    def __init__(self, click_url=None):
        self.click_url = click_url or (lambda: None)

    @property
    def method(self):
        if os.name == "nt":
            return "windows"
        if sys.platform == "darwin" and shutil.which("osascript"):
            return "macos"
        if shutil.which("notify-send") and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            return "linux"
        return None

    def _windows_script(self, title, message):
        url = self.click_url() or ""
        launch = f' activationType="protocol" launch="{escape(url, {chr(34): "&quot;"})}"' if url else ""
        xml = (f"<toast{launch}><visual><binding template=\"ToastGeneric\">"
               f"<text>{escape(title)}</text><text>{escape(message)}</text>"
               f"</binding></visual></toast>")
        q = lambda s: "'" + s.replace("'", "''") + "'"
        return f"""
$ErrorActionPreference = 'Stop'
try {{
  [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
  [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
  $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
  $xml.LoadXml({q(xml)})
  $app = '{{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}}\\WindowsPowerShell\\v1.0\\powershell.exe'
  [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show(
      (New-Object Windows.UI.Notifications.ToastNotification $xml))
  'toast'
}} catch {{
  # older or locked-down Windows: fall back to a tray balloon
  Add-Type -AssemblyName System.Windows.Forms, System.Drawing
  $n = New-Object System.Windows.Forms.NotifyIcon
  $n.Icon = [System.Drawing.SystemIcons]::Information
  $n.Visible = $true
  $n.ShowBalloonTip(10000, {q(title)}, {q(message)}, 'Info')
  Start-Sleep -Seconds 8
  $n.Dispose()
  'balloon'
}}
"""

    def send(self, title, message, wait=False) -> dict:
        method = self.method
        if not method:
            return {"ok": False, "method": None,
                    "error": "no desktop notifications on this system (alerts still show in the dashboard)"}
        try:
            if method == "windows":
                enc = base64.b64encode(self._windows_script(title, message).encode("utf-16-le")).decode()
                cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                       "-WindowStyle", "Hidden", "-EncodedCommand", enc]
                flags = 0x08000000  # CREATE_NO_WINDOW
            elif method == "macos":
                esc = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')
                cmd = ["osascript", "-e",
                       f'display notification "{esc(message)}" with title "{esc(title)}"']
                flags = 0
            else:
                cmd = ["notify-send", "--app-name=Claude I/O Meter", title, message]
                flags = 0
            if not wait:
                subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 creationflags=flags)
                return {"ok": True, "method": method}
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30, creationflags=flags)
            ok = r.returncode == 0
            out = (r.stdout or "").strip().splitlines()
            return {"ok": ok, "method": (out[-1] if ok and out else method),
                    "error": None if ok else (r.stderr or r.stdout or "").strip()[-300:]}
        except Exception as e:
            return {"ok": False, "method": method, "error": str(e)[:300]}


# ---------------------------------------------------------------------------
# the engine
# ---------------------------------------------------------------------------
class AlertEngine:
    def __init__(self, store, config, notifier=None, log=None):
        self.store = store
        self.config = config
        self.notifier = notifier or Notifier()
        self.log = log or (lambda m: None)
        self._lock = threading.Lock()

    def _cfg(self):
        return self.config.load()["alerts"]

    # ---- storage -----------------------------------------------------------
    def _fired(self, account, window, kind, threshold, resets) -> bool:
        rows = self.store._q(
            """SELECT 1 FROM alerts WHERE account = ? AND window = ? AND kind = ?
                 AND COALESCE(threshold, -1) = COALESCE(?, -1)
                 AND (resets_at IS NULL AND ? IS NULL OR ABS(resets_at - ?) < ?) LIMIT 1""",
            (account, window, kind, threshold, resets, resets or 0, JITTER))
        return bool(rows)

    def _fire(self, account, window, kind, threshold, resets, title, message, now):
        cfg = self._cfg()
        delivered = None
        if cfg["desktop"]:
            res = self.notifier.send(title, message)
            delivered = res.get("method") if res.get("ok") else None
        with self.store.lock:
            self.store.db.execute(
                """INSERT INTO alerts (ts, account, window, kind, threshold, resets_at, title,
                                       message, delivered) VALUES (?,?,?,?,?,?,?,?,?)""",
                (now, account, window, kind, threshold, resets, title, message, delivered))
            self.store.db.commit()
        self.log(f"alert: {title} - {message}")

    def recent(self, limit=20, visible=None) -> list:
        return self.store._q(
            """SELECT id, ts, account, window, kind, threshold, title, message, delivered
               FROM alerts WHERE (? IS NULL OR account = ?) AND COALESCE(delivered, '') != 'folded'
               ORDER BY ts DESC LIMIT ?""",
            (visible, visible, limit))

    # ---- triggers ----------------------------------------------------------
    def on_limits(self, account, sample: dict, now=None) -> None:
        """Call after a rate-limit sample for `account` was stored."""
        cfg = self._cfg()
        if not cfg["enabled"]:
            return
        now = now or time.time()
        account = account or DEFAULT_ACCOUNT
        who = "" if account == DEFAULT_ACCOUNT else f"{account} · "
        with self._lock:
            for window in ("five_hour", "seven_day"):
                pct, resets = sample.get(f"{window}_pct"), sample.get(f"{window}_resets")
                if pct is None or (resets and resets < now):
                    continue
                name = NAMES[window]
                left = f"resets in {_until(resets, now)}" if resets else "reset time unknown"
                crossed = [t for t in cfg[window] if pct >= t]
                if crossed:
                    t = max(crossed)  # jumping 70→97 sends one alert, not two
                    if not self._fired(account, window, "threshold", t, resets):
                        for lower in crossed:  # remember the lower ones too
                            if lower != t and not self._fired(account, window, "threshold", lower, resets):
                                with self.store.lock:
                                    self.store.db.execute(
                                        """INSERT INTO alerts (ts, account, window, kind, threshold,
                                                               resets_at, title, message, delivered)
                                           VALUES (?,?,?,?,?,?,?,?,'folded')""",
                                        (now, account, window, "threshold", lower, resets,
                                         f"{name} limit at {lower}%", "passed on the way up"))
                                    self.store.db.commit()
                        self._fire(account, window, "threshold", t, resets,
                                   f"Claude {name} limit at {pct:.0f}%", f"{who}{left}", now)
                if window == "five_hour" and cfg["forecast"] and pct < 100:
                    fc = insights.forecast(self.store, account, window, now)
                    if fc and fc.get("eta") and fc["before_reset"] \
                            and fc["eta"] - now <= cfg["forecast_minutes"] * 60 \
                            and not self._fired(account, window, "forecast", None, resets):
                        self._fire(account, window, "forecast", None, resets,
                                   f"Claude {name} limit around {_clock(fc['eta'])}",
                                   f"{who}at the current pace you'll reach it in about "
                                   f"{max(1, fc['minutes'])} min, before it resets at {_clock(resets)}.",
                                   now)

    def check_resets(self, now=None) -> None:
        """Run every minute: announce windows that reset after a warning."""
        cfg = self._cfg()
        if not (cfg["enabled"] and cfg["on_reset"]):
            return
        now = now or time.time()
        rows = self.store._q(
            """SELECT account, window, MAX(resets_at) AS resets_at FROM alerts
               WHERE kind IN ('threshold', 'forecast') AND resets_at IS NOT NULL
                 AND resets_at <= ? AND resets_at > ?
               GROUP BY account, window, CAST(resets_at / 600 AS INTEGER)""",
            (now, now - 6 * 3600))
        with self._lock:
            for r in rows:
                a, w, resets = r["account"], r["window"], r["resets_at"]
                if self._fired(a, w, "reset", None, resets):
                    continue
                who = "" if a == DEFAULT_ACCOUNT else f"{a}: "
                self._fire(a, w, "reset", None, resets, f"Claude {NAMES[w]} limit has reset",
                           f"{who}you're back to full capacity.", now)

    def start(self) -> None:
        def loop():
            while True:
                time.sleep(60)
                try:
                    self.check_resets()
                except Exception as e:
                    self.log(f"reset check failed: {e}")
        threading.Thread(target=loop, name="alerts", daemon=True).start()
