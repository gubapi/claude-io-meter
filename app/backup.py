"""
Backups for claude-io-meter: a zip holding a consistent copy of the database
(SQLite's online backup, so the server keeps running) and the settings.

Two kinds (manifest "mode"):
  portable  what the dashboard downloads and data/backups holds: the history, the
            exportable settings (EXPORTABLE) and the names given to sign-ins. No keys,
            no unknown settings. Still private: the history has project and session
            names and sign-in emails. Restoring it keeps this computer's keys.
  local     the complete state, keys included, in data/recovery only (never listed or
            served by the dashboard; owner-only permissions where the OS has them).
            Saved before every restore, to recover by hand.

Backups from v0.6.1 and earlier (no "format" in the manifest) may hold keys. They
restore like portable ones (keys stay as they are) unless import_keys is asked for
explicitly. At start, older backups with keys in data/backups move to
data/recovery/legacy, and a portable copy takes their place.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import tempfile
import time
import zipfile
from pathlib import Path

APP = "claude-io-meter"
FORMAT = 2
REQUIRED_TABLES = {"requests", "sessions", "limits"}
EXPORTABLE = ("alerts", "statusline", "data", "tray", "health")  # settings a portable backup carries
PRIVATE_NOTE = "history: project and session names, sign-in emails; no keys"


class BackupError(Exception):
    pass


class RestoreFailed(BackupError):
    """The backup checked out, but applying it failed (and was undone if possible)."""


def _read_obj(path) -> dict | None:
    try:
        obj = json.loads(Path(path).read_text(encoding="utf-8-sig") or "{}")
    except (OSError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def portable_settings(cfg: dict | None) -> dict:
    return {k: cfg[k] for k in EXPORTABLE if isinstance(cfg, dict) and k in cfg}


def portable_names(accounts: dict | None) -> dict:
    aliases = (accounts or {}).get("aliases") or {}
    return {"aliases": {str(k): str(v) for k, v in aliases.items()} if isinstance(aliases, dict) else {}}


def make_backup(store, accounts_path, config_path, version, mode="portable") -> bytes:
    if mode not in ("portable", "local"):
        raise ValueError("mode must be portable or local")
    with tempfile.TemporaryDirectory() as tmp:
        db_copy = Path(tmp) / "iometer.db"
        dst = sqlite3.connect(db_copy)
        with store.lock:
            store.db.backup(dst)
        n = dst.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
        dst.close()
        buf = io.BytesIO()
        components = ["database"]
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(db_copy, "iometer.db")
            if mode == "local":
                for p, name, part in ((accounts_path, "accounts.json", "keys"),
                                      (config_path, "config.json", "settings")):
                    if p and Path(p).is_file():
                        z.write(p, name)
                        components.append(part)
            else:
                cfg = _read_obj(config_path) if config_path else None
                if cfg is not None:
                    z.writestr("config.json", json.dumps(portable_settings(cfg), indent=2))
                    components.append("settings")
                acc = _read_obj(accounts_path) if accounts_path else None
                if acc is not None:
                    z.writestr("names.json", json.dumps(portable_names(acc), indent=2))
                    components.append("names")
            z.writestr("manifest.json", json.dumps({
                "app": APP, "format": FORMAT, "mode": mode, "version": version,
                "created": time.time(), "requests": n, "components": components,
                "has_credentials": mode == "local" and "keys" in components,
                "private": PRIVATE_NOTE if mode == "portable" else "complete state, keys included"},
                indent=2))
        return buf.getvalue()


def inspect(zip_path) -> dict:
    try:
        with zipfile.ZipFile(zip_path) as z:
            manifest = json.loads(z.read("manifest.json"))
            names = set(z.namelist())
    except (zipfile.BadZipFile, KeyError, ValueError, OSError):
        raise BackupError("that isn't a Claude I/O Meter backup")
    if manifest.get("app") != APP or "iometer.db" not in names:
        raise BackupError("that isn't a Claude I/O Meter backup")
    fmt = manifest.get("format")
    if fmt is not None and fmt != FORMAT:
        raise BackupError(f"that backup has format {fmt}, which this version doesn't know; update first")
    if fmt is None:  # v0.6.1 and earlier: complete, and possibly with keys
        manifest = {**manifest, "legacy": True, "mode": "legacy",
                    "has_credentials": "accounts.json" in names and _has_tokens(zip_path)}
    return manifest


def _has_tokens(zip_path) -> bool:
    try:
        with zipfile.ZipFile(zip_path) as z:
            obj = json.loads(z.read("accounts.json").decode("utf-8-sig"))
        return bool(isinstance(obj, dict) and obj.get("tokens"))
    except (KeyError, ValueError, zipfile.BadZipFile, OSError, UnicodeDecodeError):
        return True  # can't tell: treat it as holding keys


ALLOWED = ("manifest.json", "iometer.db", "accounts.json", "config.json", "names.json")
EXTRAS = ("accounts.json", "config.json", "names.json")
MAX_UNPACKED = 4 * 1024 ** 3      # a backup that unpacks to more than this is refused
PENDING = "restore-pending"       # the previous state while a restore is applied


def _check_accounts(obj) -> None:
    if not isinstance(obj, dict):
        raise BackupError("the backup's accounts.json isn't an object")
    tokens, aliases = obj.get("tokens", {}), obj.get("aliases", {})
    if not isinstance(tokens, dict) or not all(isinstance(k, str) and isinstance(v, dict)
                                               for k, v in tokens.items()):
        raise BackupError("the backup's accounts.json has malformed keys")
    if not isinstance(aliases, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                                for k, v in aliases.items()):
        raise BackupError("the backup's accounts.json has malformed aliases")


def stage(zip_path, tmp, validate_config=None, prepare_db=None) -> dict:
    """
    Unpack and check a backup in `tmp` without touching anything live: only the known
    members, a size limit, valid JSON of the right shape, settings that pass validation,
    a database with the required tables that passes integrity_check, migrated on the copy.
    """
    manifest = inspect(zip_path)
    try:
        with zipfile.ZipFile(zip_path) as z:
            infos = {i.filename: i for i in z.infolist() if i.filename in ALLOWED}
            if sum(i.file_size for i in infos.values()) > MAX_UNPACKED:
                raise BackupError("the backup is too large to restore")
            db_path = Path(tmp) / "iometer.db"
            db_path.write_bytes(z.read("iometer.db"))
            extras = {}
            for name in EXTRAS:
                if name not in infos:
                    continue  # not in this backup: the current file stays
                data = z.read(name)
                try:
                    obj = json.loads(data.decode("utf-8-sig"))
                except (UnicodeDecodeError, ValueError):
                    raise BackupError(f"the backup's {name} isn't valid JSON")
                if name == "accounts.json":
                    _check_accounts(obj)
                elif name == "names.json":
                    if not isinstance(obj, dict):
                        raise BackupError("the backup's names.json isn't an object")
                    _check_accounts({"aliases": obj.get("aliases", {})})
                else:
                    if not isinstance(obj, dict):
                        raise BackupError("the backup's config.json isn't an object")
                    if validate_config:
                        try:
                            validate_config(obj)
                        except Exception as e:
                            raise BackupError(f"the backup's settings aren't valid: {e}")
                extras[name] = data
    except (zipfile.BadZipFile, OSError) as e:
        raise BackupError(f"couldn't read the backup ({e.__class__.__name__})")
    src = sqlite3.connect(db_path)
    try:
        tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not REQUIRED_TABLES <= tables:
            raise BackupError("the backup's database is missing tables")
        if src.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise BackupError("the backup's database is damaged")
    except sqlite3.DatabaseError:
        raise BackupError("the backup's database is damaged")
    finally:
        src.close()
    if prepare_db:
        prepare_db(db_path)  # an older backup may predate newer columns
    return {"manifest": manifest, "db": db_path, "extras": extras}


def _write_atomic(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".restore")
    tmp.write_bytes(data)
    os.replace(tmp, target)


def _copy_db(src_conn, dst_path: Path) -> None:
    dst = sqlite3.connect(dst_path)
    try:
        src_conn.backup(dst)
    finally:
        dst.close()


def _load_db(store, path: Path) -> None:
    src = sqlite3.connect(path)
    try:
        src.backup(store.db)
    finally:
        src.close()


def _targets(accounts_path, config_path) -> dict:
    return {"accounts.json": Path(accounts_path), "config.json": Path(config_path)}


def _revert(store, targets: dict, pending: Path) -> None:
    """Put back the state saved in `pending` (caller holds store.lock)."""
    journal = json.loads((pending / "journal.json").read_text(encoding="utf-8"))
    _load_db(store, pending / "pre.db")
    for name, had in journal["had"].items():
        target = targets[name]
        if had:
            _write_atomic(target, (pending / name).read_bytes())
        elif target.exists():
            target.unlink()  # it wasn't there before the restore


def _plan(extras: dict, targets: dict, import_keys: bool) -> dict:
    """
    What to write for the JSON files. Settings: the backup's exportable sections over
    this computer's (its other settings, such as the update policy, stay). Keys: this
    computer's, with the backup's sign-in names added, unless import_keys and the
    backup holds keys (only older or local backups do).
    """
    out = {}
    if "config.json" in extras:
        backup_cfg = json.loads(extras["config.json"].decode("utf-8-sig"))
        current = _read_obj(targets["config.json"]) or {}
        out["config.json"] = json.dumps({**current, **portable_settings(backup_cfg)}, indent=2).encode()
    backup_acc = json.loads(extras["accounts.json"].decode("utf-8-sig")) if "accounts.json" in extras else None
    if import_keys and backup_acc is not None:
        out["accounts.json"] = extras["accounts.json"]
        return out
    names = json.loads(extras["names.json"].decode("utf-8-sig")) if "names.json" in extras else \
        (portable_names(backup_acc) if backup_acc is not None else None)
    if names and names.get("aliases"):
        current = _read_obj(targets["accounts.json"])
        base = current if current is not None else {"tokens": {}, "aliases": {}}
        merged = {**base, "aliases": {**(base.get("aliases") or {}), **names["aliases"]}}
        if merged != base:
            out["accounts.json"] = json.dumps(merged, indent=2).encode()
    return out


def restore_backup(store, accounts_path, config_path, zip_path, migrate=None,
                   validate_config=None, prepare_db=None, reload=None, pending_dir=None,
                   import_keys=False) -> dict:
    """
    Replace the database and settings (and add the backup's sign-in names) as one step.
    Keys stay as they are, unless import_keys and the backup holds keys.

    The backup is checked on copies first. The current state is saved to pending_dir
    (default: restore-pending next to the settings) with a journal, the backup is
    applied while the database lock is held, and `reload` (keys, settings, caches) and
    a read confirm it. If anything fails, every component goes back to how it was,
    including a file that didn't exist; if even that fails, the saved state stays in
    pending_dir for recover() at the next start.
    """
    targets = _targets(accounts_path, config_path)
    pending = Path(pending_dir) if pending_dir else Path(config_path).parent / PENDING
    with tempfile.TemporaryDirectory() as tmp:
        staged = stage(zip_path, tmp, validate_config=validate_config, prepare_db=prepare_db)
        with store.lock:
            if pending.exists():
                raise BackupError("an earlier restore didn't finish; restart the server to "
                                  "complete it before restoring again")
            pending.mkdir(parents=True)
            try:
                plan = _plan(staged["extras"], targets, import_keys)
            except (ValueError, UnicodeDecodeError):
                shutil.rmtree(pending, ignore_errors=True)
                raise BackupError("the backup's settings or names can't be read")
            had = {}
            try:
                _copy_db(store.db, pending / "pre.db")
                for name, target in targets.items():
                    had[name] = target.is_file()
                    if had[name]:
                        (pending / name).write_bytes(target.read_bytes())
                (pending / "journal.json").write_text(json.dumps(
                    {"phase": "applying", "started": time.time(), "had": had}), encoding="utf-8")
            except Exception:
                shutil.rmtree(pending, ignore_errors=True)
                raise BackupError("couldn't save the current state, so nothing was restored")
            try:
                _load_db(store, staged["db"])
                if migrate:
                    migrate()
                for name, data in plan.items():
                    _write_atomic(targets[name], data)
                if reload:
                    reload()
                store.db.execute("SELECT COUNT(*) FROM requests").fetchone()
            except Exception as e:
                reason = "couldn't write the restored files" if isinstance(e, OSError) else \
                    "the restored state didn't check out"
                try:
                    _revert(store, targets, pending)
                    if migrate:
                        migrate()
                    if reload:
                        reload()
                    store.db.execute("SELECT COUNT(*) FROM requests").fetchone()
                except Exception:
                    raise RestoreFailed(f"the restore failed ({reason}) and undoing it failed too; "
                                      "the previous state is kept and is put back when the "
                                      "server next starts")
                shutil.rmtree(pending, ignore_errors=True)
                raise RestoreFailed(f"the restore failed ({reason}); nothing was changed")
            shutil.rmtree(pending, ignore_errors=True)
    m = staged["manifest"]
    keys_in = bool(m.get("has_credentials"))
    imported = import_keys and "accounts.json" in staged["extras"]
    return {"ok": True, "version": m.get("version"), "created": m.get("created"),
            "requests": m.get("requests"), "format": m.get("format") or 1, "mode": m.get("mode"),
            "restored": ["database", *(["settings"] if "config.json" in plan else []),
                         *(["keys"] if imported else ["names"] if "accounts.json" in plan else [])],
            "keys": "imported" if imported else "kept", "credentials_in_backup": keys_in and not imported}


def recover(store, accounts_path, config_path, pending_dir=None, reload=None, migrate=None) -> bool:
    """At startup: finish an interrupted restore by putting the saved state back."""
    pending = Path(pending_dir) if pending_dir else Path(config_path).parent / PENDING
    if not (pending / "journal.json").is_file():
        if pending.exists():
            shutil.rmtree(pending, ignore_errors=True)  # stopped before anything changed
        return False
    with store.lock:
        _revert(store, _targets(accounts_path, config_path), pending)
        if migrate:
            migrate()
    if reload:
        reload()
    shutil.rmtree(pending, ignore_errors=True)
    return True


def _owner_only(path: Path, folder=False) -> None:
    try:  # POSIX; on Windows the per-user profile folder already limits access
        os.chmod(path, 0o700 if folder else 0o600)
    except OSError:
        pass


def snapshot(store, accounts_path, config_path, version, backups_dir, prefix="auto", keep=4,
             mode="portable") -> Path:
    d = Path(backups_dir)
    d.mkdir(parents=True, exist_ok=True)
    if mode == "local":
        _owner_only(d, folder=True)
    path = d / f"{prefix}-{time.strftime('%Y%m%d-%H%M%S')}.zip"
    n = 1
    while path.exists():  # two in the same second
        path = d / f"{prefix}-{time.strftime('%Y%m%d-%H%M%S')}-{n}.zip"
        n += 1
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(make_backup(store, accounts_path, config_path, version, mode=mode))
    if mode == "local":
        _owner_only(tmp)
    os.replace(tmp, path)
    if keep:
        old = sorted(d.glob(f"{prefix}-*.zip"))[:-keep]
        for p in old:
            p.unlink(missing_ok=True)
    return path


def list_backups(backups_dir) -> list:
    d = Path(backups_dir)
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.glob("*.zip"), key=lambda p: p.stat().st_mtime, reverse=True):
        st = p.stat()
        try:
            m = inspect(p)
        except BackupError:
            m = {}
        out.append({"name": p.name, "size": st.st_size, "created": st.st_mtime,
                    "mode": m.get("mode"), "has_credentials": bool(m.get("has_credentials"))})
    return out


def to_portable(zip_path) -> bytes:
    """A portable copy of any backup: keys, unknown settings and extra files left out."""
    m = inspect(zip_path)
    with zipfile.ZipFile(zip_path) as z:
        names = set(z.namelist())
        acc = cfg = None
        names_obj = None
        try:
            if "accounts.json" in names:
                acc = json.loads(z.read("accounts.json").decode("utf-8-sig"))
            if "config.json" in names:
                cfg = json.loads(z.read("config.json").decode("utf-8-sig"))
            if "names.json" in names:
                names_obj = json.loads(z.read("names.json").decode("utf-8-sig"))
        except (ValueError, UnicodeDecodeError):
            raise BackupError("that backup's settings can't be read")
        if names_obj is None and isinstance(acc, dict):
            names_obj = portable_names(acc)
        buf = io.BytesIO()
        components = ["database"]
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as out:
            with z.open("iometer.db") as src, out.open("iometer.db", "w") as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
            if isinstance(cfg, dict):
                out.writestr("config.json", json.dumps(portable_settings(cfg), indent=2))
                components.append("settings")
            if isinstance(names_obj, dict):
                out.writestr("names.json", json.dumps(portable_names(names_obj), indent=2))
                components.append("names")
            out.writestr("manifest.json", json.dumps({
                "app": APP, "format": FORMAT, "mode": "portable", "version": m.get("version"),
                "created": m.get("created"), "requests": m.get("requests"), "components": components,
                "has_credentials": False, "private": PRIVATE_NOTE}, indent=2))
    return buf.getvalue()


def separate_legacy(backups_dir, recovery_dir) -> list:
    """
    Move backups that hold keys out of data/backups (which the dashboard lists and
    serves) into recovery/legacy, leaving a portable copy under the same name.
    Safe to run at every start.
    """
    d, moved = Path(backups_dir), []
    if not d.is_dir():
        return moved
    for p in sorted(d.glob("*.zip")):
        try:
            if not inspect(p).get("has_credentials"):
                continue
            blob = to_portable(p)
        except BackupError:
            continue
        dest_dir = Path(recovery_dir) / "legacy"
        dest_dir.mkdir(parents=True, exist_ok=True)
        _owner_only(Path(recovery_dir), folder=True)
        _owner_only(dest_dir, folder=True)
        dest = dest_dir / p.name
        shutil.copy2(p, dest)
        _owner_only(dest)
        tmp = p.with_suffix(".tmp")
        tmp.write_bytes(blob)
        os.replace(tmp, p)
        moved.append(p.name)
    return moved


def due(backups_dir, every=7 * 86400) -> bool:
    newest = [b for b in list_backups(backups_dir) if b["name"].startswith("auto-")]
    return not newest or time.time() - newest[0]["created"] >= every
