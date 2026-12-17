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
import sqlite3
import tempfile
import time
import zipfile
from pathlib import Path

APP = "claude-io-meter"
REQUIRED_TABLES = {"requests", "sessions", "limits"}


class BackupError(Exception):
    pass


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


def restore_backup(store, accounts_path, config_path, zip_path, migrate=None) -> dict:
    """Replace the live database (and keys/settings when present) with a backup."""
    manifest = inspect(zip_path)
    with tempfile.TemporaryDirectory() as tmp:
        with zipfile.ZipFile(zip_path) as z:
            z.extract("iometer.db", tmp)
            extras = {n: z.read(n) for n in ("accounts.json", "config.json") if n in z.namelist()}
        src_path = Path(tmp) / "iometer.db"
        src = sqlite3.connect(src_path)
        try:
            tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not REQUIRED_TABLES <= tables:
                raise BackupError("the backup's database is missing tables")
            if src.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise BackupError("the backup's database is damaged")
            with store.lock:
                src.backup(store.db)
        finally:
            src.close()
    if migrate:
        migrate()  # an older backup may predate newer columns
    for name, data in extras.items():
        target = Path(accounts_path if name == "accounts.json" else config_path)
        json.loads(data)  # must be valid JSON
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".restore")
        tmp.write_bytes(data)
        os.replace(tmp, target)
    return {"ok": True, "version": manifest.get("version"), "created": manifest.get("created"),
            "requests": manifest.get("requests"), "restored": ["database", *sorted(extras)]}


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
