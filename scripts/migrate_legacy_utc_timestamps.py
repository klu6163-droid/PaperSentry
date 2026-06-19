"""Shift legacy naive UTC audit timestamps to local naive time.

Run from the project root:
    python scripts/migrate_legacy_utc_timestamps.py --dry-run
    python scripts/migrate_legacy_utc_timestamps.py --apply
"""

from datetime import datetime
from pathlib import Path
import argparse
import shutil
import sqlite3
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from papersentry.config import settings


MARKER_KEY = "legacy_utc_timestamps_shifted_to_local"
TIMESTAMP_COLUMNS = {
    "feeds": ["created_at", "updated_at", "last_checked_at", "last_success_at"],
    "articles": ["created_at", "updated_at"],
    "user_actions": ["created_at"],
    "preference_profile": ["updated_at"],
}


def _parse_datetime(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _format_datetime(value: datetime) -> str:
    return value.isoformat(sep=" ", timespec="microseconds")


def _local_utc_offset():
    offset = datetime.now().astimezone().utcoffset()
    if offset is None:
        raise RuntimeError("Cannot determine local UTC offset")
    return offset


def _ensure_meta_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS migration_meta "
        "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )


def _already_applied(conn: sqlite3.Connection) -> bool:
    table = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'migration_meta'"
    ).fetchone()
    if table is None:
        return False
    row = conn.execute(
        "SELECT value FROM migration_meta WHERE key = ?",
        (MARKER_KEY,),
    ).fetchone()
    return row is not None


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(row[1] == column for row in rows)


def _iter_values(conn: sqlite3.Connection, table: str, column: str):
    return conn.execute(
        f"SELECT id, {column} FROM {table} "
        f"WHERE {column} IS NOT NULL AND {column} != ''"
    ).fetchall()


def _backup_db(db_path: Path) -> Path:
    backup_dir = db_path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = backup_dir / f"{db_path.name}.before-local-time-{stamp}.bak"
    shutil.copy2(db_path, backup_path)
    return backup_path


def migrate(apply: bool) -> None:
    db_path = settings.DB_PATH
    if not db_path.exists():
        raise FileNotFoundError(f"Database not found: {db_path}")

    offset = _local_utc_offset()
    conn = sqlite3.connect(db_path)
    try:
        if _already_applied(conn):
            print("[SKIP] Legacy UTC timestamp migration was already applied.")
            return

        planned_updates = []
        for table, columns in TIMESTAMP_COLUMNS.items():
            for column in columns:
                if not _column_exists(conn, table, column):
                    continue
                rows = _iter_values(conn, table, column)
                planned_updates.append((table, column, rows))

        total = sum(len(rows) for _table, _column, rows in planned_updates)
        print(f"[INFO] DB: {db_path}")
        print(f"[INFO] Local UTC offset: {offset}")
        print(f"[INFO] Timestamp values to shift: {total}")

        for table, column, rows in planned_updates:
            if rows:
                before = rows[0][1]
                parsed = _parse_datetime(before)
                after = _format_datetime(parsed + offset) if parsed else "N/A"
                print(f"[INFO] {table}.{column}: {len(rows)} values, sample {before} -> {after}")

        if not apply:
            print("[DRY-RUN] No changes written. Re-run with --apply to migrate.")
            return

        backup_path = _backup_db(db_path)
        print(f"[OK] Backup written: {backup_path}")
        _ensure_meta_table(conn)

        for table, column, rows in planned_updates:
            for row_id, raw_value in rows:
                parsed = _parse_datetime(raw_value)
                if parsed is None:
                    continue
                shifted = _format_datetime(parsed + offset)
                conn.execute(
                    f"UPDATE {table} SET {column} = ? WHERE id = ?",
                    (shifted, row_id),
                )

        conn.execute(
            "INSERT INTO migration_meta(key, value) VALUES (?, ?)",
            (MARKER_KEY, datetime.now().isoformat(sep=" ", timespec="seconds")),
        )
        conn.commit()
        print("[OK] Legacy UTC timestamps shifted to local naive time.")
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="write changes")
    parser.add_argument("--dry-run", action="store_true", help="preview changes")
    args = parser.parse_args()

    if args.apply and args.dry_run:
        raise SystemExit("Use either --apply or --dry-run, not both.")

    migrate(apply=args.apply)


if __name__ == "__main__":
    main()
