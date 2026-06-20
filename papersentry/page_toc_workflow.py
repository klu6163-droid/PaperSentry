"""Bounded TOC discovery from identity-verified official article pages."""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import json
import re
from urllib.parse import unquote, urljoin, urlparse

from bs4 import BeautifulSoup
import requests

from .abstract_resolver import (
    _fetch_page,
    _iter_jsonld_nodes,
    _page_identity_matches,
    get_http_session,
)
from .db import SessionLocal
from .models import Article
from .time_utils import now_local_naive


_REJECT_IMAGE_TERMS = re.compile(
    r"(?:^|[/_.-])(?:logo|favicon|avatar|placeholder|default)(?:[/_.-]|$)",
    re.I,
)


def _doi_is_encoded_in_url(doi: str, image_url: str) -> bool:
    normalized = (doi or "").strip().lower()
    return bool(normalized and normalized in unquote(image_url or "").lower())


def _image_values(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [str(value.get("url") or value.get("contentUrl") or "")]
    if isinstance(value, list):
        result = []
        for item in value:
            result.extend(_image_values(item))
        return result
    return []


def extract_official_page_toc_candidates(
    html: str,
    page_url: str,
    doi: str,
) -> list[dict]:
    """Return strict article-image metadata, excluding generic social images."""
    soup = BeautifulSoup(html or "", "html.parser")
    candidates: list[dict] = []

    for tag in soup.find_all("meta", attrs={"name": "citation_image"}):
        candidates.append({
            "source": "article_meta:citation_image",
            "url": tag.get("content", ""),
        })

    for script in soup.find_all("script", type="application/ld+json"):
        try:
            payload = json.loads(script.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        for node in _iter_jsonld_nodes(payload):
            item_type = node.get("@type", "")
            types = item_type if isinstance(item_type, list) else [item_type]
            if not {str(item).lower() for item in types}.intersection(
                {"article", "scholarlyarticle"}
            ):
                continue
            for value in _image_values(node.get("image")):
                candidates.append({"source": "json_ld:image", "url": value})

    for attrs, source in (
        ({"property": "og:image"}, "article_meta:og:image"),
        ({"name": "twitter:image"}, "article_meta:twitter:image"),
    ):
        for tag in soup.find_all("meta", attrs=attrs):
            value = str(tag.get("content", "") or "")
            if _doi_is_encoded_in_url(doi, value):
                candidates.append({"source": source, "url": value})

    unique = []
    seen = set()
    for candidate in candidates:
        image_url = urljoin(
            page_url,
            str(candidate.get("url", "") or "").strip(),
        )
        parsed = urlparse(image_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            continue
        if (
            parsed.path.lower().endswith((".pdf", ".zip"))
            or _REJECT_IMAGE_TERMS.search(parsed.path)
        ):
            continue
        if image_url in seen:
            continue
        seen.add(image_url)
        unique.append({"source": candidate["source"], "url": image_url})
    return unique


def _valid_image_prefix(prefix: bytes, content_type: str) -> bool:
    if not content_type.lower().startswith("image/"):
        return False
    return (
        prefix.startswith(b"\xff\xd8\xff")
        or prefix.startswith(b"\x89PNG\r\n\x1a\n")
        or prefix.startswith((b"GIF87a", b"GIF89a"))
        or (prefix.startswith(b"RIFF") and prefix[8:12] == b"WEBP")
        or b"<svg" in prefix[:1024].lower()
    )


def validate_remote_image(
    image_url: str,
    *,
    session: requests.Session | None = None,
    referer: str = "",
) -> tuple[bool, str]:
    """Validate a bounded image prefix without reading a complete media file."""
    client = session or get_http_session()
    base_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    }
    if referer:
        base_headers["Referer"] = referer
    attempts = [
        {**base_headers, "Range": "bytes=0-65535"},
        base_headers,
    ]
    last_error = ""
    for headers in attempts:
        response = None
        try:
            response = client.get(
                image_url,
                headers=headers,
                timeout=(5, 10),
                stream=True,
                allow_redirects=True,
            )
            if response.status_code not in {200, 206}:
                last_error = f"image HTTP {response.status_code}"
                continue
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0]
            prefix = next(response.iter_content(chunk_size=64 * 1024), b"")
            if not _valid_image_prefix(prefix, content_type):
                last_error = f"invalid image payload ({content_type or 'unknown'})"
                continue
            return True, ""
        except requests.RequestException as exc:
            last_error = f"image request failed: {type(exc).__name__}: {exc}"
        finally:
            if response is not None:
                response.close()
    return False, last_error or "image validation failed"


def resolve_official_page_toc(
    url: str,
    title: str,
    doi: str,
    *,
    session: requests.Session | None = None,
) -> dict:
    client = session or get_http_session()
    page = _fetch_page(url, session=client)
    if page.get("error"):
        return {
            "image_url": "",
            "source": "",
            "error": f"page_fetch: {page['error']}",
        }
    soup = BeautifulSoup(page.get("html", ""), "html.parser")
    identity_ok, identity_error = _page_identity_matches(soup, title, doi)
    if not identity_ok:
        return {
            "image_url": "",
            "source": "",
            "error": f"page_identity: {identity_error}",
        }

    errors = []
    for candidate in extract_official_page_toc_candidates(
        page.get("html", ""),
        page.get("final_url", url),
        doi,
    ):
        valid, error = validate_remote_image(candidate["url"], session=client)
        if valid:
            return {
                "image_url": candidate["url"],
                "source": candidate["source"],
                "error": "",
            }
        errors.append(f"{candidate['source']}: {error}")
    return {
        "image_url": "",
        "source": "",
        "error": (
            "; ".join(errors)
            if errors
            else "official page has no strict article image metadata"
        ),
    }


@dataclass(slots=True)
class _PageTocInput:
    id: int
    title: str
    doi: str
    link: str


def _resolve_input(item: _PageTocInput) -> tuple[int, dict]:
    return item.id, resolve_official_page_toc(
        item.link,
        item.title,
        item.doi,
    )


def backfill_official_page_toc_images(
    *,
    feed_id: int,
    limit: int = 10,
    dry_run: bool = True,
    workers: int = 2,
    batch_size: int = 5,
) -> dict:
    """Resolve a bounded set of missing TOC images for one explicit feed."""
    read_session = SessionLocal()
    try:
        articles = read_session.query(Article).filter(
            Article.feed_id == feed_id,
            Article.content_kind == "article",
            (Article.image_url == "") | Article.image_url.is_(None),
        ).order_by(
            Article.starred.desc(),
            Article.final_score.desc(),
            Article.published_at.desc(),
            Article.id.desc(),
        ).limit(max(0, limit)).all()
        inputs = [
            _PageTocInput(
                row.id,
                row.title or "",
                row.doi or "",
                row.link or "",
            )
            for row in articles
        ]
    finally:
        read_session.close()

    resolved = {}
    with ThreadPoolExecutor(max_workers=max(1, min(workers, 4))) as executor:
        futures = {
            executor.submit(_resolve_input, item): item.id
            for item in inputs
        }
        for future in as_completed(futures):
            article_id = futures[future]
            try:
                resolved[article_id] = future.result()[1]
            except Exception as exc:
                resolved[article_id] = {
                    "image_url": "",
                    "source": "",
                    "error": f"resolver_error: {type(exc).__name__}: {exc}",
                }

    stats = Counter()
    records = []
    step = max(1, min(batch_size, 25))
    for offset in range(0, len(inputs), step):
        batch = inputs[offset:offset + step]
        session = SessionLocal()
        try:
            by_id = {
                row.id: row
                for row in session.query(Article).filter(
                    Article.id.in_([item.id for item in batch])
                ).all()
            }
            for item in batch:
                result = resolved[item.id]
                action = "not_found"
                if result.get("image_url"):
                    action = "would_fill" if dry_run else "filled"
                    if not dry_run:
                        by_id[item.id].image_url = result["image_url"]
                        by_id[item.id].updated_at = now_local_naive()
                stats[action] += 1
                records.append({
                    "article_id": item.id,
                    "title": item.title,
                    "doi": item.doi,
                    "action": action,
                    "image_url": result.get("image_url", ""),
                    "source": result.get("source", ""),
                    "error": result.get("error", ""),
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
        "mode": "dry-run-page-toc" if dry_run else "apply-page-toc",
        "feed_id": feed_id,
        "checked": len(inputs),
        "stats": dict(stats),
        "records": records,
    }
