from types import SimpleNamespace
import sys
import unittest
from unittest.mock import call, patch

from papersentry import abstract_resolver, parser
from papersentry.models import Feed
from papersentry.web import templates


class _FakeResponse:
    def __init__(self, status_code=200, payload=None, headers=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.headers = headers or {}
        self.closed = False

    def close(self):
        self.closed = True

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


class _FakeSession:
    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls = []

    def get(self, endpoint, params=None, timeout=None, allow_redirects=None):
        self.calls.append({
            "endpoint": endpoint,
            "params": params,
            "timeout": timeout,
            "allow_redirects": allow_redirects,
        })
        return self.responses.pop(0)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _request(path="/"):
    return SimpleNamespace(url=SimpleNamespace(path=path))


class RssProxyAndCrossrefTests(unittest.TestCase):
    def test_http_sessions_respect_system_proxy_toggle(self):
        with patch.object(parser.settings, "IGNORE_SYSTEM_PROXY", True), patch.object(
            abstract_resolver.settings, "IGNORE_SYSTEM_PROXY", True
        ):
            rss_session = parser._make_request_session()
            resolver_session = abstract_resolver._make_http_session()
            try:
                self.assertFalse(rss_session.trust_env)
                self.assertFalse(resolver_session.trust_env)
            finally:
                rss_session.close()
                resolver_session.close()

        with patch.object(parser.settings, "IGNORE_SYSTEM_PROXY", False), patch.object(
            abstract_resolver.settings, "IGNORE_SYSTEM_PROXY", False
        ):
            rss_session = parser._make_request_session()
            resolver_session = abstract_resolver._make_http_session()
            try:
                self.assertTrue(rss_session.trust_env)
                self.assertTrue(resolver_session.trust_env)
            finally:
                rss_session.close()
                resolver_session.close()

    def test_crossref_fallback_honors_retry_after_and_global_interval(self):
        fake_session = _FakeSession([
            _FakeResponse(429, headers={"Retry-After": "0.25"}),
            _FakeResponse(200, payload={"message": {"items": []}}),
        ])
        original_last = parser._CROSSREF_FALLBACK_LAST_REQUEST
        parser._CROSSREF_FALLBACK_LAST_REQUEST = 0.0
        try:
            with patch.object(parser.settings, "CROSSREF_MIN_INTERVAL", 1.0), patch.object(
                parser.settings, "REQUEST_TIMEOUT", 9
            ), patch.object(parser.time, "monotonic", side_effect=[100.0, 100.0, 100.2, 100.2]), patch.object(
                parser.time, "sleep"
            ) as sleep:
                response = parser._crossref_fallback_get(
                    fake_session,
                    "https://api.crossref.org/journals/0000-0000/works",
                    {"rows": 5},
                )

            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(fake_session.calls), 2)
            self.assertTrue(fake_session.responses == [])
            self.assertEqual(fake_session.calls[0]["timeout"], 9)
            sleep.assert_has_calls([call(0.25), call(0.7999999999999972)])
        finally:
            parser._CROSSREF_FALLBACK_LAST_REQUEST = original_last

    def test_crossref_rss_fallback_adds_polite_mailto_and_normalizes_entries(self):
        payload = {
            "message": {
                "items": [
                    {
                        "DOI": "10.1021/example.1",
                        "URL": "https://doi.org/10.1021/example.1",
                        "title": ["A Crossref fallback article"],
                        "abstract": "<jats:p>Crossref abstract text.</jats:p>",
                        "published": {"date-parts": [[2026, 6, 20]]},
                    }
                ]
            }
        }
        fake_session = _FakeSession()
        with patch.object(parser.settings, "CROSSREF_MAILTO", "ops@example.test"), patch.object(
            parser, "_make_request_session", return_value=fake_session
        ), patch.object(parser, "_crossref_fallback_get", return_value=_FakeResponse(200, payload=payload)) as get:
            entries = parser._fetch_crossref_entries(
                Feed(title="ACS Feed", url="https://example.test/rss"),
                {"provider": "crossref", "issn": "1520-5835"},
            )

        params = get.call_args.args[2]
        self.assertEqual(params["mailto"], "ops@example.test")
        self.assertEqual(entries[0]["_papersentry_source"], "crossref")
        self.assertEqual(entries[0]["doi"], "10.1021/example.1")
        self.assertEqual(entries[0]["published"], "2026-06-20")


class DryRunCliTests(unittest.TestCase):
    def test_repair_abstracts_cli_defaults_to_dry_run(self):
        from papersentry import __main__ as cli

        with patch.object(sys, "argv", ["papersentry", "repair-abstracts", "--batch-size", "7"]), patch(
            "papersentry.abstract_workflow.repair_offline_abstracts",
            return_value={"mode": "dry-run-offline-repair"},
        ) as repair, patch("papersentry.abstract_workflow.print_json_report"):
            cli.main()

        self.assertTrue(repair.call_args.kwargs["dry_run"])
        self.assertEqual(repair.call_args.kwargs["batch_size"], 7)

    def test_translate_summaries_cli_defaults_to_dry_run(self):
        from papersentry import __main__ as cli

        with patch.object(sys, "argv", ["papersentry", "translate-summaries", "--limit", "3"]), patch(
            "papersentry.translation.backfill_summary_translations",
            return_value={"mode": "dry-run-translate-summaries"},
        ) as translate, patch("papersentry.abstract_workflow.print_json_report"):
            cli.main()

        self.assertTrue(translate.call_args.kwargs["dry_run"])
        self.assertEqual(translate.call_args.kwargs["limit"], 3)

    def test_translate_titles_cli_defaults_to_dry_run(self):
        from papersentry import __main__ as cli

        with patch.object(sys, "argv", ["papersentry", "translate-titles", "--limit", "3"]), patch(
            "papersentry.translation.backfill_title_translations",
            return_value={"mode": "dry-run-translate-titles"},
        ) as translate, patch("papersentry.abstract_workflow.print_json_report"):
            cli.main()

        self.assertTrue(translate.call_args.kwargs["dry_run"])
        self.assertEqual(translate.call_args.kwargs["limit"], 3)


class SummaryZhUiTests(unittest.TestCase):
    def test_dashboard_today_unread_prefers_summary_zh(self):
        article = SimpleNamespace(
            id=1,
            title="English title",
            title_zh="",
            summary="EN summary should not be shown",
            summary_zh="ZH summary preferred",
            image_url="",
            feed=SimpleNamespace(title="Test Feed"),
            published_at=None,
            final_score=9.2,
            relevance_score=8.7,
            link="https://example.test/article",
        )
        stats = SimpleNamespace(
            last_refresh=None,
            today_articles=1,
            unread=1,
            high_related=1,
            starred=0,
            today_published=1,
            read=0,
            ignored=0,
            total_feeds=1,
            failed_feeds=0,
            limited_feeds_count=0,
            today_unread=[article],
            error_feeds=[],
            limited_feeds=[],
        )

        html = templates.env.get_template("dashboard.html").render(
            request=_request("/"),
            stats=stats,
            now=None,
        )
        self.assertIn("ZH summary preferred", html)
        self.assertNotIn("EN summary should not be shown", html)

    def test_feed_detail_prefers_summary_zh_in_article_list(self):
        feed = SimpleNamespace(
            id=1,
            title="Test Feed",
            category="ACS Publications",
            url="https://example.test/rss",
            last_checked_at=None,
            last_error="",
        )
        article = SimpleNamespace(
            id=1,
            title="English title",
            title_zh="",
            summary="EN feed summary should not be shown",
            summary_zh="ZH feed summary preferred",
            rss_summary="RSS fallback should not be shown",
            image_url="",
            status="unread",
            starred=False,
            final_score=8.5,
            relevance_score=7.0,
            preference_score=1.0,
            journal_priority_score=0.5,
            reason="",
            published_at=None,
            doi="10.1021/example.1",
            abstract_source="rss:structured",
            link="https://example.test/article",
        )
        html = templates.env.get_template("feed_detail.html").render(
            request=_request("/feed/1"),
            feed=feed,
            stats=SimpleNamespace(total=1, unread=1, read=0, ignored=0, starred=0),
            error_info=None,
            fallback={},
            articles=[article],
            filter="all",
            sort="newest",
        )
        self.assertIn("ZH feed summary preferred", html)
        self.assertNotIn("EN feed summary should not be shown", html)
        self.assertNotIn("RSS fallback should not be shown", html)


if __name__ == "__main__":
    unittest.main()
