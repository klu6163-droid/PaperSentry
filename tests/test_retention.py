from __future__ import annotations

from datetime import datetime, timedelta
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from papersentry import retention
from papersentry.__main__ import main
from papersentry.config import settings


class RetentionCleanupTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.db_path = self.root / "papersentry.db"
        self.now = datetime(2026, 6, 20, 12, 0, 0)
        connection = sqlite3.connect(self.db_path)
        connection.executescript(
            """
            CREATE TABLE articles (
                id INTEGER PRIMARY KEY,
                status TEXT,
                title TEXT,
                image_url TEXT,
                starred INTEGER DEFAULT 0,
                created_at DATETIME,
                updated_at DATETIME
            );
            CREATE TABLE user_actions (
                id INTEGER PRIMARY KEY,
                article_id INTEGER,
                action_type TEXT,
                created_at DATETIME
            );
            """
        )
        old_1 = self.now - timedelta(days=80)
        old_2 = self.now - timedelta(days=70)
        old_3 = self.now - timedelta(days=60)
        recent = self.now - timedelta(days=5)
        rows = [
            (1, "read", "old read", "/toc-images/aaas/old-read.jpg", 0, old_1, old_1),
            (2, "read", "starred read", "/toc-images/aaas/starred.jpg", 1, old_1, old_1),
            (3, "unread", "old unread", "", 0, old_1, old_1),
            (4, "ignored", "recent ignored", "", 0, recent, recent),
            (5, "ignored", "old ignored", "", 0, old_2, old_2),
            (6, "read", "read action fallback", "", 0, recent, recent),
        ]
        connection.executemany(
            """
            INSERT INTO articles
                (id, status, title, image_url, starred, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        connection.execute(
            """
            INSERT INTO user_actions (id, article_id, action_type, created_at)
            VALUES (1, 6, 'bulk_mark_read_in_feed', ?)
            """,
            (old_3,),
        )
        connection.commit()
        connection.close()

        self.toc_root = self.root / "toc_images" / "aaas"
        self.toc_root.mkdir(parents=True)
        self.old_read_image = self.toc_root / "old-read.jpg"
        self.starred_image = self.toc_root / "starred.jpg"
        self.old_read_image.write_bytes(b"old-read")
        self.starred_image.write_bytes(b"starred")

        self.cache_root = self.root / "cache" / "crossref"
        self.cache_root.mkdir(parents=True)
        self.old_cache = self.cache_root / "old.json"
        self.new_cache = self.cache_root / "new.json"
        self.old_cache.write_text("old", encoding="utf-8")
        self.new_cache.write_text("new", encoding="utf-8")

        self.backup_root = self.root / "backups"
        self.backup_root.mkdir()
        self.backups = []
        for index in range(5):
            path = self.backup_root / f"old-{index}.bak"
            path.write_bytes(f"backup-{index}".encode())
            self.backups.append(path)

        old_timestamp = (self.now - timedelta(days=60)).timestamp()
        for path in [self.old_read_image, self.starred_image, self.old_cache, *self.backups]:
            os.utime(path, (old_timestamp, old_timestamp))

        self.db_patch = patch.object(settings, "DB_PATH", self.db_path)
        self.db_patch.start()

    def tearDown(self):
        self.db_patch.stop()
        self.tempdir.cleanup()

    def test_dry_run_selects_only_old_unstarred_read_or_ignored(self):
        report = retention.run_retention_cleanup(
            days=30,
            backup_days=30,
            min_backups=3,
            max_articles=500,
            dry_run=True,
            now=self.now,
        )

        self.assertEqual(report["mode"], "dry-run-retention-cleanup")
        self.assertEqual(report["stats"]["eligible_articles"], 3)
        self.assertEqual(
            {record["id"] for record in report["records"]},
            {1, 5, 6},
        )
        self.assertEqual(report["stats"]["expired_backups"], 2)
        self.assertEqual(report["stats"]["expired_cache_files"], 1)
        self.assertEqual(report["stats"]["orphan_toc_files"], 1)

        connection = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM articles").fetchone()[0], 6)
            columns = {row[1] for row in connection.execute("PRAGMA table_info(articles)")}
            self.assertNotIn("read_at", columns)
        finally:
            connection.close()
        self.assertTrue(self.old_cache.exists())
        self.assertTrue(self.old_read_image.exists())
        self.assertEqual(len(list(self.backup_root.glob("*.bak"))), 5)

    def test_apply_backs_up_migrates_and_deletes_a_bounded_batch(self):
        report = retention.run_retention_cleanup(
            days=30,
            backup_days=30,
            min_backups=3,
            max_articles=2,
            dry_run=False,
            now=self.now,
        )

        self.assertEqual(report["mode"], "apply-retention-cleanup")
        self.assertEqual(report["applied"]["deleted_articles"], 2)
        self.assertEqual(report["applied"]["integrity_check"], "ok")
        self.assertEqual(report["backup"]["integrity_check"], "ok")

        connection = sqlite3.connect(self.db_path)
        try:
            ids = {row[0] for row in connection.execute("SELECT id FROM articles")}
            self.assertEqual(ids, {2, 3, 4, 6})
            columns = {row[1] for row in connection.execute("PRAGMA table_info(articles)")}
            self.assertIn("read_at", columns)
            read_at = connection.execute(
                "SELECT read_at FROM articles WHERE id = 6"
            ).fetchone()[0]
            self.assertIsNotNone(read_at)
        finally:
            connection.close()

        self.assertFalse(self.old_read_image.exists())
        self.assertTrue(self.starred_image.exists())
        self.assertFalse(self.old_cache.exists())
        self.assertTrue(self.new_cache.exists())
        self.assertEqual(len(list(self.backup_root.glob("*.bak"))), 3)


class RetentionCliTests(unittest.TestCase):
    def test_cli_defaults_to_dry_run(self):
        with patch.object(
            sys,
            "argv",
            ["papersentry", "retention-cleanup", "--days", "30"],
        ), patch(
            "papersentry.retention.run_retention_cleanup",
            return_value={"mode": "dry-run-retention-cleanup"},
        ) as cleanup, patch("builtins.print"):
            main()

        self.assertTrue(cleanup.call_args.kwargs["dry_run"])
        self.assertEqual(cleanup.call_args.kwargs["days"], 30)


if __name__ == "__main__":
    unittest.main()
