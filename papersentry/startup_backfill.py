"""Session-scoped background completion for article metadata and translations."""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Callable

from sqlalchemy import or_

from .abstract_workflow import discover_browser_metadata, enrich_abstracts_bounded
from .config import settings
from .db import SessionLocal
from .models import Article
from .page_toc_workflow import resolve_official_page_toc
from .parser import discover_remote_toc_image
from .time_utils import now_local_naive
from .toc_workflow import (
    _make_http_session as make_aaas_http_session,
    _write_cache,
    is_science_advances_doi,
    resolve_aaas_toc_image,
)
from .translation import backfill_summary_translations, backfill_title_translations


ProgressCallback = Callable[[dict], None]


@dataclass(slots=True)
class _TocInput:
    id: int
    title: str
    doi: str
    link: str


def _chunks(values: list[int], size: int):
    size = max(1, size)
    for offset in range(0, len(values), size):
        yield values[offset:offset + size]


def _query_ids(query, max_articles: int) -> list[int]:
    return [int(row[0]) for row in query.order_by(Article.id.desc()).limit(max_articles).all()]


def _unique_ids(*groups: list[int]) -> list[int]:
    seen: set[int] = set()
    result: list[int] = []
    for group in groups:
        for value in group:
            article_id = int(value)
            if article_id not in seen:
                seen.add(article_id)
                result.append(article_id)
    return result


def _snapshot_candidates(max_articles: int) -> tuple[list[int], list[int]]:
    session = SessionLocal()
    try:
        abstract_ids = _query_ids(
            session.query(Article.id).filter(
                Article.content_kind == "article",
                or_(
                    Article.summary == "",
                    Article.summary.is_(None),
                    Article.abstract_quality != "complete",
                    Article.abstract_source.in_(
                        ["", "none", "content", "summary", "description", "page_description"]
                    ),
                ),
            ),
            max_articles,
        )
        toc_ids = _query_ids(
            session.query(Article.id).filter(
                Article.content_kind == "article",
                or_(Article.image_url == "", Article.image_url.is_(None)),
            ),
            max_articles,
        )
        return abstract_ids, toc_ids
    finally:
        session.close()


def _snapshot_title_translation_candidates(max_articles: int) -> list[int]:
    session = SessionLocal()
    try:
        return _query_ids(
            session.query(Article.id).filter(
                Article.content_kind == "article",
                or_(Article.title_zh == "", Article.title_zh.is_(None)),
            ),
            max_articles,
        )
    finally:
        session.close()


def _snapshot_summary_translation_candidates(max_articles: int) -> list[int]:
    session = SessionLocal()
    try:
        return _query_ids(
            session.query(Article.id).filter(
                Article.content_kind == "article",
                Article.summary != "",
                Article.summary.isnot(None),
                Article.abstract_quality == "complete",
                or_(Article.summary_zh == "", Article.summary_zh.is_(None)),
            ),
            max_articles,
        )
    finally:
        session.close()


def _snapshot_browser_fallback_candidates(source_ids: list[int], max_articles: int) -> list[int]:
    if not source_ids or max_articles <= 0:
        return []
    session = SessionLocal()
    try:
        return _query_ids(
            session.query(Article.id).filter(
                Article.id.in_([int(article_id) for article_id in source_ids]),
                Article.content_kind == "article",
                Article.doi.startswith("10.1021/"),
                or_(
                    Article.summary == "",
                    Article.summary.is_(None),
                    Article.abstract_quality != "complete",
                    Article.image_url == "",
                    Article.image_url.is_(None),
                ),
            ),
            max_articles,
        )
    finally:
        session.close()


def _resolve_toc(item: _TocInput) -> dict:
    errors: list[str] = []
    if "sciencedirect.com/science/article/pii/" in item.link:
        image_url = discover_remote_toc_image(item.link)
        if image_url:
            return {
                "image_url": image_url,
                "source": "publisher_cdn:sciencedirect",
                "error": "",
            }
        errors.append("ScienceDirect CDN candidates unavailable")

    if is_science_advances_doi(item.doi):
        with make_aaas_http_session() as session:
            result = resolve_aaas_toc_image(item.doi, session=session)
        if result.get("image_url"):
            result["source"] = "europe_pmc:science_advances:first_figure"
            return result
        if result.get("error"):
            errors.append(str(result["error"]))

    result = resolve_official_page_toc(item.link, item.title, item.doi)
    if result.get("image_url"):
        return result
    if result.get("error"):
        errors.append(str(result["error"]))
    return {
        "image_url": "",
        "source": "",
        "error": "; ".join(errors)[:2000],
    }


def _backfill_toc_ids(
    article_ids: list[int],
    *,
    dry_run: bool,
    workers: int,
) -> dict:
    session = SessionLocal()
    try:
        rows = session.query(Article).filter(Article.id.in_(article_ids)).all()
        inputs = [
            _TocInput(
                id=row.id,
                title=row.title or "",
                doi=row.doi or "",
                link=row.link or "",
            )
            for row in rows
        ]
    finally:
        session.close()

    resolved: dict[int, dict] = {}
    with ThreadPoolExecutor(max_workers=max(1, min(workers, 4))) as executor:
        futures = {executor.submit(_resolve_toc, item): item.id for item in inputs}
        for future in as_completed(futures):
            article_id = futures[future]
            try:
                resolved[article_id] = future.result()
            except Exception as exc:
                resolved[article_id] = {
                    "image_url": "",
                    "source": "",
                    "error": f"resolver_error: {type(exc).__name__}: {exc}",
                }

    stats = Counter()
    records = []
    write_session = SessionLocal()
    try:
        articles = {
            row.id: row
            for row in write_session.query(Article).filter(
                Article.id.in_([item.id for item in inputs])
            ).all()
        }
        for item in inputs:
            result = resolved[item.id]
            article = articles[item.id]
            image_url = str(result.get("image_url") or "")
            action = "not_found"
            if image_url and not (article.image_url or ""):
                action = "would_fill" if dry_run else "filled"
                if not dry_run:
                    if result.get("_payload") and result.get("cache_path"):
                        _write_cache(result)
                    article.image_url = image_url
                    article.updated_at = now_local_naive()
            elif image_url:
                action = "already_present"
            stats[action] += 1
            records.append({
                "article_id": item.id,
                "title": item.title,
                "doi": item.doi,
                "action": action,
                "image_url": image_url,
                "source": result.get("source", ""),
                "error": str(result.get("error") or "")[:500],
            })
        if dry_run:
            write_session.rollback()
        else:
            write_session.commit()
    except Exception:
        write_session.rollback()
        raise
    finally:
        write_session.close()

    return {
        "checked": len(inputs),
        "stats": dict(stats),
        "records": records,
    }


def _record_stats(records: list[dict]) -> dict:
    return dict(Counter(str(record.get("action") or "unknown") for record in records))


def _emit(progress: ProgressCallback | None, stage: str, processed: int, total: int, stats: dict) -> None:
    if progress:
        progress({
            "stage": stage,
            "processed": processed,
            "total": total,
            "stats": stats,
        })


def run_startup_backfill(
    *,
    dry_run: bool = True,
    max_articles: int = 5000,
    batch_size: int = 10,
    workers: int = 2,
    progress: ProgressCallback | None = None,
    camoufox_fallback: bool | None = None,
    camoufox_limit: int | None = None,
) -> dict:
    """Attempt one frozen snapshot of missing metadata in bounded batches."""
    max_articles = max(1, min(int(max_articles), 5000))
    batch_size = max(1, min(int(batch_size), 25))
    workers = max(1, min(int(workers), 4))
    camoufox_enabled = (
        settings.STARTUP_BACKFILL_CAMOUFOX_ENABLED
        if camoufox_fallback is None
        else bool(camoufox_fallback)
    )
    camoufox_limit_value = max(
        0,
        min(int(settings.STARTUP_BACKFILL_CAMOUFOX_LIMIT if camoufox_limit is None else camoufox_limit), 10),
    )
    abstract_ids, toc_ids = _snapshot_candidates(max_articles)
    title_ids = _snapshot_title_translation_candidates(max_articles)
    initial_summary_ids = _snapshot_summary_translation_candidates(max_articles)

    backup = None
    if not dry_run and (abstract_ids or toc_ids or title_ids or initial_summary_ids):
        from .db_backup import create_consistent_backup

        backup = create_consistent_backup("before-startup-backfill")

    abstract_stats = Counter()
    abstract_sources = Counter()
    abstract_processed = 0
    abstract_failures = 0
    for batch in _chunks(abstract_ids, batch_size):
        report = enrich_abstracts_bounded(
            article_ids=batch,
            dry_run=dry_run,
            workers=workers,
            per_domain=1,
            batch_size=batch_size,
        )
        abstract_processed += int(report.get("checked") or 0)
        abstract_failures += int(report.get("failures") or 0)
        abstract_stats.update(report.get("stats") or {})
        abstract_sources.update(report.get("source") or {})
        _emit(progress, "abstracts", abstract_processed, len(abstract_ids), dict(abstract_stats))
    if not abstract_ids:
        _emit(progress, "abstracts", 0, 0, {})

    toc_stats = Counter()
    toc_processed = 0
    for batch in _chunks(toc_ids, batch_size):
        report = _backfill_toc_ids(
            batch,
            dry_run=dry_run,
            workers=workers,
        )
        toc_processed += int(report.get("checked") or 0)
        toc_stats.update(report.get("stats") or {})
        _emit(progress, "toc", toc_processed, len(toc_ids), dict(toc_stats))
    if not toc_ids:
        _emit(progress, "toc", 0, 0, {})

    browser_ids: list[int] = []
    browser_report: dict = {
        "mode": "disabled-browser-metadata" if not camoufox_enabled else ("dry-run-browser-metadata" if dry_run else "apply-browser-metadata"),
        "checked": 0,
        "stats": {},
        "source": {},
        "records": [],
    }
    if camoufox_enabled and camoufox_limit_value > 0:
        browser_ids = _snapshot_browser_fallback_candidates(
            _unique_ids(abstract_ids, toc_ids),
            camoufox_limit_value,
        )
        if browser_ids:
            browser_report = discover_browser_metadata(
                article_ids=browser_ids,
                limit=camoufox_limit_value,
                dry_run=dry_run,
                workers=1,
                batch_size=min(batch_size, max(1, camoufox_limit_value)),
                create_backup=False,
            )
        _emit(
            progress,
            "browser",
            int(browser_report.get("checked") or 0),
            len(browser_ids),
            dict(browser_report.get("stats") or {}),
        )

    title_report = backfill_title_translations(
        article_ids=title_ids,
        workers=workers,
        dry_run=dry_run,
        create_backup=False,
    )
    title_stats = _record_stats(title_report.get("records") or [])
    _emit(progress, "titles", int(title_report.get("selected") or 0), len(title_ids), title_stats)

    summary_ids = _snapshot_summary_translation_candidates(max_articles)
    summary_report = backfill_summary_translations(
        article_ids=summary_ids,
        workers=workers,
        dry_run=dry_run,
        create_backup=False,
    )
    summary_stats = _record_stats(summary_report.get("records") or [])
    _emit(
        progress,
        "summary_translations",
        int(summary_report.get("selected") or 0),
        len(summary_ids),
        summary_stats,
    )

    return {
        "mode": "dry-run-startup-backfill" if dry_run else "apply-startup-backfill",
        "backup": backup,
        "abstracts": {
            "total": len(abstract_ids),
            "processed": abstract_processed,
            "failures": abstract_failures,
            "stats": dict(abstract_stats),
            "source": dict(abstract_sources.most_common()),
        },
        "toc": {
            "total": len(toc_ids),
            "processed": toc_processed,
            "stats": dict(toc_stats),
        },
        "browser": {
            "enabled": camoufox_enabled,
            "total": len(browser_ids),
            "processed": int(browser_report.get("checked") or 0),
            "stats": dict(browser_report.get("stats") or {}),
            "source": dict(browser_report.get("source") or {}),
            "records": browser_report.get("records") or [],
        },
        "titles": {
            "total": len(title_ids),
            "processed": int(title_report.get("selected") or 0),
            "translated": int(title_report.get("translated") or 0),
            "failed": int(title_report.get("failed") or 0),
            "stats": title_stats,
        },
        "summary_translations": {
            "total": len(summary_ids),
            "processed": int(summary_report.get("selected") or 0),
            "translated": int(summary_report.get("translated") or 0),
            "failed": int(summary_report.get("failed") or 0),
            "stats": summary_stats,
        },
        "browser_fallback_used": bool(browser_ids),
    }
