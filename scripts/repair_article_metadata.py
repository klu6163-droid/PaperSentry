"""Back up SQLite, then repair abstracts and TOC URLs from cached RSS data."""

import argparse
from datetime import datetime
from pathlib import Path
import shutil
import sys


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from papersentry.config import settings
from papersentry.parser import repair_stored_article_metadata


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()

    db_path = settings.DB_PATH
    if not db_path.exists():
        raise SystemExit(f"Database not found: {db_path}")

    backup_dir = db_path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = backup_dir / f"{db_path.name}.before-metadata-repair-{stamp}.bak"
    shutil.copy2(db_path, backup_path)
    print(f"[OK] backup: {backup_path}")

    repair_stored_article_metadata(limit=args.limit)


if __name__ == "__main__":
    main()
