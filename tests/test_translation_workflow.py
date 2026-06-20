import asyncio
from contextlib import contextmanager
from datetime import timedelta
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup
from jinja2 import Environment, FileSystemLoader, select_autoescape

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from papersentry.models import Article, Base, Feed
from papersentry import parser, translation
from papersentry.translation import LLMTranslator, TranslationResult, backfill_summary_translations, backfill_title_translations
from papersentry.time_utils import now_local_naive


SUMMARY = (
    "Polyurethane elastomers retain FeCl4− coordination and β-phase domains during cyclic loading. "
    "Mechanical testing confirms stable recovery after repeated stretching. "
    "The results define a route to durable biomedical soft materials."
)


class _FakeTranslator:
    available = True

    def __init__(self, result):
        self.result = result

    def translate_text_result(self, text, system_prompt):
        return self.result


class TranslationWorkflowTests(unittest.TestCase):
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
        feed = Feed(title="Test Feed", category="ACS Publications", url="https://example.test/rss")
        session.add(feed)
        session.flush()
        session.add_all([
            Article(feed_id=feed.id, title="Complete missing zh", link="https://example.test/1", guid="1", summary=SUMMARY, summary_zh="", abstract_quality="complete", content_kind="article", created_at=now, updated_at=now),
            Article(feed_id=feed.id, title="Already translated", link="https://example.test/2", guid="2", summary=SUMMARY, summary_zh="旧译文", abstract_quality="complete", content_kind="article", created_at=now, updated_at=now),
            Article(feed_id=feed.id, title="Truncated", link="https://example.test/3", guid="3", summary=SUMMARY, summary_zh="", abstract_quality="truncated", content_kind="article", created_at=now, updated_at=now),
        ])
        session.commit()
        session.close()

    def test_dry_run_selects_only_complete_missing_translations_without_calling_backend(self):
        with patch.object(translation, "SessionLocal", self.SessionLocal):
            report = backfill_summary_translations(dry_run=True, limit=10)
        self.assertEqual(report["mode"], "dry-run-translate-summaries")
        self.assertEqual(report["selected"], 1)
        self.assertEqual(report["records"][0]["action"], "would_translate")

    def test_apply_success_writes_translation(self):
        fake = _FakeTranslator(TranslationResult(True, text="聚氨酯弹性体在循环载荷下保持配位和相区。"))
        with patch.object(translation, "SessionLocal", self.SessionLocal), patch.object(translation, "_llm", return_value=fake), patch("papersentry.db_backup.create_consistent_backup", return_value={"backup": "test.bak", "integrity_check": "ok"}):
            report = backfill_summary_translations(dry_run=False, limit=1)
        self.assertEqual(report["translated"], 1)
        session = self.SessionLocal()
        try:
            article = session.query(Article).filter_by(title="Complete missing zh").first()
            self.assertIn("聚氨酯", article.summary_zh)
        finally:
            session.close()

    def test_title_translation_dry_run_does_not_call_backend_or_write(self):
        with patch.object(translation, "SessionLocal", self.SessionLocal), patch.object(
            translation, "_translate_titles_google"
        ) as google, patch("papersentry.db_backup.create_consistent_backup") as backup:
            report = backfill_title_translations(dry_run=True, limit=2)
        self.assertEqual(report["mode"], "dry-run-translate-titles")
        self.assertEqual(report["selected"], 2)
        google.assert_not_called()
        backup.assert_not_called()
        session = self.SessionLocal()
        try:
            self.assertEqual(session.query(Article).filter(Article.title_zh != "").count(), 0)
        finally:
            session.close()

    def test_title_translation_apply_creates_backup_and_writes(self):
        fake = SimpleNamespace(available=False)
        with patch.object(translation, "SessionLocal", self.SessionLocal), patch.object(
            translation, "_llm", return_value=fake
        ), patch.object(
            translation, "_translate_titles_google", side_effect=lambda titles: ["ZH title" for _ in titles]
        ), patch(
            "papersentry.db_backup.create_consistent_backup",
            return_value={"backup": "title.bak", "integrity_check": "ok"},
        ) as backup, patch("builtins.print"):
            report = backfill_title_translations(dry_run=False, limit=1)
        backup.assert_called_once_with("before-title-translation")
        self.assertEqual(report["translated"], 1)
        session = self.SessionLocal()
        try:
            self.assertEqual(session.query(Article).filter(Article.title_zh == "ZH title").count(), 1)
        finally:
            session.close()

    def test_apply_failure_keeps_existing_translation_when_forced(self):
        fake = _FakeTranslator(TranslationResult(False, error_type="timeout", message="translation request timed out"))
        with patch.object(translation, "SessionLocal", self.SessionLocal), patch.object(translation, "_llm", return_value=fake), patch("papersentry.db_backup.create_consistent_backup", return_value={"backup": "test.bak", "integrity_check": "ok"}):
            report = backfill_summary_translations(dry_run=False, force=True, limit=10)
        self.assertEqual(report["failed"], 2)
        session = self.SessionLocal()
        try:
            article = session.query(Article).filter_by(title="Already translated").first()
            self.assertEqual(article.summary_zh, "旧译文")
        finally:
            session.close()

    def test_llm_result_reports_empty_translation(self):
        with patch.object(translation.settings, "TRANSLATE_BASE_URL", "https://example.test/v1"), patch.object(translation.settings, "TRANSLATE_API_KEY", "secret"), patch.object(translation.settings, "TRANSLATE_FORMAT", "openai"), patch.object(LLMTranslator, "_translate_openai", return_value=""):
            result = LLMTranslator().translate_text_result(SUMMARY, "translate")
        self.assertFalse(result.ok)
        self.assertEqual(result.error_type, "empty_translation")

TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "papersentry" / "templates"
TEMPLATE_ENV = Environment(
    loader=FileSystemLoader(TEMPLATES_DIR),
    autoescape=select_autoescape(["html", "xml"]),
)


def _request(path="/"):
    return SimpleNamespace(url=SimpleNamespace(path=path))


def _article(*, summary_zh="", summary=SUMMARY, abstract_quality="complete"):
    return SimpleNamespace(
        id=1,
        feed_id=1,
        title="English source title",
        title_zh="",
        link="https://example.test/article",
        image_url="",
        feed=SimpleNamespace(title="Test Feed"),
        published_at=None,
        doi="",
        status="unread",
        starred=False,
        final_score=9.1,
        relevance_score=8.8,
        preference_score=7.7,
        journal_priority_score=6.6,
        reason="",
        rss_summary="",
        abstract_source="rss",
        abstract_error="",
        abstract_quality=abstract_quality,
        first_author="",
        second_author="",
        last_author="",
        last_author_is_corresponding=False,
        matched_keywords="",
        raw_json=None,
        summary=summary,
        summary_zh=summary_zh,
    )


def _dashboard_stats(article):
    return SimpleNamespace(
        last_refresh=None,
        today_articles=1,
        unread=1,
        high_related=1,
        starred=0,
        today_published=0,
        read=0,
        ignored=0,
        total_feeds=1,
        failed_feeds=0,
        limited_feeds_count=0,
        today_unread=[article],
        error_feeds=[],
        limited_feeds=[],
    )


class TranslationUITests(unittest.TestCase):
    def render(self, template_name, **context):
        context.setdefault("request", _request())
        return TEMPLATE_ENV.get_template(template_name).render(**context)

    def test_dashboard_prefers_chinese_summary_without_stacking_english(self):
        article = _article(summary_zh="中文摘要", summary="English abstract should not appear here.")
        html = self.render("dashboard.html", stats=_dashboard_stats(article))
        soup = BeautifulSoup(html, "html.parser")

        summary = soup.select_one(".editorial-summary").get_text(" ", strip=True)
        self.assertEqual(summary, "中文摘要")
        self.assertNotIn("English abstract", summary)

    def test_feed_detail_prefers_chinese_summary_without_stacking_english(self):
        article = _article(summary_zh="中文摘要", summary="English abstract should not appear here.")
        feed = SimpleNamespace(id=1, title="Test Feed", category="ACS", url="https://example.test/rss", last_checked_at=None, last_error="")
        stats = SimpleNamespace(total=1, unread=1, read=0, ignored=0, starred=0)
        html = self.render(
            "feed_detail.html",
            feed=feed,
            stats=stats,
            articles=[article],
            filter="all",
            sort="score",
            fallback=None,
            error_info=None,
        )
        soup = BeautifulSoup(html, "html.parser")

        summary = soup.select_one(".article-summary").get_text(" ", strip=True)
        self.assertEqual(summary, "中文摘要")
        self.assertNotIn("English abstract", summary)

    def test_article_detail_with_chinese_summary_collapses_english(self):
        article = _article(summary_zh="中文摘要", summary="English abstract remains collapsible.")
        feed = SimpleNamespace(id=1, title="Test Feed", category="ACS")
        html = self.render("article_detail.html", request=_request("/article/1"), article=article, feed=feed, actions=[])
        soup = BeautifulSoup(html, "html.parser")

        self.assertEqual(soup.select_one("#summary-zh").get_text(" ", strip=True), "中文摘要")
        details = soup.select_one("details.summary-en-details")
        self.assertIsNotNone(details)
        self.assertFalse(details.has_attr("open"))
        self.assertIsNone(soup.select_one("#translate-summary-button"))

    def test_article_detail_missing_chinese_complete_summary_shows_translate_button(self):
        article = _article(summary_zh="", summary="Complete English abstract.", abstract_quality="complete")
        feed = SimpleNamespace(id=1, title="Test Feed", category="ACS")
        html = self.render("article_detail.html", request=_request("/article/1"), article=article, feed=feed, actions=[])
        soup = BeautifulSoup(html, "html.parser")

        button = soup.select_one("#translate-summary-button")
        self.assertIsNotNone(button)
        self.assertEqual(button.get_text(" ", strip=True), "翻译摘要")
        self.assertTrue(soup.select_one("details.summary-en-details").has_attr("open"))

    def test_translate_summary_error_response_redacts_backend_details(self):
        from papersentry import web

        secret = "sk-test-secret"
        base_url = "https://translator.example.test/v1"
        article = SimpleNamespace(summary=SUMMARY, abstract_quality="complete")

        class FakeDB:
            def query(self, _model):
                return self

            def filter_by(self, **_kwargs):
                return self

            def first(self):
                return article

            def commit(self):
                raise AssertionError("commit should not run on translation failure")

        with patch(
            "papersentry.translation.translate_summary_with_audit",
            return_value=TranslationResult(
                False,
                error_type="request_error",
                message=f"request failed with {secret} at {base_url}",
            ),
        ):
            response = asyncio.run(web.translate_article_summary(1, db=FakeDB()))

        body = response.body.decode("utf-8")
        payload = json.loads(body)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(payload["message"], "摘要翻译失败。")
        self.assertNotIn(secret, body)
        self.assertNotIn(base_url, body)



class DashboardTodayUnreadTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        self.SessionLocal = sessionmaker(
            autocommit=False,
            autoflush=False,
            bind=engine,
            expire_on_commit=False,
        )
        Base.metadata.create_all(bind=engine)
        self.session = self.SessionLocal()
        feed = Feed(title="Today Feed", category="General", url="https://example.test/today")
        self.session.add(feed)
        self.session.flush()
        now = now_local_naive()
        base = {
            "feed_id": feed.id,
            "link": "https://example.test/",
            "summary": "",
            "image_url": "",
            "abstract_quality": "missing",
            "created_at": now,
            "updated_at": now,
        }
        self.session.add_all([
            Article(**base, title="Higher relevance", guid="today-high", status="unread", content_kind="article", relevance_score=9.0, final_score=9.0),
            Article(**base, title="Lower relevance", guid="today-low", status="unread", content_kind="article", relevance_score=3.0, final_score=20.0),
            Article(**{**base, "created_at": now - timedelta(days=1)}, title="Old unread", guid="old", status="unread", content_kind="article", relevance_score=99.0),
            Article(**base, title="Already read", guid="read", status="read", content_kind="article", relevance_score=99.0),
            Article(**base, title="Issue notice", guid="issue", status="unread", content_kind="issue", relevance_score=99.0),
        ])
        self.session.commit()

    def tearDown(self):
        self.session.close()

    def test_dashboard_returns_all_today_unread_articles_by_relevance(self):
        from papersentry import web

        rows = web._get_dashboard_stats(self.session)["today_unread"]

        self.assertEqual([article.title for article in rows], ["Higher relevance", "Lower relevance"])
        self.assertEqual(rows[0].summary, "")
        self.assertEqual(rows[0].image_url, "")


    def test_zero_scores_are_ranked_in_memory_without_database_write(self):
        from papersentry import web

        for article in self.session.query(Article).filter(
            Article.title.in_(["Higher relevance", "Lower relevance"])
        ):
            article.relevance_score = 0.0
            article.final_score = 0.0
        self.session.commit()

        def relevance(title, _summary):
            return (8.0 if title == "Lower relevance" else 2.0, "", "")

        with patch.object(web, "compute_relevance_score", side_effect=relevance):
            rows = web._get_dashboard_stats(self.session)["today_unread"]

        self.assertEqual([article.title for article in rows], ["Lower relevance", "Higher relevance"])
        self.assertEqual(rows[0].dashboard_relevance_score, 8.0)
        self.session.expire_all()
        stored = self.session.query(Article).filter_by(title="Lower relevance").one()
        self.assertEqual(stored.relevance_score, 0.0)


class NewArticlePostprocessTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        self.SessionLocal = sessionmaker(
            autocommit=False,
            autoflush=False,
            bind=engine,
            expire_on_commit=False,
        )
        Base.metadata.create_all(bind=engine)
        session = self.SessionLocal()
        feed = Feed(title="Postprocess Feed", category="General", url="https://example.test/postprocess")
        session.add(feed)
        session.flush()
        article = Article(
            feed_id=feed.id,
            title="New article",
            link="https://example.test/new",
            guid="new",
            summary=SUMMARY,
            abstract_quality="complete",
            content_kind="article",
            status="unread",
        )
        session.add(article)
        session.commit()
        self.article_id = article.id
        session.close()

    def test_postprocess_backs_up_scores_then_translates_only_new_ids(self):
        events = []

        @contextmanager
        def sessions():
            session = self.SessionLocal()
            try:
                yield session
                session.commit()
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()

        def backup(_label):
            events.append("backup")
            return {"backup": "test.bak"}

        def score(article, _session):
            events.append("score")
            article.relevance_score = 7.5
            article.final_score = 7.5

        def titles(**kwargs):
            events.append("titles")
            self.assertEqual(kwargs["article_ids"], [self.article_id])
            self.assertFalse(kwargs["dry_run"])
            self.assertFalse(kwargs["create_backup"])
            return {"selected": 1, "translated": 1, "failed": 0, "records": []}

        def summaries(**kwargs):
            events.append("summaries")
            self.assertEqual(kwargs["article_ids"], [self.article_id])
            self.assertFalse(kwargs["dry_run"])
            self.assertFalse(kwargs["create_backup"])
            return {
                "selected": 1,
                "translated": 0,
                "failed": 1,
                "records": [{"message": "secret https://backend.example/v1"}],
            }

        with patch.object(parser, "get_session", sessions), patch(
            "papersentry.db_backup.create_consistent_backup", side_effect=backup
        ), patch("papersentry.scorer.score_article", side_effect=score), patch(
            "papersentry.translation.backfill_title_translations", side_effect=titles
        ), patch(
            "papersentry.translation.backfill_summary_translations", side_effect=summaries
        ):
            report = parser._postprocess_new_articles([self.article_id, self.article_id])

        self.assertEqual(events, ["backup", "score", "titles", "summaries"])
        self.assertEqual(report["articles"], 1)
        self.assertEqual(report["summaries"]["failed"], 1)
        self.assertNotIn("secret", json.dumps(report))
        self.assertNotIn("backend.example", json.dumps(report))
if __name__ == "__main__":
    unittest.main()
