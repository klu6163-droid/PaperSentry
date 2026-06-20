"""Bounded, backup-first retention cleanup for PaperSentry data."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
import sqlite3

from .config import settings
from .db_backup import create_consistent_backup, integrity_check
from .time_utils import now_local_naive


_READ_ACTIONS = ("read", "bulk_mark_read_in_feed")
_IGNORE_ACTIONS = ("ignore", "bulk_ignore_unread_in_feed")
_LOCAL_TOC_PREFIX = "/toc-images/"


def _connect(*, read_only: bool = False) -> sqlite3.Connection:
    path = settings.DB_PATH.resolve()
    if read_only:
        connection = sqlite3.connect(
            f"file:{path.as_posix()}?mode=ro",
            uri=True,
            timeout=30,
        )
        connection.execute("PRAGMA query_only=ON")
    else:
        connection = sqlite3.connect(str(path), timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=5000")
    return connection


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _effective_time_sql(connection: sqlite3.Connection) -> str:
    article_columns = _table_columns(connection, "articles")
    has_actions = _table_exists(connection, "user_actions")
    read_at = "a.read_at, " if "read_at" in article_columns else ""
    read_action = "NULL"
    ignore_action = "NULL"
    if has_actions:
        read_names = ", ".join(f"'{name}'" for name in _READ_ACTIONS)
        ignore_names = ", ".join(f"'{name}'" for name in _IGNORE_ACTIONS)
        read_action = (
            "(SELECT MAX(ua.created_at) FROM user_actions ua "
            f"WHERE ua.article_id = a.id AND ua.action_type IN ({read_names}))"
        )
        ignore_action = (
            "(SELECT MAX(ua.created_at) FROM user_actions ua "
            f"WHERE ua.article_id = a.id AND ua.action_type IN ({ignore_names}))"
        )
    return (
        "CASE WHEN a.status = 'read' "
        f"THEN COALESCE({read_at}{read_action}, a.updated_at, a.created_at) "
        f"ELSE COALESCE({ignore_action}, a.updated_at, a.created_at) END"
    )


def _article_candidates(
    connection: sqlite3.Connection,
    cutoff: datetime,
    max_articles: int,
) -> tuple[int, list[dict]]:
    effective_time = _effective_time_sql(connection)
    base_sql = f"""
        WITH eligible AS (
            SELECT
                a.id,
                a.status,
                a.title,
                a.image_url,
                {effective_time} AS retention_at
            FROM articles a
            WHERE a.status IN ('read', 'ignored')
              AND COALESCE(a.starred, 0) = 0
        )
    """
    cutoff_value = cutoff.isoformat(sep=" ")
    total = int(
        connection.execute(
            base_sql
            + """
              SELECT COUNT(*)
              FROM eligible
              WHERE retention_at IS NOT NULL AND retention_at < ?
            """,
            (cutoff_value,),
        ).fetchone()[0]
    )
    rows = connection.execute(
        base_sql
        + """
          SELECT id, status, title, image_url, retention_at
          FROM eligible
          WHERE retention_at IS NOT NULL AND retention_at < ?
          ORDER BY retention_at ASC, id ASC
          LIMIT ?
        """,
        (cutoff_value, max_articles),
    ).fetchall()
    return total, [dict(row) for row in rows]


def _file_record(path: Path) -> dict:
    stat = path.stat()
    return {
        "path": str(path.resolve()),
        "size_bytes": stat.st_size,
        "modified_at": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
    }


def _iter_files(root: Path) -> list[Path]:
    if not root.exists():
        return []
    return [path for path in root.rglob("*") if path.is_file()]


def _backup_candidates(cutoff: datetime, min_backups: int) -> tuple[int, list[dict]]:
    backup_root = settings.DB_PATH.parent / "backups"
    files = sorted(
        (path for path in _iter_files(backup_root) if path.suffix.lower() == ".bak"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    protected = set(files[: max(3, min_backups)])
    candidates = [
        path
        for path in files
        if path not in protected and datetime.fromtimestamp(path.stat().st_mtime) < cutoff
    ]
    return len(files), [_file_record(path) for path in candidates]


def _cache_candidates(cutoff: datetime) -> list[dict]:
    cache_root = settings.DB_PATH.parent / "cache"
    return [
        _file_record(path)
        for path in _iter_files(cache_root)
        if datetime.fromtimestamp(path.stat().st_mtime) < cutoff
    ]


def _local_toc_references(
    connection: sqlite3.Connection,
    excluded_article_ids: list[int],
) -> set[Path]:
    sql = "SELECT image_url FROM articles WHERE image_url LIKE '/toc-images/%'"
    params: list[int] = []
    if excluded_article_ids:
        placeholders = ",".join("?" for _ in excluded_article_ids)
        sql += f" AND id NOT IN ({placeholders})"
        params.extend(excluded_article_ids)

    root = (settings.DB_PATH.parent / "toc_images").resolve()
    references: set[Path] = set()
    for row in connection.execute(sql, params):
        value = str(row[0] or "").split("?", 1)[0]
        if not value.startswith(_LOCAL_TOC_PREFIX):
            continue
        relative = PurePosixPath(value[len(_LOCAL_TOC_PREFIX):])
        target = (root / Path(*relative.parts)).resolve()
        if target == root or root not in target.parents:
            continue
        references.add(target)
    return references


def _toc_orphan_candidates(
    connection: sqlite3.Connection,
    cutoff: datetime,
    excluded_article_ids: list[int],
) -> list[dict]:
    root = (settings.DB_PATH.parent / "toc_images").resolve()
    references = _local_toc_references(connection, excluded_article_ids)
    return [
        _file_record(path)
        for path in _iter_files(root)
        if path.resolve() not in references
        and datetime.fromtimestamp(path.stat().st_mtime) < cutoff
    ]


def _sum_bytes(records: list[dict]) -> int:
    return sum(int(record.get("size_bytes") or 0) for record in records)


def _build_plan(
    *,
    days: int,
    backup_days: int,
    min_backups: int,
    max_articles: int,
    now: datetime,
) -> dict:
    article_cutoff = now - timedelta(days=days)
    backup_cutoff = now - timedelta(days=backup_days)
    connection = _connect(read_only=True)
    try:
        eligible_count, articles = _article_candidates(
            connection,
            article_cutoff,
            max_articles,
        )
        article_ids = [int(article["id"]) for article in articles]
        toc_orphans = _toc_orphan_candidates(
            connection,
            article_cutoff,
            article_ids,
        )
    finally:
        connection.close()

    backup_total, backups = _backup_candidates(backup_cutoff, min_backups)
    cache_files = _cache_candidates(article_cutoff)
    return {
        "article_cutoff": article_cutoff,
        "backup_cutoff": backup_cutoff,
        "eligible_article_count": eligible_count,
        "articles": articles,
        "backup_total": backup_total,
        "backups": backups,
        "cache_files": cache_files,
        "toc_orphans": toc_orphans,
    }


def _ensure_read_at(connection: sqlite3.Connection) -> bool:
    columns = _table_columns(connection, "articles")
    added = "read_at" not in columns
    if added:
        connection.execute("ALTER TABLE articles ADD COLUMN read_at DATETIME")
    if _table_exists(connection, "user_actions"):
        read_names = ", ".join(f"'{name}'" for name in _READ_ACTIONS)
        action_time = (
            "(SELECT MAX(ua.created_at) FROM user_actions ua "
            f"WHERE ua.article_id = articles.id AND ua.action_type IN ({read_names}))"
        )
    else:
        action_time = "NULL"
    connection.execute(
        f"""
        UPDATE articles
        SET read_at = COALESCE({action_time}, updated_at, created_at)
        WHERE status = 'read' AND read_at IS NULL
        """
    )
    return added


def _delete_articles(article_ids: list[int]) -> int:
    if not article_ids:
        return 0
    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        _ensure_read_at(connection)
        placeholders = ",".join("?" for _ in article_ids)
        protected_ids = [
            int(row[0])
            for row in connection.execute(
                f"""
                SELECT id FROM articles
                WHERE id IN ({placeholders})
                  AND status IN ('read', 'ignored')
                  AND COALESCE(starred, 0) = 0
                """,
                article_ids,
            )
        ]
        if not protected_ids:
            connection.commit()
            return 0
        protected_placeholders = ",".join("?" for _ in protected_ids)
        if _table_exists(connection, "user_actions"):
            connection.execute(
                f"DELETE FROM user_actions WHERE article_id IN ({protected_placeholders})",
                protected_ids,
            )
        cursor = connection.execute(
            f"DELETE FROM articles WHERE id IN ({protected_placeholders})",
            protected_ids,
        )
        connection.commit()
        return int(cursor.rowcount)
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _is_within(path: Path, root: Path) -> bool:
    resolved = path.resolve()
    root = root.resolve()
    return resolved != root and root in resolved.parents


def _delete_files(records: list[dict], root: Path) -> tuple[int, int, list[str]]:
    deleted = 0
    released = 0
    errors: list[str] = []
    for record in records:
        path = Path(str(record["path"]))
        if not _is_within(path, root):
            errors.append(f"outside allowed root: {path}")
            continue
        try:
            size = path.stat().st_size
            path.unlink()
            deleted += 1
            released += size
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append(f"{path.name}: {type(exc).__name__}: {exc}")
    return deleted, released, errors


def _report(
    *,
    mode: str,
    plan: dict,
    days: int,
    backup_days: int,
    min_backups: int,
    max_articles: int,
    backup: dict | None = None,
    applied: dict | None = None,
) -> dict:
    file_records = plan["backups"] + plan["cache_files"] + plan["toc_orphans"]
    return {
        "mode": mode,
        "policy": {
            "article_days": days,
            "backup_days": backup_days,
            "min_backups": min_backups,
            "max_articles_per_run": max_articles,
            "article_statuses": ["read", "ignored"],
            "preserve_unread": True,
            "preserve_starred": True,
        },
        "cutoff": {
            "articles": plan["article_cutoff"].isoformat(timespec="seconds"),
            "backups": plan["backup_cutoff"].isoformat(timespec="seconds"),
        },
        "stats": {
            "eligible_articles": plan["eligible_article_count"],
            "selected_articles": len(plan["articles"]),
            "backup_files_total": plan["backup_total"],
            "expired_backups": len(plan["backups"]),
            "expired_cache_files": len(plan["cache_files"]),
            "orphan_toc_files": len(plan["toc_orphans"]),
            "reclaimable_bytes": _sum_bytes(file_records),
        },
        "records": plan["articles"][:25],
        "files": {
            "backups": plan["backups"][:25],
            "cache": plan["cache_files"][:25],
            "toc_orphans": plan["toc_orphans"][:25],
        },
        "backup": backup,
        "applied": applied,
    }


def run_retention_cleanup(
    *,
    days: int = 7,
    backup_days: int = 7,
    min_backups: int = 3,
    max_articles: int = 5000,
    dry_run: bool = True,
    now: datetime | None = None,
) -> dict:
    """Preview or apply a bounded retention policy.

    Apply always creates and verifies a SQLite backup before any database or
    filesystem deletion. Unread and starred articles are never eligible.
    """
    days = max(1, int(days))
    backup_days = max(1, int(backup_days))
    min_backups = max(3, int(min_backups))
    max_articles = max(1, min(int(max_articles), 5000))
    now = now or now_local_naive()

    plan = _build_plan(
        days=days,
        backup_days=backup_days,
        min_backups=min_backups,
        max_articles=max_articles,
        now=now,
    )
    if dry_run:
        return _report(
            mode="dry-run-retention-cleanup",
            plan=plan,
            days=days,
            backup_days=backup_days,
            min_backups=min_backups,
            max_articles=max_articles,
        )

    has_work = any(
        (
            plan["articles"],
            plan["backups"],
            plan["cache_files"],
            plan["toc_orphans"],
        )
    )
    if not has_work:
        return _report(
            mode="apply-retention-cleanup",
            plan=plan,
            days=days,
            backup_days=backup_days,
            min_backups=min_backups,
            max_articles=max_articles,
            applied={
                "deleted_articles": 0,
                "deleted_files": 0,
                "released_bytes": 0,
                "integrity_check": integrity_check(),
                "errors": [],
            },
        )

    backup = create_consistent_backup("before-retention-cleanup")
    deleted_articles = _delete_articles([int(row["id"]) for row in plan["articles"]])

    # Recompute file candidates after the database commit and after the new
    # backup exists. TOC references are checked against the remaining rows;
    # unlike dry-run planning, no future article batch is excluded here.
    backup_total, expired_backups = _backup_candidates(
        plan["backup_cutoff"],
        min_backups,
    )
    expired_cache = _cache_candidates(plan["article_cutoff"])
    connection = _connect(read_only=True)
    try:
        orphan_toc = _toc_orphan_candidates(
            connection,
            plan["article_cutoff"],
            [],
        )
    finally:
        connection.close()
    backup_result = _delete_files(
        expired_backups,
        settings.DB_PATH.parent / "backups",
    )
    cache_result = _delete_files(
        expired_cache,
        settings.DB_PATH.parent / "cache",
    )
    toc_result = _delete_files(
        orphan_toc,
        settings.DB_PATH.parent / "toc_images",
    )
    results = (backup_result, cache_result, toc_result)
    applied = {
        "deleted_articles": deleted_articles,
        "deleted_files": sum(result[0] for result in results),
        "released_bytes": sum(result[1] for result in results),
        "integrity_check": integrity_check(),
        "errors": [error for result in results for error in result[2]],
    }
    plan["backup_total"] = backup_total
    plan["backups"] = expired_backups
    plan["cache_files"] = expired_cache
    plan["toc_orphans"] = orphan_toc
    return _report(
        mode="apply-retention-cleanup",
        plan=plan,
        days=days,
        backup_days=backup_days,
        min_backups=min_backups,
        max_articles=max_articles,
        backup=backup,
        applied=applied,
    )
