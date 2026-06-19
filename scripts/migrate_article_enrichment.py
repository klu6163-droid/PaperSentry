"""Add cached Chinese title support to an existing PaperSentry database."""

from datetime import datetime
from pathlib import Path
import shutil
import sqlite3
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from papersentry.config import settings


def main() -> None:
    db_path = settings.DB_PATH
    if not db_path.exists():
        raise SystemExit(f"Database not found: {db_path}")

    backup_dir = db_path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = backup_dir / f"{db_path.name}.before-article-enrichment-{stamp}.bak"
    shutil.copy2(db_path, backup_path)

    connection = sqlite3.connect(db_path)
    try:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(articles)").fetchall()
        }
        if "title_zh" not in columns:
            connection.execute(
                "ALTER TABLE articles ADD COLUMN title_zh VARCHAR(1000) DEFAULT ''"
            )
            connection.commit()
            print("[OK] added articles.title_zh")
        else:
            print("[OK] articles.title_zh already exists")
    finally:
        connection.close()

    print(f"[OK] backup: {backup_path}")


if __name__ == "__main__":
    main()
