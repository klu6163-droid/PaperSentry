"""SQLite-consistent backup helpers that include committed WAL state."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import re
import sqlite3

from .config import settings


def integrity_check(path: Path | None = None) -> str:
    target = (path or settings.DB_PATH).resolve()
    connection = sqlite3.connect(f"file:{target.as_posix()}?mode=ro", uri=True)
    try:
        row = connection.execute("PRAGMA integrity_check").fetchone()
        return str(row[0]) if row else "no result"
    finally:
        connection.close()


def create_consistent_backup(label: str = "manual") -> dict:
    """Use SQLite's backup API instead of copying a live WAL database file."""
    source_path = settings.DB_PATH.resolve()
    backup_dir = source_path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    safe_label = re.sub(r"[^A-Za-z0-9_.-]+", "-", label).strip("-") or "manual"
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = backup_dir / f"{source_path.name}.{safe_label}-{timestamp}.bak"

    source = sqlite3.connect(str(source_path), timeout=30)
    destination = sqlite3.connect(str(backup_path), timeout=30)
    try:
        # The destination is disposable until backup() succeeds. Disabling its
        # rollback journal avoids Windows sandbox/AV failures on .bak-journal
        # creation while SQLite's source snapshot still includes committed WAL.
        destination.execute("PRAGMA journal_mode=OFF")
        destination.execute("PRAGMA synchronous=OFF")
        source.backup(destination, pages=256, sleep=0.05)
    finally:
        destination.close()
        source.close()

    check = integrity_check(backup_path)
    if check != "ok":
        raise RuntimeError(f"Backup integrity check failed: {check}")
    return {
        "source": str(source_path),
        "backup": str(backup_path.resolve()),
        "integrity_check": check,
        "size_bytes": backup_path.stat().st_size,
    }
