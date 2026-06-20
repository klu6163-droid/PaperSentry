from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from papersentry import web
from papersentry.models import Article, Base, Feed, PreferenceProfile, UserAction


def _request(path="/"):
    return SimpleNamespace(url=SimpleNamespace(path=path))


class PreviousUnreadTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(engine)
        self.SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
        self.session = self.SessionLocal()
        self.started_at = datetime(2026, 6, 20, 12, 0, 0)
        self.original_started_at = web.WEB_SESSION_STARTED_AT
        self.original_session_id = web.WEB_SESSION_ID
        web.WEB_SESSION_STARTED_AT = self.started_at
        web.WEB_SESSION_ID = "test-session"

        feed = Feed(
            title="Test Feed",
            url="https://example.test/feed",
            category="Test",
            active=True,
        )
        self.session.add(feed)
        self.session.flush()

        old = self.started_at - timedelta(days=1)
        new = self.started_at + timedelta(minutes=1)
        self.old_unread = Article(
            feed_id=feed.id,
            title="Old unread",
            link="https://example.test/old",
            guid="old",
            status="unread",
            starred=False,
            created_at=old,
            updated_at=old,
        )
        self.old_starred = Article(
            feed_id=feed.id,
            title="Old starred",
            link="https://example.test/starred",
            guid="starred",
            status="unread",
            starred=True,
            created_at=old,
            updated_at=old,
        )
        self.new_unread = Article(
            feed_id=feed.id,
            title="New unread",
            link="https://example.test/new",
            guid="new",
            status="unread",
            starred=False,
            created_at=new,
            updated_at=new,
        )
        self.old_read = Article(
            feed_id=feed.id,
            title="Old read",
            link="https://example.test/read",
            guid="read",
            status="read",
            starred=False,
            created_at=old,
            updated_at=old,
            read_at=old,
        )
        self.session.add_all([
            self.old_unread,
            self.old_starred,
            self.new_unread,
            self.old_read,
        ])
        self.session.commit()

    def tearDown(self):
        self.session.close()
        web.WEB_SESSION_STARTED_AT = self.original_started_at
        web.WEB_SESSION_ID = self.original_session_id

    def test_query_excludes_starred_new_and_already_read_articles(self):
        rows = web._previous_unread_query(self.session).all()
        self.assertEqual([row.title for row in rows], ["Old unread"])

    def test_confirmed_action_backs_up_and_ignores_only_previous_unread(self):
        with patch(
            "papersentry.db_backup.create_consistent_backup",
            return_value={"backup": "test.bak", "integrity_check": "ok"},
        ) as backup:
            response = asyncio.run(
                web.ignore_previous_unread(
                    session_id="test-session",
                    db=self.session,
                )
            )

        payload = json.loads(response.body)
        self.assertEqual(payload["count"], 1)
        backup.assert_called_once_with("before-ignore-previous-unread")
        self.session.expire_all()
        self.assertEqual(self.session.get(Article, self.old_unread.id).status, "ignored")
        self.assertEqual(self.session.get(Article, self.old_starred.id).status, "unread")
        self.assertEqual(self.session.get(Article, self.new_unread.id).status, "unread")
        self.assertEqual(self.session.get(Article, self.old_read.id).status, "read")
        actions = self.session.query(UserAction).all()
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].action_type, "ignore_previous_unread")
        self.assertEqual(self.session.query(PreferenceProfile).count(), 0)

    def test_stale_page_session_is_rejected_without_backup(self):
        with patch("papersentry.db_backup.create_consistent_backup") as backup:
            with self.assertRaises(web.HTTPException) as context:
                asyncio.run(
                    web.ignore_previous_unread(
                        session_id="stale-session",
                        db=self.session,
                    )
                )

        self.assertEqual(context.exception.status_code, 409)
        backup.assert_not_called()
        self.assertEqual(web._previous_unread_query(self.session).count(), 1)


class PreviousUnreadTemplateTests(unittest.TestCase):
    def test_dashboard_renders_startup_prompt_and_manual_entry(self):
        stats = SimpleNamespace(
            last_refresh=None,
            today_articles=0,
            unread=3,
            high_related=0,
            starred=1,
            today_published=0,
            read=0,
            ignored=0,
            total_feeds=1,
            failed_feeds=0,
            limited_feeds_count=0,
            today_unread=[],
            error_feeds=[],
            limited_feeds=[],
        )
        html = web.templates.env.get_template("dashboard.html").render(
            request=_request("/"),
            stats=stats,
            now=None,
            unread_rollover={"session_id": "session-1", "count": 3},
        )

        self.assertIn("处理上次未读", html)
        self.assertIn("保留未读", html)
        self.assertIn("全部忽略", html)
        self.assertIn("/api/articles/ignore-previous-unread", html)


if __name__ == "__main__":
    unittest.main()
