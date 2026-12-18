"""
Backups for claude-io-meter: one zip holding a consistent copy of the database
(SQLite's online backup, so the server keeps running), the keys file and the
settings. Used for the dashboard's "Download backup", the weekly automatic
snapshots in data/backups, and restore.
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
REQUIRED_TABLES = {"requests", "sessions", "limits"}


class BackupError(Exception):
    pass


class RestoreFailed(BackupError):
    """The backup checked out, but applying it failed (and was undone if possible)."""


def make_backup(store, accounts_path, config_path, version) -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        db_copy = Path(tmp) / "iometer.db"
        dst = sqlite3.connect(db_copy)
        with store.lock:
            store.db.backup(dst)
        n = dst.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
        dst.close()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(db_copy, "iometer.db")
            for p, name in ((accounts_path, "accounts.json"), (config_path, "config.json")):
                if p and Path(p).is_file():
                    z.write(p, name)
            z.writestr("manifest.json", json.dumps({
                "app": APP, "version": version, "created": time.time(), "requests": n}, indent=2))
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
    return manifest


ALLOWED = ("manifest.json", "iometer.db", "accounts.json", "config.json")
EXTRAS = ("accounts.json", "config.json")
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


def restore_backup(store, accounts_path, config_path, zip_path, migrate=None,
                   validate_config=None, prepare_db=None, reload=None, pending_dir=None) -> dict:
    """
    Replace the database, and the keys and settings the backup holds, as one step.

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
                for name, data in staged["extras"].items():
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
    return {"ok": True, "version": m.get("version"), "created": m.get("created"),
            "requests": m.get("requests"), "restored": ["database", *sorted(staged["extras"])]}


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


def snapshot(store, accounts_path, config_path, version, backups_dir, prefix="auto", keep=4) -> Path:
    d = Path(backups_dir)
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{prefix}-{time.strftime('%Y%m%d-%H%M%S')}.zip"
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(make_backup(store, accounts_path, config_path, version))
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
        out.append({"name": p.name, "size": st.st_size, "created": st.st_mtime})
    return out


def due(backups_dir, every=7 * 86400) -> bool:
    newest = [b for b in list_backups(backups_dir) if b["name"].startswith("auto-")]
    return not newest or time.time() - newest[0]["created"] >= every
