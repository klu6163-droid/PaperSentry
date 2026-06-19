"""Add related_article_doi / related_article_url / related_match_reason columns.

Usage:
    python scripts/migrate_related_doi_columns.py --dry-run
    python scripts/migrate_related_doi_columns.py --apply
"""

import argparse
import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parents[1] / "data" / "papersentry.db"

COLUMNS = [
    ("related_article_doi", "TEXT DEFAULT ''"),
    ("related_article_url", "TEXT DEFAULT ''"),
    ("related_match_reason", "TEXT DEFAULT ''"),
]


def main() -> None:
    parser = argparse.ArgumentParser(description="Add related DOI columns to articles table")
    parser.add_argument("--apply", action="store_true", help="Actually run the migration")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without modifying the database")
    args = parser.parse_args()

    if not DB_PATH.exists():
        print(f"[ERROR] Database not found: {DB_PATH}")
        return

    conn = sqlite3.connect(str(DB_PATH))
    cursor = conn.cursor()

    existing = {row[1] for row in cursor.execute("PRAGMA table_info(articles)").fetchall()}
    to_add = [(name, typedef) for name, typedef in COLUMNS if name not in existing]

    if not to_add:
        print("[OK] All related DOI columns already exist")
        conn.close()
        return

    for name, typedef in to_add:
        sql = f"ALTER TABLE articles ADD COLUMN {name} {typedef}"
        if args.apply:
            cursor.execute(sql)
            print(f"[OK] Added column: {name}")
        elif args.dry_run:
            print(f"[DRY-RUN] Would add column: {name}")

    if args.apply:
        conn.commit()
        print("[OK] Migration complete")
    elif args.dry_run:
        print("[DRY-RUN] No changes made")

    conn.close()


if __name__ == "__main__":
    main()
