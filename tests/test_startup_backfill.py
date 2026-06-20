from __future__ import annotations

import sys
import unittest
from unittest.mock import call, patch

from papersentry import startup_backfill, web
from papersentry.__main__ import main


class StartupBackfillWorkflowTests(unittest.TestCase):
    def test_dry_run_uses_frozen_batches_without_backup(self):
        progress = []
        abstract_reports = [
            {
                "checked": 2,
                "failures": 0,
                "stats": {"would_change": 1, "unchanged": 1},
                "source": {"openalex": 1},
            },
            {
                "checked": 1,
                "failures": 0,
                "stats": {"not_found": 1},
                "source": {"none": 1},
            },
        ]
        toc_reports = [
            {"checked": 2, "stats": {"would_fill": 1, "not_found": 1}},
        ]
        with patch.object(
            startup_backfill.settings,
            "STARTUP_BACKFILL_CAMOUFOX_ENABLED",
            False,
        ), patch.object(
            startup_backfill,
            "_snapshot_candidates",
            return_value=([3, 2, 1], [3, 2]),
        ), patch.object(
            startup_backfill,
            "_snapshot_title_translation_candidates",
            return_value=[3, 2],
        ), patch.object(
            startup_backfill,
            "_snapshot_summary_translation_candidates",
            side_effect=[[3], [3]],
        ), patch.object(
            startup_backfill,
            "enrich_abstracts_bounded",
            side_effect=abstract_reports,
        ) as abstracts, patch.object(
            startup_backfill,
            "_backfill_toc_ids",
            side_effect=toc_reports,
        ) as toc, patch.object(
            startup_backfill,
            "backfill_title_translations",
            return_value={"selected": 2, "translated": 0, "failed": 0, "records": [{"action": "would_translate"}, {"action": "would_translate"}]},
        ) as titles, patch.object(
            startup_backfill,
            "backfill_summary_translations",
            return_value={"selected": 1, "translated": 0, "failed": 0, "records": [{"action": "would_translate"}]},
        ) as summaries, patch(
            "papersentry.db_backup.create_consistent_backup",
        ) as backup:
            report = startup_backfill.run_startup_backfill(
                dry_run=True,
                max_articles=3,
                batch_size=2,
                workers=1,
                progress=progress.append,
            )

        self.assertEqual(report["mode"], "dry-run-startup-backfill")
        backup.assert_not_called()
        self.assertEqual(abstracts.call_count, 2)
        self.assertEqual(abstracts.call_args_list[0].kwargs["article_ids"], [3, 2])
        self.assertTrue(abstracts.call_args_list[0].kwargs["dry_run"])
        toc.assert_called_once_with([3, 2], dry_run=True, workers=1)
        titles.assert_called_once_with(article_ids=[3, 2], workers=1, dry_run=True, create_backup=False)
        summaries.assert_called_once_with(article_ids=[3], workers=1, dry_run=True, create_backup=False)
        self.assertEqual(report["abstracts"]["processed"], 3)
        self.assertEqual(report["toc"]["processed"], 2)
        self.assertEqual(report["titles"]["processed"], 2)
        self.assertEqual(report["summary_translations"]["processed"], 1)
        self.assertEqual([event["stage"] for event in progress], ["abstracts", "abstracts", "toc", "titles", "summary_translations"])
        self.assertFalse(report["browser_fallback_used"])

    def test_apply_creates_one_backup_before_batches(self):
        with patch.object(
            startup_backfill.settings,
            "STARTUP_BACKFILL_CAMOUFOX_ENABLED",
            False,
        ), patch.object(
            startup_backfill,
            "_snapshot_candidates",
            return_value=([1], [1]),
        ), patch.object(
            startup_backfill,
            "_snapshot_title_translation_candidates",
            return_value=[1],
        ), patch.object(
            startup_backfill,
            "_snapshot_summary_translation_candidates",
            side_effect=[[1], [1]],
        ), patch.object(
            startup_backfill,
            "enrich_abstracts_bounded",
            return_value={
                "checked": 1,
                "failures": 0,
                "stats": {"changed": 1},
                "source": {"crossref": 1},
            },
        ) as abstracts, patch.object(
            startup_backfill,
            "_backfill_toc_ids",
            return_value={"checked": 1, "stats": {"filled": 1}},
        ) as toc, patch.object(
            startup_backfill,
            "backfill_title_translations",
            return_value={"selected": 1, "translated": 1, "failed": 0, "records": [{"action": "translated"}]},
        ) as titles, patch.object(
            startup_backfill,
            "backfill_summary_translations",
            return_value={"selected": 1, "translated": 1, "failed": 0, "records": [{"action": "translated"}]},
        ) as summaries, patch(
            "papersentry.db_backup.create_consistent_backup",
            return_value={"backup": "test.bak", "integrity_check": "ok"},
        ) as backup:
            report = startup_backfill.run_startup_backfill(
                dry_run=False,
                max_articles=1,
                batch_size=1,
                workers=1,
            )

        backup.assert_called_once_with("before-startup-backfill")
        self.assertFalse(abstracts.call_args.kwargs["dry_run"])
        toc.assert_called_once_with([1], dry_run=False, workers=1)
        titles.assert_called_once_with(article_ids=[1], workers=1, dry_run=False, create_backup=False)
        summaries.assert_called_once_with(article_ids=[1], workers=1, dry_run=False, create_backup=False)
        self.assertEqual(report["backup"]["integrity_check"], "ok")

    def test_explicit_camoufox_fallback_runs_after_standard_stages(self):
        progress = []
        with patch.object(
            startup_backfill,
            "_snapshot_candidates",
            return_value=([3], [3]),
        ), patch.object(
            startup_backfill,
            "_snapshot_title_translation_candidates",
            return_value=[],
        ), patch.object(
            startup_backfill,
            "_snapshot_summary_translation_candidates",
            side_effect=[[], []],
        ), patch.object(
            startup_backfill,
            "enrich_abstracts_bounded",
            return_value={"checked": 1, "failures": 0, "stats": {"not_found": 1}, "source": {"none": 1}},
        ), patch.object(
            startup_backfill,
            "_backfill_toc_ids",
            return_value={"checked": 1, "stats": {"not_found": 1}},
        ), patch.object(
            startup_backfill,
            "_snapshot_browser_fallback_candidates",
            return_value=[3],
        ) as snapshot_browser, patch.object(
            startup_backfill,
            "discover_browser_metadata",
            return_value={
                "checked": 1,
                "stats": {"access_restricted": 1},
                "source": {"none": 1},
                "records": [{"article_id": 3, "status": "access_restricted"}],
            },
        ) as browser, patch.object(
            startup_backfill,
            "backfill_title_translations",
            return_value={"selected": 0, "translated": 0, "failed": 0, "records": []},
        ), patch.object(
            startup_backfill,
            "backfill_summary_translations",
            return_value={"selected": 0, "translated": 0, "failed": 0, "records": []},
        ):
            report = startup_backfill.run_startup_backfill(
                dry_run=True,
                max_articles=3,
                batch_size=1,
                workers=1,
                progress=progress.append,
                camoufox_fallback=True,
                camoufox_limit=1,
            )

        snapshot_browser.assert_called_once_with([3], 1)
        browser.assert_called_once_with(
            article_ids=[3],
            limit=1,
            dry_run=True,
            workers=1,
            batch_size=1,
            create_backup=False,
        )
        self.assertTrue(report["browser_fallback_used"])
        self.assertEqual(report["browser"]["processed"], 1)
        self.assertIn("browser", [event["stage"] for event in progress])



class _FakeBackgroundTasks:
    def __init__(self):
        self.tasks = []

    def add_task(self, function, *args, **kwargs):
        self.tasks.append((function, args, kwargs))


class StartupBackfillWebTests(unittest.TestCase):
    def setUp(self):
        self.original_state = web._startup_backfill_state()
        with web._STARTUP_BACKFILL_LOCK:
            web._STARTUP_BACKFILL_STATE.update({
                "status": "idle",
                "stage": "",
                "processed": 0,
                "total": 0,
                "stats": {},
                "error": "",
                "backup": None,
            })

    def tearDown(self):
        with web._STARTUP_BACKFILL_LOCK:
            web._STARTUP_BACKFILL_STATE.clear()
            web._STARTUP_BACKFILL_STATE.update(self.original_state)

    def test_scheduler_queues_only_once_per_web_session(self):
        tasks = _FakeBackgroundTasks()
        with patch.object(web.settings, "STARTUP_BACKFILL_ENABLED", True):
            web._schedule_startup_backfill(tasks)
            web._schedule_startup_backfill(tasks)

        self.assertEqual(len(tasks.tasks), 1)
        self.assertEqual(web._startup_backfill_state()["status"], "queued")

    def test_background_task_sums_all_report_sections(self):
        report = {
            "abstracts": {"processed": 2, "total": 3, "stats": {"filled": 2}},
            "toc": {"processed": 1, "total": 2, "stats": {"filled": 1}},
            "browser": {"processed": 1, "total": 1, "stats": {"access_restricted": 1}},
            "titles": {"processed": 4, "total": 4, "stats": {"translated": 4}},
            "summary_translations": {"processed": 5, "total": 6, "stats": {"translated": 5}},
            "backup": {"backup": "test.bak"},
        }
        with patch("papersentry.startup_backfill.run_startup_backfill", return_value=report):
            web._run_startup_backfill_task()

        state = web._startup_backfill_state()
        self.assertEqual(state["status"], "complete")
        self.assertEqual(state["processed"], 13)
        self.assertEqual(state["total"], 16)
        self.assertIn("browser", state["stats"])
        self.assertIn("summary_translations", state["stats"])

    def test_background_error_redacts_backend_details(self):
        secret = "test-startup-secret"
        base_url = "https://translator.example.test/v1"
        with patch(
            "papersentry.startup_backfill.run_startup_backfill",
            side_effect=RuntimeError(f"{secret} {base_url}"),
        ):
            web._run_startup_backfill_task()

        state = web._startup_backfill_state()
        self.assertEqual(state["status"], "error")
        self.assertEqual(state["error"], "RuntimeError")
        self.assertNotIn(secret, str(state))
        self.assertNotIn(base_url, str(state))


    def test_dashboard_script_has_translation_stage_labels(self):
        template = (web.TEMPLATES_DIR / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("titles", template)
        self.assertIn("browser", template)
        self.assertIn("summary_translations", template)

    def test_cli_defaults_to_dry_run(self):
        with patch.object(
            sys,
            "argv",
            ["papersentry", "startup-backfill", "--limit", "3"],
        ), patch(
            "papersentry.startup_backfill.run_startup_backfill",
            return_value={"mode": "dry-run-startup-backfill"},
        ) as run, patch("builtins.print"):
            main()

        self.assertTrue(run.call_args.kwargs["dry_run"])
        self.assertEqual(run.call_args.kwargs["max_articles"], 3)

    def test_cli_with_camoufox_passes_explicit_flags(self):
        with patch.object(
            sys,
            "argv",
            ["papersentry", "startup-backfill", "--limit", "3", "--with-camoufox", "--camoufox-limit", "2"],
        ), patch(
            "papersentry.startup_backfill.run_startup_backfill",
            return_value={"mode": "dry-run-startup-backfill"},
        ) as run, patch("builtins.print"):
            main()

        self.assertTrue(run.call_args.kwargs["dry_run"])
        self.assertTrue(run.call_args.kwargs["camoufox_fallback"])
        self.assertEqual(run.call_args.kwargs["camoufox_limit"], 2)


if __name__ == "__main__":
    unittest.main()
