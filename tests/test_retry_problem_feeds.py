from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from papersentry import web
from papersentry.models import Base, Feed
from papersentry.time_utils import now_local_naive


class RetryProblemFeedsTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine, expire_on_commit=False)
        Base.metadata.create_all(bind=engine)
        session = self.SessionLocal()
        now = now_local_naive()
        session.add_all([
            Feed(title="Broken Feed", category="General", url="https://example.test/broken", last_error="timeout", created_at=now, updated_at=now),
            Feed(title="ACS Limited", category="ACS Publications", url="https://example.test/acs", last_error="HTTP 403 Forbidden", created_at=now, updated_at=now),
            Feed(title="Healthy Feed", category="General", url="https://example.test/ok", last_error="", created_at=now, updated_at=now),
        ])
        session.commit()
        session.close()

    def test_retry_problem_feeds_backs_up_and_retries_only_problem_feeds(self):
        session = self.SessionLocal()
        try:
            with patch("papersentry.db_backup.create_consistent_backup", return_value={"backup": "retry.bak"}) as backup, patch(
                "papersentry.parser.refresh_single_feed",
                side_effect=lambda feed_id: {"feed_id": feed_id, "new_articles": 1, "error": ""},
            ) as refresh:
                response = asyncio.run(web.retry_problem_feeds(db=session))
        finally:
            session.close()

        payload = json.loads(response.body.decode("utf-8"))
        backup.assert_called_once_with("before-retry-problem-feeds")
        self.assertEqual(payload["count"], 2)
        self.assertEqual(payload["success"], 2)
        self.assertEqual(payload["new_articles"], 2)
        self.assertEqual([call.args[0] for call in refresh.call_args_list], [1, 2])

    def test_retry_problem_feeds_without_targets_does_not_backup(self):
        session = self.SessionLocal()
        try:
            for feed in session.query(Feed).all():
                feed.last_error = ""
            session.commit()
            with patch("papersentry.db_backup.create_consistent_backup") as backup, patch("papersentry.parser.refresh_single_feed") as refresh:
                response = asyncio.run(web.retry_problem_feeds(db=session))
        finally:
            session.close()

        payload = json.loads(response.body.decode("utf-8"))
        backup.assert_not_called()
        refresh.assert_not_called()
        self.assertEqual(payload["count"], 0)


class RetryProblemFeedsTemplateTests(unittest.TestCase):
    def test_dashboard_problem_section_has_one_click_retry(self):
        env = Environment(
            loader=FileSystemLoader(web.TEMPLATES_DIR),
            autoescape=select_autoescape(["html", "xml"]),
        )
        stats = SimpleNamespace(
            last_refresh=None,
            today_articles=0,
            unread=0,
            high_related=0,
            starred=0,
            today_published=0,
            read=0,
            ignored=0,
            total_feeds=1,
            failed_feeds=1,
            limited_feeds_count=0,
            today_unread=[],
            error_feeds=[SimpleNamespace(id=1, title="Broken Feed", last_error="timeout")],
            limited_feeds=[],
        )
        html = env.get_template("dashboard.html").render(
            request=SimpleNamespace(url=SimpleNamespace(path="/")),
            stats=stats,
            now=None,
        )
        self.assertIn("retryProblemFeeds()", html)
        self.assertIn("一键重试", html)


if __name__ == "__main__":
    unittest.main()
