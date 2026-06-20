"""Auditable offline review and bounded abstract enrichment workflow."""

from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import json
import threading
from urllib.parse import urlparse

from sqlalchemy import or_

from .abstract_candidates import evaluate_candidate, source_rank
from .abstract_resolver import resolve_abstract
from .db import SessionLocal
from .models import Article, Feed
from .time_utils import now_local_naive


_SOURCE_ALIASES = {
    "content": "rss:content",
    "summary": "rss:summary",
    "description": "rss:description",
    "abstract": "rss:structured",
    "dc_description": "rss:structured",
    "citation_abstract": "article_meta:citation_abstract",
    "page_description": "article_meta:description",
    "og_description": "article_meta:og:description",
}


def normalize_stored_source(source: str) -> str:
    source = (source or "").strip()
    return _SOURCE_ALIASES.get(source, source or "rss:summary")


def detect_publisher(link: str, category: str = "", source: str = "") -> str:
    host = urlparse(link or "").netloc.lower()
    category_lower = (category or "").lower()
    if "acs.org" in host or category_lower == "acs publications":
        return "ACS"
    if "science.org" in host or category_lower == "aaas science":
        return "AAAS"
    if "rsc.org" in host or category_lower == "rsc":
        return "RSC"
    if "aps.org" in host or "aps physics" in category_lower:
        return "APS"
    if "pnas.org" in host or category_lower == "pnas":
        return "PNAS"
    if "wiley.com" in host or category_lower == "wiley":
        return "Wiley"
    if "nature.com" in host or "nature portfolio" in category_lower:
        return "Nature"
    if "sciencedirect.com" in host or "elsevier" in host or "sciencedirect" in category_lower:
        return "ScienceDirect"
    if (source or "").startswith("crossref"):
        return "Crossref"
    return "Other"


def _base_query(
    session,
    feed_id=None,
    article_id=None,
    category=None,
    retry_errors=False,
    article_ids=None,
    include_non_articles=False,
):
    query = session.query(Article).join(Feed, Article.feed_id == Feed.id)
    if not include_non_articles:
        query = query.filter(Article.content_kind == "article")
    if article_id is not None:
        query = query.filter(Article.id == article_id)
    if article_ids:
        query = query.filter(Article.id.in_(article_ids))
    if feed_id is not None:
        query = query.filter(Article.feed_id == feed_id)
    if category is not None:
        query = query.filter(Feed.category == category)
    if retry_errors:
        query = query.filter(Article.abstract_error.isnot(None), Article.abstract_error != "")
    return query


def audit_abstracts(
    *,
    limit: int | None = None,
    feed_id: int | None = None,
    article_id: int | None = None,
    category: str | None = None,
    detail_limit: int = 50,
) -> dict:
    """Read-only audit of stored and re-extracted RSS values."""
    from .parser import _extract_summary

    session = SessionLocal()
    try:
        query = _base_query(session, feed_id, article_id, category).order_by(
            Article.starred.desc(),
            Article.final_score.desc(),
            Article.published_at.desc(),
            Article.id.desc(),
        )
        if limit is not None:
            query = query.limit(limit)
        articles = query.all()

        qualities = Counter()
        sources = Counter()
        publishers = Counter()
        proposals = Counter()
        details = []

        for article in articles:
            feed = article.feed
            publisher = detect_publisher(article.link, feed.category, article.abstract_source)
            sources[article.abstract_source or "(empty)"] += 1
            publishers[publisher] += 1

            current = evaluate_candidate(
                article.summary or "",
                normalize_stored_source(article.abstract_source),
                title=article.title or "",
                confidence=0.8,
                boundary="explicit" if source_rank(normalize_stored_source(article.abstract_source)) >= 80 else "generic",
            )
            rss_result = _extract_summary(article.raw_json or {})
            proposed_summary = rss_result.get("summary", "")
            proposed_quality = rss_result.get("abstract_quality", "missing")

            effective_quality = current.quality if article.summary else (
                proposed_quality if proposed_quality != "missing" else (article.abstract_quality or "missing")
            )
            qualities[effective_quality] += 1

            action = "unchanged"
            if article.summary and current.quality != "complete":
                action = "clear_false_complete"
            if proposed_summary and proposed_summary != (article.summary or ""):
                action = "replace_from_structured_rss"
            elif (
                not article.summary
                and rss_result.get("rss_summary")
                and rss_result.get("rss_summary") != (article.rss_summary or "")
            ):
                action = "update_rss_preview"
            elif effective_quality != (article.abstract_quality or "missing"):
                action = "reclassify"
            proposals[action] += 1

            if action != "unchanged" and len(details) < detail_limit:
                details.append({
                    "article_id": article.id,
                    "publisher": publisher,
                    "title": article.title,
                    "old_quality": article.abstract_quality,
                    "audited_quality": effective_quality,
                    "old_source": article.abstract_source or "(empty)",
                    "proposed_source": rss_result.get("abstract_source", "none"),
                    "action": action,
                    "old_text": (article.summary or article.rss_summary or "")[:500],
                    "proposed_text": (proposed_summary or rss_result.get("rss_summary", ""))[:500],
                })

        return {
            "mode": "dry-run-offline-audit",
            "checked": len(articles),
            "quality": dict(sorted(qualities.items())),
            "source": dict(sources.most_common()),
            "publisher": dict(publishers.most_common()),
            "proposed_changes": dict(proposals.most_common()),
            "details": details,
        }
    finally:
        session.close()


def repair_offline_abstracts(
    *,
    limit: int | None = None,
    feed_id: int | None = None,
    article_id: int | None = None,
    category: str | None = None,
    dry_run: bool = True,
    batch_size: int = 25,
    detail_limit: int = 100,
) -> dict:
    """Apply only deterministic raw-RSS cleanup in small transactions."""
    from .parser import _extract_summary

    read_session = SessionLocal()
    try:
        query = _base_query(
            read_session,
            feed_id,
            article_id,
            category,
            include_non_articles=True,
        ).order_by(
            Article.starred.desc(),
            Article.final_score.desc(),
            Article.published_at.desc(),
            Article.id.desc(),
        )
        if limit is not None:
            query = query.limit(limit)
        ids = [row[0] for row in query.with_entities(Article.id).all()]
    finally:
        read_session.close()

    stats = Counter()
    details = []
    for offset in range(0, len(ids), max(1, batch_size)):
        batch_ids = ids[offset:offset + max(1, batch_size)]
        session = SessionLocal()
        try:
            articles = session.query(Article).filter(Article.id.in_(batch_ids)).all()
            by_id = {article.id: article for article in articles}
            for article_id_value in batch_ids:
                article = by_id[article_id_value]
                rss_result = _extract_summary(article.raw_json or {})
                current_source = normalize_stored_source(article.abstract_source)
                current = evaluate_candidate(
                    article.summary or "",
                    current_source,
                    title=article.title or "",
                    confidence=0.8,
                    boundary="explicit" if source_rank(current_source) >= 80 else "generic",
                )
                proposed_text = rss_result.get("summary", "") or ""
                proposed_source = rss_result.get("abstract_source", "none") or "none"
                proposed = evaluate_candidate(
                    proposed_text,
                    proposed_source,
                    title=article.title or "",
                    confidence=0.9,
                    boundary="explicit" if source_rank(proposed_source) >= 80 else "generic",
                )

                old_text = article.summary or article.rss_summary or ""
                old_quality = article.abstract_quality or "missing"
                old_source = article.abstract_source or "(empty)"
                action = "unchanged"
                changed = False

                if article.content_kind != "article":
                    if article.summary:
                        article.summary = ""
                        article.summary_zh = ""
                        changed = True
                    if article.abstract_source != "none":
                        article.abstract_source = "none"
                        changed = True
                    if article.abstract_quality != "metadata":
                        article.abstract_quality = "metadata"
                        changed = True
                    if changed:
                        action = "clear_non_article_summary"
                elif proposed.quality == "complete" and (
                    current.quality != "complete"
                    or source_rank(proposed_source) >= source_rank(current_source)
                ):
                    if proposed_text != (article.summary or ""):
                        article.summary = proposed_text
                        article.summary_zh = ""
                        action = "replace_from_structured_rss"
                        changed = True
                    elif proposed_source != (article.abstract_source or ""):
                        action = "upgrade_source_boundary"
                        changed = True
                    article.abstract_raw = rss_result.get("abstract_raw", "") or proposed.text_raw
                    article.abstract_source = proposed_source
                    article.abstract_quality = "complete"
                elif article.summary and current.quality != "complete":
                    preview = rss_result.get("rss_summary", "") or ""
                    if current.quality in {"short", "truncated"} and not preview:
                        preview = article.summary
                    article.summary = ""
                    article.summary_zh = ""
                    if preview:
                        article.rss_summary = preview
                    article.abstract_source = "none"
                    article.abstract_quality = (
                        evaluate_candidate(
                            preview,
                            "rss:summary",
                            title=article.title or "",
                        ).quality
                        if preview else current.quality
                    )
                    action = "clear_false_complete"
                    changed = True
                elif (
                    not article.summary
                    and rss_result.get("rss_summary")
                    and rss_result["rss_summary"] != (article.rss_summary or "")
                ):
                    article.rss_summary = rss_result["rss_summary"]
                    article.abstract_quality = rss_result.get("abstract_quality", "short")
                    action = "update_rss_preview"
                    changed = True
                elif not article.summary:
                    audited_quality = rss_result.get("abstract_quality", "missing")
                    if audited_quality != (article.abstract_quality or "missing"):
                        article.abstract_quality = audited_quality
                        action = "reclassify"
                        changed = True

                stats[action] += 1
                if changed:
                    stats["would_change" if dry_run else "changed"] += 1
                    article.updated_at = now_local_naive()
                    if len(details) < detail_limit:
                        details.append({
                            "article_id": article.id,
                            "publisher": detect_publisher(
                                article.link,
                                article.feed.category,
                                old_source,
                            ),
                            "title": article.title,
                            "old_quality": old_quality,
                            "new_quality": article.abstract_quality,
                            "old_source": old_source,
                            "new_source": article.abstract_source or "none",
                            "action": action,
                            "old_text": old_text[:500],
                            "new_text": (article.summary or article.rss_summary or "")[:500],
                        })

            if dry_run:
                session.rollback()
            else:
                session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    return {
        "mode": "dry-run-offline-repair" if dry_run else "apply-offline-repair",
        "checked": len(ids),
        "stats": dict(stats),
        "details": details,
    }

@dataclass(slots=True)
class _ArticleInput:
    id: int
    title: str
    link: str
    doi: str
    raw_json: dict
    domain: str


def _resolve_one(item: _ArticleInput, domain_semaphores, per_domain: int) -> tuple[int, dict]:
    semaphore = domain_semaphores[item.domain]
    with semaphore:
        result = resolve_abstract(
            item.link,
            rss_data=item.raw_json,
            title=item.title,
            doi=item.doi,
        )
    return item.id, result


def _apply_resolution(article: Article, result: dict, force: bool) -> tuple[str, bool]:
    current_source = normalize_stored_source(article.abstract_source)
    current = evaluate_candidate(
        article.summary or "",
        current_source,
        title=article.title or "",
        confidence=0.8,
        boundary="explicit" if source_rank(current_source) >= 80 else "generic",
    )
    new_text = result.get("abstract", "") or ""
    new_source = result.get("abstract_source", "none") or "none"
    new_candidate = evaluate_candidate(
        new_text,
        new_source,
        title=article.title or "",
        confidence=0.9,
        boundary="explicit" if source_rank(new_source) >= 80 else "generic",
    )

    changed = False
    action = "unchanged"
    can_replace = bool(new_text) and new_candidate.quality == "complete" and (
        force
        or current.quality != "complete"
        or source_rank(new_source) >= source_rank(current_source)
    )

    if can_replace and new_text != (article.summary or ""):
        article.summary = new_text
        article.summary_zh = ""
        article.abstract_raw = result.get("abstract_raw", "")
        article.abstract_source = new_source
        article.abstract_quality = "complete"
        action = "filled" if not current.text_clean else "replaced"
        changed = True
    elif article.summary and current.quality != "complete" and not new_text:
        preview = result.get("rss_summary", "") or article.summary
        article.summary = ""
        article.summary_zh = ""
        article.rss_summary = preview
        article.abstract_source = "none"
        article.abstract_quality = evaluate_candidate(
            preview,
            "rss:summary",
            title=article.title or "",
        ).quality
        action = "cleared_false_complete"
        changed = True

    preview = result.get("rss_summary", "") or ""
    if preview and preview != (article.rss_summary or ""):
        article.rss_summary = preview
        changed = True

    error = result.get("abstract_error", "") or ""
    if error != (article.abstract_error or ""):
        article.abstract_error = error[:4000]
        changed = True

    if result.get("doi_found") and not (article.doi or ""):
        article.doi = result["doi_found"]
        changed = True

    # Related DOI metadata (Wiley TOC/cover wrapper fallback)
    if new_source.startswith("related_doi:"):
        related_doi = result.get("related_article_doi", "") or ""
        related_url = result.get("related_article_url", "") or ""
        related_reason = result.get("related_match_reason", "") or ""
        if related_doi != (article.related_article_doi or ""):
            article.related_article_doi = related_doi
            changed = True
        if related_url != (article.related_article_url or ""):
            article.related_article_url = related_url
            changed = True
        if related_reason != (article.related_match_reason or ""):
            article.related_match_reason = related_reason
            changed = True

    if changed:
        article.updated_at = now_local_naive()
    return action, changed


def enrich_abstracts_bounded(
    *,
    limit: int | None = None,
    force: bool = False,
    feed_id: int | None = None,
    article_id: int | None = None,
    article_ids: list[int] | None = None,
    category: str | None = None,
    dry_run: bool = True,
    workers: int = 4,
    per_domain: int = 2,
    batch_size: int = 10,
    retry_errors: bool = False,
    resume_after_id: int | None = None,
) -> dict:
    """Resolve a bounded set, committing each batch only when dry_run is false."""
    session = SessionLocal()
    try:
        query = _base_query(session, feed_id, article_id, category, retry_errors, article_ids).order_by(
            Article.starred.desc(),
            Article.final_score.desc(),
            Article.published_at.desc(),
            Article.id.desc(),
        )
        if not force:
            query = query.filter(or_(
                Article.summary == "",
                Article.summary.is_(None),
                Article.abstract_quality != "complete",
                Article.abstract_source.in_(["", "none", "content", "summary", "description", "page_description"]),
            ))
        articles = query.all()
        if resume_after_id is not None:
            ids = [article.id for article in articles]
            if resume_after_id in ids:
                articles = articles[ids.index(resume_after_id) + 1:]
        if limit is not None:
            articles = articles[:limit]
        inputs = [
            _ArticleInput(
                id=article.id,
                title=article.title or "",
                link=article.link or "",
                doi=article.doi or "",
                raw_json=article.raw_json or {},
                domain=urlparse(article.link or "").netloc.lower() or "(none)",
            )
            for article in articles
        ]
    finally:
        session.close()

    domain_semaphores = defaultdict(lambda: threading.BoundedSemaphore(max(1, per_domain)))
    resolved = {}
    failures = 0
    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        futures = {
            executor.submit(_resolve_one, item, domain_semaphores, per_domain): item.id
            for item in inputs
        }
        for future in as_completed(futures):
            article_id_value = futures[future]
            try:
                resolved[article_id_value] = future.result()[1]
            except Exception as exc:
                failures += 1
                resolved[article_id_value] = {
                    "abstract": "",
                    "abstract_source": "none",
                    "rss_summary": "",
                    "abstract_error": f"resolver_error: {type(exc).__name__}: {exc}",
                    "candidates": [],
                }

    stats = Counter()
    source_stats = Counter()
    records = []
    for offset in range(0, len(inputs), max(1, batch_size)):
        batch = inputs[offset:offset + max(1, batch_size)]
        write_session = SessionLocal()
        try:
            by_id = {
                article.id: article
                for article in write_session.query(Article).filter(
                    Article.id.in_([item.id for item in batch])
                ).all()
            }
            for item in batch:
                article = by_id[item.id]
                result = resolved[item.id]
                old_text = article.summary or article.rss_summary or ""
                old_quality = article.abstract_quality or "missing"
                old_source = article.abstract_source or "(empty)"
                action, changed = _apply_resolution(article, result, force)
                stats[action] += 1
                if changed:
                    stats["would_change" if dry_run else "changed"] += 1
                source_stats[result.get("abstract_source", "none")] += 1
                abstract_text = result.get("abstract") or ""
                source_label = result.get("abstract_source_label", "摘要缺失")
                source_warning = result.get("abstract_source_warning", "")
                display_source = source_label
                if source_warning:
                    display_source = f"{source_label}（{source_warning}）"
                records.append({
                    "article_id": article.id,
                    "title": article.title,
                    "doi": article.doi or result.get("doi_found", ""),
                    "journal": article.feed.title,
                    "publisher": detect_publisher(article.link, article.feed.category, old_source),
                    "old_quality": old_quality,
                    "new_quality": article.abstract_quality,
                    "old_source": old_source,
                    "new_source": result.get("abstract_source", "none"),
                    "source_label": source_label,
                    "reliability": result.get("abstract_reliability", "低"),
                    "source_warning": source_warning,
                    "source_conflicts": result.get("abstract_source_conflicts", []),
                    "related_article_doi": result.get("related_article_doi", ""),
                    "related_article_url": result.get("related_article_url", ""),
                    "related_match_reason": result.get("related_match_reason", ""),
                    "action": action,
                    "old_text": old_text[:500],
                    "new_text": (abstract_text or result.get("rss_summary") or "")[:500],
                    "status_code": result.get("status_code"),
                    "error": result.get("abstract_error", "")[:500],
                    "candidate_count": len(result.get("candidates", [])),
                    "review": {
                        "标题": article.title,
                        "DOI": article.doi or result.get("doi_found", ""),
                        "期刊": article.feed.title,
                        "摘要": abstract_text or "摘要缺失",
                        "摘要来源": display_source,
                        "可靠性": result.get("abstract_reliability", "低"),
                        "来源差异": result.get("abstract_source_conflicts", []),
                        "关联DOI": result.get("related_article_doi", ""),
                    },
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
        "mode": "dry-run-network" if dry_run else "apply",
        "checked": len(inputs),
        "failures": failures,
        "stats": dict(stats),
        "source": dict(source_stats.most_common()),
        "last_article_id": inputs[-1].id if inputs else None,
        "records": records,
    }

@dataclass(slots=True)
class _BrowserInput:
    id: int
    title: str
    doi: str
    link: str


def _resolve_browser_input(item: _BrowserInput) -> tuple[int, dict]:
    from .camoufox_resolver import resolve_with_camoufox

    return item.id, resolve_with_camoufox(
        item.link,
        item.title,
        item.doi,
        explicit_run=True,
    )


def discover_browser_metadata(
    *,
    feed_id: int | None = None,
    article_id: int | None = None,
    article_ids: list[int] | None = None,
    limit: int = 5,
    dry_run: bool = True,
    workers: int | None = None,
    batch_size: int = 5,
    force: bool = False,
    create_backup: bool = True,
) -> dict:
    """Explicit, bounded browser fallback for public ACS pages.

    Normal enrichment never calls this path. It is deliberately scoped to one
    article or one feed and capped at 10 records to keep Camoufox from becoming
    a general-purpose crawler.
    """
    explicit_ids = [int(value) for value in (article_ids or [])]
    if feed_id is None and article_id is None and not explicit_ids:
        return {
            "mode": "dry-run-browser-metadata" if dry_run else "apply-browser-metadata",
            "checked": 0,
            "stats": {"error": 1},
            "records": [],
            "error": "specify --article-id, --article-ids or --feed-id",
        }

    max_limit = min(max(1, limit or 5), 10)
    read_session = SessionLocal()
    try:
        query = read_session.query(Article).join(Feed, Article.feed_id == Feed.id).filter(
            Article.content_kind == "article",
            Article.doi.startswith("10.1021/"),
        )
        if explicit_ids:
            query = query.filter(Article.id.in_(explicit_ids))
        if article_id is not None:
            query = query.filter(Article.id == article_id)
        if feed_id is not None:
            query = query.filter(Article.feed_id == feed_id)
        query = query.order_by(
            Article.starred.desc(),
            Article.final_score.desc(),
            Article.published_at.desc(),
            Article.id.desc(),
        )
        rows = query.limit(max_limit).all()
        inputs = [
            _BrowserInput(
                row.id,
                row.title or "",
                row.doi or "",
                f"https://pubs.acs.org/doi/{row.doi}" if (row.doi or "").lower().startswith("10.1021/") else (row.link or ""),
            )
            for row in rows
            if row.doi
        ]
    finally:
        read_session.close()

    backup = None
    if not dry_run and inputs and create_backup:
        from .db_backup import create_consistent_backup

        backup = create_consistent_backup("before-browser-metadata")

    resolved: dict[int, dict] = {}
    max_workers = max(1, min(workers or 1, 1))
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(_resolve_browser_input, item): item.id for item in inputs}
        for future in as_completed(futures):
            article_id_value = futures[future]
            try:
                resolved[article_id_value] = future.result()[1]
            except Exception as exc:
                resolved[article_id_value] = {
                    "status": "error",
                    "abstract": "",
                    "abstract_source": "none",
                    "image_url": "",
                    "error": f"resolver_error: {type(exc).__name__}: {exc}",
                    "candidates": [],
                    "toc_candidates": [],
                }

    from .page_toc_workflow import validate_remote_image

    stats = Counter()
    source_stats = Counter()
    records = []
    step = max(1, min(batch_size, 10))
    for offset in range(0, len(inputs), step):
        batch = inputs[offset:offset + step]
        session = SessionLocal()
        try:
            by_id = {
                article.id: article
                for article in session.query(Article).filter(
                    Article.id.in_([item.id for item in batch])
                ).all()
            }
            for item in batch:
                article = by_id[item.id]
                result = resolved[item.id]
                old_text = article.summary or article.rss_summary or ""
                old_quality = article.abstract_quality or "missing"
                old_source = article.abstract_source or "(empty)"
                action = "not_found"
                changed = False
                image_action = "unchanged"
                image_error = ""

                resolution = {
                    "abstract": result.get("abstract", "") or "",
                    "abstract_raw": result.get("abstract_raw", "") or "",
                    "abstract_source": result.get("abstract_source", "none") or "none",
                    "abstract_error": result.get("error", "") or "",
                    "rss_summary": "",
                    "doi_found": "",
                }
                if resolution["abstract"]:
                    action, changed = _apply_resolution(article, resolution, force=force)
                elif result.get("error"):
                    if not dry_run:
                        article.abstract_error = str(result.get("error"))[:4000]
                        changed = True
                    action = result.get("status", "error")

                image_url = result.get("image_url", "") or ""
                if image_url and not (article.image_url or ""):
                    browser_validated = (
                        bool(result.get("image_browser_validated"))
                        and str(result.get("image_source", "")).startswith("publisher_browser:acs:")
                    )
                    if browser_validated:
                        valid = True
                    else:
                        valid, image_error = validate_remote_image(image_url, referer=item.link)
                    if valid:
                        image_action = "would_fill" if dry_run else "filled"
                        if not dry_run:
                            article.image_url = image_url
                            changed = True
                    else:
                        image_action = "invalid"
                elif image_url:
                    image_action = "already_present"

                stats[action] += 1
                if changed:
                    stats["would_change" if dry_run else "changed"] += 1
                if image_action != "unchanged":
                    stats[f"toc_{image_action}"] += 1
                source_stats[result.get("abstract_source", "none")] += 1
                records.append({
                    "article_id": article.id,
                    "title": article.title,
                    "doi": article.doi,
                    "journal": article.feed.title if article.feed else "",
                    "old_quality": old_quality,
                    "new_quality": article.abstract_quality,
                    "old_source": old_source,
                    "new_source": result.get("abstract_source", "none"),
                    "source_label": result.get("abstract_source_label", "摘要缺失"),
                    "reliability": result.get("abstract_reliability", "低"),
                    "action": action,
                    "old_text": old_text[:500],
                    "new_text": (result.get("abstract") or "")[:500],
                    "toc_action": image_action,
                    "toc_url": image_url,
                    "toc_source": result.get("image_source", ""),
                    "toc_error": image_error,
                    "status": result.get("status", ""),
                    "status_code": result.get("status_code"),
                    "error": result.get("error", "")[:500],
                    "candidate_count": len(result.get("candidates", [])),
                })
            if dry_run:
                session.rollback()
            else:
                session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    return {
        "mode": "dry-run-browser-metadata" if dry_run else "apply-browser-metadata",
        "checked": len(inputs),
        "backup": backup,
        "stats": dict(stats),
        "source": dict(source_stats.most_common()),
        "records": records,
    }

def print_json_report(report: dict) -> None:
    import sys

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
