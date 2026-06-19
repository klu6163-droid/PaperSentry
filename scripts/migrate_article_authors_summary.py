"""Add author / Chinese-summary columns to an existing PaperSentry database."""

from datetime import datetime
from pathlib import Path
import shutil
import sqlite3
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from papersentry.config import settings


# (列名, SQL 类型定义) 与 papersentry/models.py 保持一致
NEW_COLUMNS = [
    ("first_author", "VARCHAR(500)"),
    ("second_author", "VARCHAR(500)"),
    ("last_author", "VARCHAR(500)"),
    ("last_author_is_corresponding", "BOOLEAN DEFAULT 0"),
    ("authors_json", "TEXT"),
    ("summary_zh", "TEXT DEFAULT ''"),
]


def main() -> None:
    db_path = settings.DB_PATH
    if not db_path.exists():
        raise SystemExit(f"Database not found: {db_path}")

    backup_dir = db_path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = backup_dir / f"{db_path.name}.before-authors-summary-{stamp}.bak"
    shutil.copy2(db_path, backup_path)

    connection = sqlite3.connect(db_path)
    try:
        existing = {
            row[1] for row in connection.execute("PRAGMA table_info(articles)").fetchall()
        }
        for column, type_def in NEW_COLUMNS:
            if column not in existing:
                connection.execute(
                    f"ALTER TABLE articles ADD COLUMN {column} {type_def}"
                )
                print(f"[OK] added articles.{column}")
            else:
                print(f"[OK] articles.{column} already exists")
        connection.commit()
    finally:
        connection.close()

    print(f"[OK] backup: {backup_path}")


if __name__ == "__main__":
    main()
