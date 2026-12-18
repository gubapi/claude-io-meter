#!/usr/bin/env python3
"""
Connect a Claude Code profile to a claude-io-meter server, or disconnect it.

This one file holds all the profile wiring. The dashboard's "Add account" button
calls it, so do the Windows installer and the one-line connect commands for other
computers. Stdlib only.

    connect.py wire   --server URL --token TOKEN [--account NAME] [--config-dir DIR]
                      [--no-telemetry] [--no-launcher] [--no-mod]
    connect.py unwire (--config-dir DIR | --account NAME | --all)
    connect.py move   --from URL --to URL        # server moved to another port/host
    connect.py refresh                           # add the mod to profiles wired earlier
    connect.py list
    connect.py self-update [--version X]         # computer connected to another server:
                                                 # get that version from GitHub, verified
    connect.py updates (auto | manual | show)    # ...on its own when the server moves on,
                                                 # or only when you run self-update

What "wire" changes in <config-dir>/settings.json (backed up first, once, as
settings.json.before-io-meter):
  statusLine   -> this folder's statusline.py, reading data/clients/<account>.json
  env          -> OpenTelemetry log export to <server>/v1/logs, unless the profile
                  already exports telemetry elsewhere (left alone, with a warning)
  extraKnownMarketplaces, enabledPlugins
               -> the io-meter mod in this folder's mod/, which reports plan limits
                  from the desktop app's Code tab, VS Code and `claude -p`, where no
                  status line runs. If the `claude` command is installed it also runs
                  `claude plugin install`, so the mod is on from the next session;
                  otherwise Claude Code picks it up on its own after a session starts.
Plus, for a named account in a non-default config folder, a `claude-<account>`
command that starts Claude Code with that profile.

Everything it changes is recorded in data/profiles.json, so "unwire" can put the
previous status line and env values back. The Windows uninstaller reads the
same file.

Code never comes from the server. On a computer connected to someone else's server,
the server only says which version it runs; the status line then starts
`connect.py self-update` in a separate process (unless updates are set to manual),
which downloads that release's app.zip from GitHub, verifies it like the server's
own updater does (verify.py), and swaps in the client files, keeping the previous
ones in app.previous-client.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
IS_WIN = os.name == "nt"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
OTEL_CONFLICT_KEYS = ("OTEL_LOGS_EXPORTER", "OTEL_EXPORTER_OTLP_ENDPOINT",
                      "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT")
MOD_MARKET = "claude-io-meter"
MOD_ID = "io-meter@" + MOD_MARKET
MOD_FILES = ("mod/.claude-plugin/marketplace.json", "mod/io-meter/.claude-plugin/plugin.json",
             "mod/io-meter/hooks/hooks.json", "mod/io-meter/hooks/register.js")
# what a computer connected to another server runs (VERSION goes last when swapping)
CLIENT_FILES = ("statusline.py", "connect.py", "verify.py", *MOD_FILES, "VERSION")
WIN_SCRIPTS = ("install.ps1", "uninstall.ps1")  # next to app/ in a Windows install


class ConnectError(Exception):
    pass


# ---------------------------------------------------------------------------
# locations
# ---------------------------------------------------------------------------
def default_data_dir() -> Path:
    # inside an install (…/claude-io-meter/app/connect.py) data sits next to app/
    if HERE.name == "app":
        return HERE.parent / "data"
    if IS_WIN:
        return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Programs" / "claude-io-meter" / "data"
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "claude-io-meter" / "data"


def default_config_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))


def expand(p) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(str(p)))).resolve()


def bin_dir(data_dir: Path) -> Path:
    if IS_WIN:
        return data_dir.parent / "bin"
    return Path.home() / ".local" / "bin"


def safe_key(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", name or "default")


# ---------------------------------------------------------------------------
# json helpers
# ---------------------------------------------------------------------------
def read_json(path: Path, default=None):
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return default
    if not raw.strip():
        return default
    return json.loads(raw)


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def load_profiles(data_dir: Path) -> list:
    data = read_json(data_dir / "profiles.json", [])
    if isinstance(data, dict):  # PowerShell writes a lone object for a 1-item list
        data = [data]
    return [p for p in data if isinstance(p, dict)]


def save_profiles(data_dir: Path, profiles: list) -> None:
    write_json(data_dir / "profiles.json", profiles)


def same_dir(a, b) -> bool:
    try:
        return os.path.normcase(str(expand(a))) == os.path.normcase(str(expand(b)))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# status line command
# ---------------------------------------------------------------------------
def console_python(exe: str) -> str:
    """The status line needs stdout: swap pythonw.exe for python.exe."""
    p = Path(exe)
    if p.name.lower() == "pythonw.exe" and (p.parent / "python.exe").exists():
        return str(p.parent / "python.exe")
    return exe


def _win_short(path: str) -> str:
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(32768)
        n = ctypes.windll.kernel32.GetShortPathNameW(path, buf, len(buf))
        return buf.value if 0 < n < len(buf) else path
    except Exception:
        return path


def status_command(python: str, statusline: Path, client: Path) -> tuple[str, list]:
    """Build the statusLine command. Returns (command, warnings)."""
    warnings = []
    if IS_WIN:
        # Claude Code runs this through Git Bash or PowerShell; both take an
        # unquoted first word, so give the exe a path without spaces if we can.
        exe = python.replace("\\", "/")
        if " " in exe:
            short = _win_short(python).replace("\\", "/")
            if " " not in short:
                exe = short
            else:
                exe = f'"{exe}"'
                warnings.append("python path has spaces and 8.3 names are off; "
                                "the status line will need Git Bash")
        sl = str(statusline).replace("\\", "/")
        cl = str(client).replace("\\", "/")
        return f'{exe} "{sl}" --config "{cl}"', warnings
    return f"{shlex.quote(python)} {shlex.quote(str(statusline))} --config {shlex.quote(str(client))}", warnings


def is_ours(cmd) -> bool:
    """True for a statusLine command this tool wrote."""
    if not isinstance(cmd, str) or "statusline.py" not in cmd:
        return False
    c = cmd.replace("\\", "/").lower()
    return "claude-io-meter" in c or ("--config" in c and "/clients/" in c)


# ---------------------------------------------------------------------------
# launcher: claude-<account>
# ---------------------------------------------------------------------------
def _win_path_entries():
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0,
                        winreg.KEY_READ | winreg.KEY_WRITE) as k:
        try:
            value, kind = winreg.QueryValueEx(k, "Path")
        except FileNotFoundError:
            value, kind = "", winreg.REG_EXPAND_SZ
    return value, kind


def _win_set_path(value, kind):
    import ctypes
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_WRITE) as k:
        winreg.SetValueEx(k, "Path", 0, kind, value)
    res = ctypes.c_ulong()
    ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000,
                                             ctypes.byref(res))


def ensure_on_path(d: Path) -> bool:
    """Make sure d is on the user's PATH. Returns True if it already was."""
    if IS_WIN:
        value, kind = _win_path_entries()
        parts = [p for p in value.split(";") if p]
        if any(os.path.normcase(p.rstrip("\\")) == os.path.normcase(str(d)) for p in parts):
            return True
        _win_set_path(";".join(parts + [str(d)]), kind)
        return False
    return str(d) in os.environ.get("PATH", "").split(os.pathsep)


def remove_from_path(d: Path) -> None:
    if not IS_WIN:
        return
    try:
        value, kind = _win_path_entries()
        parts = [p for p in value.split(";") if p]
        keep = [p for p in parts if os.path.normcase(p.rstrip("\\")) != os.path.normcase(str(d))]
        if keep != parts:
            _win_set_path(";".join(keep), kind)
    except Exception:
        pass


def write_launcher(name: str, config_dir: Path, data_dir: Path) -> tuple[Path, bool]:
    d = bin_dir(data_dir)
    d.mkdir(parents=True, exist_ok=True)
    if IS_WIN:
        path = d / f"claude-{name}.cmd"
        path.write_text(f'@echo off\r\nset "CLAUDE_CONFIG_DIR={config_dir}"\r\nclaude %*\r\n',
                        encoding="utf-8")
    else:
        path = d / f"claude-{name}"
        path.write_text(f'#!/bin/sh\n# created by claude-io-meter\n'
                        f'CLAUDE_CONFIG_DIR={shlex.quote(str(config_dir))} exec claude "$@"\n',
                        encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    on_path = ensure_on_path(d)
    return path, on_path


# ---------------------------------------------------------------------------
# the io-meter mod (limits from the desktop app, VS Code and claude -p)
# ---------------------------------------------------------------------------
def mod_dir() -> Path:
    return HERE / "mod"


def ensure_mod(server: str | None = None) -> Path:
    """
    The mod's folder next to this script. It comes with the installed (verified) files
    and is never completed from a server or anywhere else.
    """
    missing = [f for f in MOD_FILES if not (HERE / f).is_file()]
    if missing:
        raise ConnectError(f"this install has no {missing[0]}; run the setup again to get the mod")
    return mod_dir()


def find_claude() -> str | None:
    """The `claude` command-line tool, if it's installed. Desktop-only setups have none."""
    forced = os.environ.get("IOMETER_CLAUDE")  # a path, or "none" to never run it
    if forced is not None:
        return forced if forced.lower() != "none" and Path(forced).is_file() else None
    found = shutil.which("claude")
    if found:
        return found
    home = Path.home()
    for c in ([home / ".local/bin/claude.exe", Path(os.environ.get("APPDATA", home)) / "npm/claude.cmd"]
              if IS_WIN else [home / ".local/bin/claude", home / ".claude/local/claude",
                              Path("/opt/homebrew/bin/claude"), Path("/usr/local/bin/claude")]):
        if c.is_file():
            return str(c)
    return None


def run_claude(cli: str, args: list, config_dir: Path, timeout=90) -> tuple[bool, str]:
    env = dict(os.environ)
    if same_dir(config_dir, Path.home() / ".claude"):
        env.pop("CLAUDE_CONFIG_DIR", None)
    else:
        env["CLAUDE_CONFIG_DIR"] = str(config_dir)
    try:
        r = subprocess.run([cli, *args], env=env, stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=timeout,
                           creationflags=0x08000000 if IS_WIN else 0)  # CREATE_NO_WINDOW
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    out = (r.stdout or "") + (r.stderr or "")
    return r.returncode == 0, out.strip().splitlines()[-1] if out.strip() else ""


def enable_mod(settings: dict, record: dict, prev: dict | None) -> None:
    """Declare the mod's folder as a marketplace and turn the plugin on, in settings.json."""
    path = str(mod_dir())
    old = (prev or {}).get("mod") or {}
    record["mod"] = {
        "marketplacePath": path,
        "hadMarketplaces": old.get("hadMarketplaces", isinstance(settings.get("extraKnownMarketplaces"), dict)),
        "hadEnabledPlugins": old.get("hadEnabledPlugins", isinstance(settings.get("enabledPlugins"), dict)),
        "installed": bool(old.get("installed")),
    }
    mk = settings.get("extraKnownMarketplaces")
    if not isinstance(mk, dict):
        mk = settings["extraKnownMarketplaces"] = {}
    mk[MOD_MARKET] = {"source": {"source": "directory", "path": path}}
    ep = settings.get("enabledPlugins")
    if not isinstance(ep, dict):
        ep = settings["enabledPlugins"] = {}
    ep[MOD_ID] = True


def install_mod(config_dir: Path, record: dict) -> str:
    """Register it now with the claude CLI when there is one. Returns 'installed' or 'next-session'."""
    cli = find_claude()
    if not cli:
        return "next-session"
    ok, _ = run_claude(cli, ["plugin", "marketplace", "add", str(mod_dir())], config_dir)
    if ok:
        ok, _ = run_claude(cli, ["plugin", "install", MOD_ID], config_dir)
    if ok:
        record["mod"]["installed"] = True
        return "installed"
    return "next-session"


def disable_mod(settings: dict, mod: dict) -> bool:
    changed = False
    mk = settings.get("extraKnownMarketplaces")
    if isinstance(mk, dict) and MOD_MARKET in mk:
        src = (mk[MOD_MARKET] or {}).get("source") or {}
        if not src.get("path") or same_dir(src.get("path"), mod.get("marketplacePath") or mod_dir()):
            del mk[MOD_MARKET]
            changed = True
        if not mk and not mod.get("hadMarketplaces"):
            settings.pop("extraKnownMarketplaces", None)
    ep = settings.get("enabledPlugins")
    if isinstance(ep, dict) and MOD_ID in ep:
        del ep[MOD_ID]
        changed = True
        if not ep and not mod.get("hadEnabledPlugins"):
            settings.pop("enabledPlugins", None)
    return changed


# ---------------------------------------------------------------------------
# wire / unwire
# ---------------------------------------------------------------------------
def undo_env(env: dict, env_set: dict, env_previous: dict, keys=None) -> bool:
    """
    Take back the env entries this tool wrote (env_set: key -> value it wrote last).
    Only an entry still holding that value is touched: it gets its original value back
    (env_previous, which can be an empty string) or goes away if it was new. An entry
    someone changed or removed since is theirs now and stays as it is.
    Returns True if anything changed.
    """
    changed = False
    for k, v in list((env_set or {}).items()):
        if keys is not None and k not in keys:
            continue
        if k in env and env[k] == v:
            if k in (env_previous or {}):
                env[k] = env_previous[k]
            else:
                del env[k]
            changed = True
    return changed


def wire(server: str, token: str, account: str | None = None, config_dir=None,
         data_dir=None, python: str | None = None, statusline=None,
         telemetry: bool = True, launcher: bool | None = None, mod: bool = True) -> dict:
    server = server.rstrip("/")
    if account and not NAME_RE.match(account):
        raise ConnectError("account names use letters, digits, '.', '_' or '-' (max 40)")
    data_dir = expand(data_dir) if data_dir else default_data_dir()
    config_dir = expand(config_dir) if config_dir else expand(default_config_dir())
    python = console_python(python or sys.executable)
    statusline = expand(statusline) if statusline else HERE / "statusline.py"
    if not statusline.exists():
        raise ConnectError(f"status line script not found: {statusline}")
    if config_dir.exists() and not config_dir.is_dir():
        raise ConnectError(f"{config_dir} is a file, not a folder")
    config_dir.mkdir(parents=True, exist_ok=True)
    settings_path = config_dir / "settings.json"

    try:
        settings = read_json(settings_path, {})
    except ValueError as e:
        raise ConnectError(f"{settings_path} isn't valid JSON ({e}); fix it and try again")
    if not isinstance(settings, dict):
        raise ConnectError(f"{settings_path} doesn't hold a JSON object")
    backup = settings_path.with_name("settings.json.before-io-meter")
    if settings_path.exists() and not backup.exists():
        backup.write_bytes(settings_path.read_bytes())

    profiles = load_profiles(data_dir)
    prev = next((p for p in profiles if same_dir(p.get("claudeDir", ""), config_dir)), None)
    record = {
        "claudeDir": str(config_dir), "settingsPath": str(settings_path), "account": account,
        "client": None, "envSet": {}, "envPrevious": {}, "statusLineCommand": None,
        "previousStatusLine": None, "hadEnv": False, "launcher": None,
        "server": server, "wiredAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    if prev:
        record["previousStatusLine"] = prev.get("previousStatusLine")
        record["envPrevious"] = prev.get("envPrevious") or {}
        record["hadEnv"] = bool(prev.get("hadEnv"))
    warnings = []

    # client config the status line reads
    client = data_dir / "clients" / f"{safe_key(account)}.json"
    write_json(client, {"url": server, **({"token": token} if token else {}),
                        **({"account": account} if account else {})})
    record["client"] = str(client)

    # status line
    cmd, w = status_command(python, statusline, client)
    warnings += w
    current = settings.get("statusLine")
    if current and not is_ours((current or {}).get("command")) and not prev:
        record["previousStatusLine"] = current
        warnings.append("replaced an existing status line (it comes back on disconnect)")
    settings["statusLine"] = {"type": "command", "command": cmd}
    record["statusLineCommand"] = cmd

    # telemetry
    env = settings.get("env")
    if not prev:
        record["hadEnv"] = isinstance(env, dict)
    if not isinstance(env, dict):
        env = {}
        settings["env"] = env
    telemetry_on = False
    prev_set = (prev or {}).get("envSet") or {}
    prev_previous = (prev or {}).get("envPrevious") or {}
    if not telemetry:
        # turned off: take back what an earlier wire wrote, keep everything else
        undo_env(env, prev_set, prev_previous)
        record["envPrevious"] = {}
    else:
        conflict = []
        for k in OTEL_CONFLICT_KEYS:
            v = env.get(k)
            if not v or prev_set.get(k) == v:
                continue
            if k == "OTEL_LOGS_EXPORTER" and v == "otlp" and not env.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
                continue
            conflict.append(k)
        if conflict:
            warnings.append("this profile already exports telemetry elsewhere ("
                            + ", ".join(conflict) + "); left it alone, so only the "
                            "status line feeds the meter")
            # keep track of our entries that are still in place, so disconnecting
            # can still take them back
            for k, v in prev_set.items():
                if env.get(k) == v:
                    record["envSet"][k] = v
        else:
            want = {
                "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
                "OTEL_LOGS_EXPORTER": "otlp",
                "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "http/json",
                "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": f"{server}/v1/logs",
                "OTEL_EXPORTER_OTLP_LOGS_HEADERS": f"Authorization=Bearer {token}",
                "OTEL_LOGS_EXPORT_INTERVAL": "5000",
            }
            if not token:
                del want["OTEL_EXPORTER_OTLP_LOGS_HEADERS"]
            # an entry an earlier wire wrote that this one doesn't (the key went away)
            undo_env(env, prev_set, prev_previous, keys=set(prev_set) - set(want))
            for k in set(prev_set) - set(want):
                record["envPrevious"].pop(k, None)
            for k, v in want.items():
                old = env.get(k)
                # remember the user's own value, even one equal to ours, so that
                # disconnecting puts it back instead of deleting it
                if old is not None and prev_set.get(k) != old and k not in record["envPrevious"]:
                    record["envPrevious"][k] = old
                env[k] = v
                record["envSet"][k] = v
            telemetry_on = True
    if not env and not record["hadEnv"]:
        settings.pop("env", None)

    # the mod, for the desktop app, VS Code and claude -p
    mod_state = None
    if mod:
        try:
            ensure_mod(server)
            enable_mod(settings, record, prev)
            mod_state = "on"
        except Exception as e:
            warnings.append(f"skipped the desktop app / VS Code mod ({e})")
    else:
        record["modOptOut"] = True
        if prev and prev.get("mod"):
            disable_mod(settings, prev["mod"])

    try:
        write_json(settings_path, settings)
    except OSError as e:  # the earlier record stays as it was
        raise ConnectError(f"couldn't write {settings_path}: {e.strerror or e}")
    if mod_state:
        mod_state = install_mod(config_dir, record)

    # launcher
    launch = None
    if launcher is None:
        launcher = bool(account) and not same_dir(config_dir, Path.home() / ".claude")
    if launcher and account:
        path, on_path = write_launcher(account, config_dir, data_dir)
        record["launcher"] = str(path)
        launch = {"command": path.stem if IS_WIN else path.name, "path": str(path),
                  "on_path": on_path}
        if not on_path and not IS_WIN:  # on Windows a new terminal picks up the PATH change
            warnings.append(f"add {path.parent} to your PATH to use {path.name}")
    elif prev and prev.get("launcher") and (not launcher):
        _remove_launcher(prev["launcher"], data_dir)

    profiles = [p for p in profiles if not same_dir(p.get("claudeDir", ""), config_dir)] + [record]
    save_profiles(data_dir, profiles)
    return {"ok": True, "account": account, "configDir": str(config_dir),
            "settingsPath": str(settings_path), "telemetry": telemetry_on,
            "launcher": launch, "mod": mod_state, "warnings": warnings}


def _remove_launcher(path, data_dir: Path) -> None:
    try:
        p = Path(path)
        p.unlink(missing_ok=True)
        d = p.parent
        if IS_WIN and d == bin_dir(data_dir) and d.exists() and not any(d.iterdir()):
            d.rmdir()
            remove_from_path(d)
    except Exception:
        pass


def unwire_record(rec: dict, data_dir: Path) -> list:
    """Undo one profile. Returns notes."""
    notes = []
    path = Path(rec.get("settingsPath") or "")
    mod = rec.get("mod")
    if mod and mod.get("installed"):
        cli = find_claude()
        if cli:  # it edits settings.json too, so before we read it
            cfg = Path(rec.get("claudeDir") or path.parent)
            run_claude(cli, ["plugin", "uninstall", MOD_ID], cfg)
            run_claude(cli, ["plugin", "marketplace", "remove", MOD_MARKET], cfg)
    if path.is_file():
        try:
            settings = read_json(path, {})
            changed = bool(mod) and disable_mod(settings, mod)
            sl = settings.get("statusLine")
            cmd = sl.get("command") if isinstance(sl, dict) else None
            if cmd and (cmd == rec.get("statusLineCommand") or is_ours(cmd)):
                if rec.get("previousStatusLine"):
                    settings["statusLine"] = rec["previousStatusLine"]
                else:
                    settings.pop("statusLine", None)
                changed = True
            env = settings.get("env")
            if isinstance(env, dict):
                if undo_env(env, rec.get("envSet") or {}, rec.get("envPrevious") or {}):
                    changed = True
                if not env and not rec.get("hadEnv"):
                    settings.pop("env", None)
                    changed = True
            if changed:
                write_json(path, settings)
                notes.append(f"cleaned {path}")
        except ValueError:
            notes.append(f"skipped {path} (not valid JSON)")
    if rec.get("launcher"):
        _remove_launcher(rec["launcher"], data_dir)
    if rec.get("client"):
        Path(rec["client"]).unlink(missing_ok=True)
    return notes


def unwire(config_dir=None, account=None, all_profiles=False, data_dir=None) -> dict:
    data_dir = expand(data_dir) if data_dir else default_data_dir()
    profiles = load_profiles(data_dir)
    if all_profiles:
        hit = profiles
    elif account:
        hit = [p for p in profiles if p.get("account") == account]
    else:
        target = expand(config_dir) if config_dir else expand(default_config_dir())
        hit = [p for p in profiles if same_dir(p.get("claudeDir", ""), target)]
    notes = []
    for rec in hit:
        notes += unwire_record(rec, data_dir)
    save_profiles(data_dir, [p for p in profiles if p not in hit])
    if all_profiles and IS_WIN:
        remove_from_path(bin_dir(data_dir))
    return {"ok": True, "removed": [p.get("claudeDir") for p in hit], "notes": notes}


def refresh(data_dir=None) -> dict:
    """
    Bring profiles that an older version wired up to date: add the mod where it's
    missing (unless it was turned off with --no-mod). Safe to run any number of times.
    """
    data_dir = expand(data_dir) if data_dir else default_data_dir()
    profiles = load_profiles(data_dir)
    updated, notes = [], []
    for rec in profiles:
        if rec.get("mod") or rec.get("modOptOut"):
            continue
        path = Path(rec.get("settingsPath") or "")
        try:
            settings = read_json(path, None) if path.is_file() else None
            sl = settings.get("statusLine") if isinstance(settings, dict) else None
            if not (isinstance(sl, dict) and is_ours(sl.get("command"))):
                continue  # not ours any more: leave it be
            ensure_mod(rec.get("server") or "")
            enable_mod(settings, rec, None)
            write_json(path, settings)
            install_mod(Path(rec.get("claudeDir") or path.parent), rec)
            updated.append(rec.get("claudeDir"))
        except Exception as e:
            notes.append(f"{rec.get('claudeDir')}: {e}")
    save_profiles(data_dir, profiles)
    return {"ok": True, "updated": updated, "notes": notes}


def rekey(data_dir=None, new_key=None) -> dict:
    """
    Swap the key profiles send with: new_key(old_key, account) returns the key to use
    instead, or None to leave that profile alone. Updates the client config the status
    line and the mod read, and the telemetry header when it's still the one we wrote.
    Settings the user changed by hand stay as they are.
    """
    data_dir = expand(data_dir) if data_dir else default_data_dir()
    profiles = load_profiles(data_dir)
    changed, notes = [], []
    for rec in profiles:
        client = Path(rec.get("client") or "")
        try:
            cfg = read_json(client, None) if client.is_file() else None
            old = cfg.get("token") if isinstance(cfg, dict) else None
            new = new_key(old, rec.get("account")) if old else None
            if not new or new == old:
                continue
            path = Path(rec.get("settingsPath") or "")
            settings = read_json(path, None) if path.is_file() else None
            env = settings.get("env") if isinstance(settings, dict) else None
            header = "OTEL_EXPORTER_OTLP_LOGS_HEADERS"
            ours = f"Authorization=Bearer {old}"
            if isinstance(env, dict) and env.get(header) == ours \
                    and (rec.get("envSet") or {}).get(header) == ours:
                env[header] = f"Authorization=Bearer {new}"
                write_json(path, settings)
                rec["envSet"][header] = env[header]
            cfg["token"] = new
            write_json(client, cfg)
            changed.append(rec.get("claudeDir"))
        except Exception as e:  # one broken profile doesn't stop the others
            notes.append(f"{rec.get('claudeDir')}: {getattr(e, 'strerror', None) or type(e).__name__}")
    if changed:
        save_profiles(data_dir, profiles)
    return {"ok": True, "changed": changed, "notes": notes}


def move(old: str, new: str, data_dir=None) -> dict:
    """Point every profile that used `old` server URL at `new`."""
    old, new = old.rstrip("/"), new.rstrip("/")
    data_dir = expand(data_dir) if data_dir else default_data_dir()
    profiles = load_profiles(data_dir)
    moved = []
    for rec in profiles:
        if (rec.get("server") or "").rstrip("/") not in (old, ""):
            continue
        client = Path(rec.get("client") or "")
        c = read_json(client, None) if client.name else None
        if not c or c.get("url", "").rstrip("/") != old:
            continue
        c["url"] = new
        write_json(client, c)
        path = Path(rec.get("settingsPath") or "")
        try:
            settings = read_json(path, {})
            env = settings.get("env") or {}
            if env.get("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT") == f"{old}/v1/logs":
                env["OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"] = f"{new}/v1/logs"
                rec.setdefault("envSet", {})["OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"] = f"{new}/v1/logs"
                write_json(path, settings)
        except (OSError, ValueError):
            pass
        rec["server"] = new
        moved.append(rec.get("claudeDir"))
    save_profiles(data_dir, profiles)
    return {"ok": True, "moved": moved}


# ---------------------------------------------------------------------------
# client updates (a computer connected to another server)
# ---------------------------------------------------------------------------
def _ver(v) -> tuple:
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)", str(v or "").strip())
    return tuple(int(x) for x in m.groups()) if m else ()


def _api() -> str:
    return (os.environ.get("IOMETER_UPDATE_API") or "https://api.github.com").rstrip("/")


def _repo() -> str:
    return os.environ.get("IOMETER_REPO") or "gubapi/claude-io-meter"


def _verify_mod():
    if "verify" in sys.modules:  # the setup script loads it before this module
        return sys.modules["verify"]
    sys.path.insert(0, str(HERE))
    try:
        import verify
    except ImportError:
        raise ConnectError("this install has no verify.py; run the setup again")
    return verify


def _get(url, accept="application/vnd.github+json", timeout=60):
    if not _verify_mod().safe_url(url):
        raise ConnectError("refusing a download that isn't over HTTPS")
    req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "claude-io-meter-client"})
    handlers = []
    if re.match(r"^http://(127\.0\.0\.1|localhost)[:/]", url):
        handlers.append(urllib.request.ProxyHandler({}))
    try:
        with urllib.request.build_opener(*handlers).open(req, timeout=timeout) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return 404, e.headers, b""
        raise


def client_prefs(data_dir) -> dict:
    p = read_json(Path(data_dir) / "client-updates.json", {}) or {}
    return {"updates": p.get("updates") if p.get("updates") in ("auto", "manual") else "auto",
            "verify": p.get("verify") if p.get("verify") in ("auto", "strict") else "auto"}


def set_client_prefs(data_dir, updates=None, verify=None) -> dict:
    prefs = client_prefs(data_dir)
    if updates:
        if updates not in ("auto", "manual"):
            raise ConnectError("updates must be auto or manual")
        prefs["updates"] = updates
    if verify:
        if verify not in ("auto", "strict"):
            raise ConnectError("verify must be auto or strict")
        prefs["verify"] = verify
    write_json(Path(data_dir) / "client-updates.json", prefs)
    return prefs


def install_client(app_dir, tag=None, fallback_latest=False, policy="auto", gh=False) -> dict:
    """
    Put a release's client files (CLIENT_FILES) in app_dir, from GitHub, verified before
    anything is unpacked. All or nothing: the previous files go to app.previous-client
    and come back if the swap fails.
    """
    verify = _verify_mod()
    app_dir = Path(app_dir)
    try:
        status, _, body = _get(f"{_api()}/repos/{_repo()}/releases/" + (f"tags/{tag}" if tag else "latest"))
        if status == 404 and tag and fallback_latest:
            status, _, body = _get(f"{_api()}/repos/{_repo()}/releases/latest")
    except (OSError, urllib.error.URLError) as e:
        raise ConnectError(f"couldn't reach GitHub ({getattr(e, 'reason', None) or type(e).__name__}); nothing changed")
    if status != 200 or not body:
        raise ConnectError(f"no release {tag or ''} on GitHub; nothing changed".replace("  ", " "))
    rel = json.loads(body)
    tag = rel.get("tag_name") or tag
    asset = next((a for a in rel.get("assets") or [] if a.get("name") == "app.zip"), None)
    if not asset:
        raise ConnectError(f"release {tag} has no app.zip package to verify; nothing changed")
    status, _, blob = _get(asset.get("browser_download_url") or "", "application/octet-stream", 180)
    if status != 200 or not blob:
        raise ConnectError(f"couldn't download {tag}; nothing changed")
    try:
        evidence = verify.verify_asset(blob, asset, _repo(), tag, _api(), _get, policy, gh=gh)
    except verify.VerifyError as e:
        raise ConnectError(f"{tag} failed verification ({e}); nothing changed")

    import io
    import zipfile
    files = {}
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        names = z.namelist()
        tops = {n.split("/", 1)[0] for n in names}
        if len(tops) != 1:
            raise ConnectError("unexpected package layout; nothing changed")
        top = tops.pop()
        for f in CLIENT_FILES:
            try:
                files[f] = z.read(f"{top}/app/{f}")
            except KeyError:
                raise ConnectError(f"the package has no {f}; nothing changed")
        for f in WIN_SCRIPTS:
            if f"{top}/install/{f}" in names:
                files["../" + f] = z.read(f"{top}/install/{f}")
    if _ver(files["VERSION"].decode()) != _ver(tag):
        raise ConnectError(f"release {tag} contains VERSION {files['VERSION'].decode().strip()}; nothing changed")
    for f, data in files.items():
        if f.endswith(".py"):
            try:
                compile(data.decode("utf-8"), f, "exec")
            except SyntaxError as e:
                raise ConnectError(f"{f} in {tag} doesn't compile ({e.msg}); nothing changed")

    root = app_dir.parent
    stage = root / f".client-update-{os.getpid()}"
    backup = root / "app.previous-client"
    shutil.rmtree(stage, ignore_errors=True)
    try:
        for f, data in files.items():
            if f.startswith("../") and not (root / f[3:]).exists():
                continue  # only where a Windows install keeps them
            target = stage / f.replace("../", "_up/")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        (stage / "RELEASE.json").write_text(json.dumps({**evidence, "by": "client",
                                                        "checked_at": time.time()}, indent=2),
                                            encoding="utf-8")
        old = ""
        try:
            old = (app_dir / "VERSION").read_text(encoding="utf-8").strip()
        except OSError:
            pass
        if (app_dir / "connect.py").exists():  # keep a way back
            shutil.rmtree(backup, ignore_errors=True)
            for f in (*CLIENT_FILES, "RELEASE.json"):
                if (app_dir / f).is_file():
                    (backup / f).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(app_dir / f, backup / f)
        done = []
        try:
            for f in (*[x for x in files if x != "VERSION"], "RELEASE.json", "VERSION"):
                src = stage / f.replace("../", "_up/")
                if not src.exists():
                    continue
                dest = (root / f[3:]) if f.startswith("../") else (app_dir / f)
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.replace(src, dest)
                done.append(f)
        except OSError as e:  # put back what was swapped
            for f in done:
                if f.startswith("../"):
                    continue
                prev = backup / f
                if prev.is_file():
                    shutil.copy2(prev, app_dir / f)
                else:
                    (app_dir / f).unlink(missing_ok=True)
            raise ConnectError(f"couldn't replace the client files ({e.strerror or e}); the previous ones are back")
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    return {"ok": True, "changed": True, "version": tag.lstrip("vV"), "previous": old or None,
            "evidence": evidence}


def self_update(data_dir=None, version=None, force=False) -> dict:
    """Bring this computer's client to `version` (the server's) from GitHub, verified."""
    data_dir = expand(data_dir) if data_dir else default_data_dir()
    if (HERE / "server.py").exists():
        raise ConnectError("this computer runs the server, which updates itself (dashboard: Updates)")
    if (HERE.parent / ".git").exists():
        raise ConnectError("this is a git checkout: update it with git pull")
    try:
        local = (HERE / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        local = ""
    if version and _ver(version) and _ver(local) and _ver(version) <= _ver(local) and not force:
        return {"ok": True, "changed": False, "version": local}
    data_dir.mkdir(parents=True, exist_ok=True)
    lock = data_dir / "client-update.lock"
    try:
        fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError:
        if time.time() - lock.stat().st_mtime < 600:
            return {"ok": True, "changed": False, "version": local, "note": "another update is running"}
        lock.touch()
    state_path = data_dir / "client-update.json"
    try:
        tag = f"v{str(version).lstrip('vV')}" if version else None
        res = install_client(HERE, tag, policy=client_prefs(data_dir)["verify"])
        state = {**(read_json(state_path, {}) or {}), "installed": res["version"], "at": time.time(),
                 "ok": True, "error": None}
        write_json(state_path, state)
        # the profile step (the mod for profiles wired before it existed) runs the new code
        subprocess.run([sys.executable, str(HERE / "connect.py"), "--data-dir", str(data_dir), "refresh"],
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=300,
                       creationflags=0x08000000 if IS_WIN else 0)
        return res
    except ConnectError as e:
        write_json(state_path, {**(read_json(state_path, {}) or {}), "at": time.time(), "ok": False,
                                "error": str(e)[:300]})
        raise
    finally:
        lock.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="Connect a Claude Code profile to claude-io-meter")
    ap.add_argument("--data-dir")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    sub = ap.add_subparsers(dest="cmd", required=True)

    w = sub.add_parser("wire")
    w.add_argument("--server", required=True)
    w.add_argument("--token", default="", help="account or admin key (leave out for a server without keys)")
    w.add_argument("--account")
    w.add_argument("--config-dir")
    w.add_argument("--python")
    w.add_argument("--no-telemetry", action="store_true")
    w.add_argument("--no-mod", action="store_true",
                   help="skip the mod that reports limits from the desktop app and VS Code")
    g = w.add_mutually_exclusive_group()
    g.add_argument("--launcher", dest="launcher", action="store_true", default=None)
    g.add_argument("--no-launcher", dest="launcher", action="store_false")

    u = sub.add_parser("unwire")
    x = u.add_mutually_exclusive_group()
    x.add_argument("--config-dir")
    x.add_argument("--account")
    x.add_argument("--all", action="store_true")

    m = sub.add_parser("move")
    m.add_argument("--from", dest="old", required=True)
    m.add_argument("--to", dest="new", required=True)

    sub.add_parser("list")
    sub.add_parser("refresh", help="add what newer versions wire (the mod) to profiles wired earlier")
    su = sub.add_parser("self-update", help="get a release's client files from GitHub, verified")
    su.add_argument("--version", help="the version to install (default: the latest release)")
    su.add_argument("--force", action="store_true")
    up = sub.add_parser("updates", help="how this computer follows its server's version")
    up.add_argument("mode", choices=("auto", "manual", "show"))
    up.add_argument("--verify", choices=("auto", "strict"))
    args = ap.parse_args(argv)

    try:
        if args.cmd == "wire":
            res = wire(args.server, args.token, args.account, args.config_dir, args.data_dir,
                       args.python, telemetry=not args.no_telemetry, launcher=args.launcher,
                       mod=not args.no_mod)
        elif args.cmd == "unwire":
            res = unwire(args.config_dir, args.account, args.all, args.data_dir)
        elif args.cmd == "move":
            res = move(args.old, args.new, args.data_dir)
        elif args.cmd == "refresh":
            res = refresh(args.data_dir)
        elif args.cmd == "self-update":
            res = self_update(args.data_dir, args.version, args.force)
        elif args.cmd == "updates":
            d = expand(args.data_dir) if args.data_dir else default_data_dir()
            res = {"ok": True, **(client_prefs(d) if args.mode == "show" and not args.verify
                                  else set_client_prefs(d, None if args.mode == "show" else args.mode,
                                                        args.verify))}
        else:
            dd = expand(args.data_dir) if args.data_dir else default_data_dir()
            res = {"ok": True, "profiles": load_profiles(dd)}
    except ConnectError as e:
        if args.json:
            print(json.dumps({"ok": False, "error": str(e)}))
        else:
            print(f"error: {e}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(res, indent=2))
    elif args.cmd == "wire":
        who = f" as '{res['account']}'" if res["account"] else ""
        print(f"Connected {res['configDir']}{who}.")
        print("  status line: on")
        print(f"  per-request token counts: {'on' if res['telemetry'] else 'off'}")
        print("  limits from the desktop app and VS Code: " + {
            "installed": "on", "next-session": "on after the next Claude Code session starts",
        }.get(res.get("mod"), "off"))
        if res["launcher"]:
            fresh = "open a new terminal, then " if not res["launcher"]["on_path"] else ""
            print(f"  start it with: {fresh}{res['launcher']['command']}   (first time: /login with that account)")
        for wmsg in res["warnings"]:
            print(f"  note: {wmsg}")
        print("Start a new Claude Code session to see the meter.")
    elif args.cmd == "unwire":
        print("Disconnected: " + (", ".join(res["removed"]) or "nothing to do"))
    elif args.cmd == "move":
        print("Moved: " + (", ".join(res["moved"]) or "nothing to do"))
    elif args.cmd == "refresh":
        print("Updated: " + (", ".join(res["updated"]) or "nothing to do"))
        for n in res["notes"]:
            print(f"  note: {n}")
    elif args.cmd == "self-update":
        if res.get("changed"):
            ev = res["evidence"]
            print(f"Updated to {res['version']} (was {res.get('previous') or 'unknown'}): app.zip matched "
                  f"GitHub's SHA-256 and was built by the release workflow; {ev.get('signature')}.")
        else:
            print(f"Already at {res['version']}." + (f" ({res['note']})" if res.get("note") else ""))
    elif args.cmd == "updates":
        print(f"Updates: {res['updates']} (verification: {res['verify']})")
    else:
        for p in res["profiles"]:
            print(f"{p.get('account') or '(default)':<16} {p.get('claudeDir')}  -> {p.get('server')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
