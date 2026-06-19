"""Strict DOI-bound abstract candidates from public metadata APIs."""

from __future__ import annotations

import hashlib
import html
import json
from pathlib import Path
import re
import time
import threading
from urllib.parse import quote

from bs4 import BeautifulSoup
import requests

from .abstract_candidates import AbstractCandidate, choose_best_candidate, evaluate_candidate
from .config import settings


_CACHE_DIR = settings.DB_PATH.parent / "cache" / "abstract_metadata"
_CACHE_TTL = 30 * 24 * 60 * 60
_SEMANTIC_GATE = threading.Lock()
_SEMANTIC_COOLDOWN_UNTIL = 0.0


def _normalize_doi(value: str) -> str:
    value = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", value or "", flags=re.I)
    return value.strip().lower()


def _plain_text(value: str) -> str:
    return re.sub(r"\s+", " ", BeautifulSoup(html.unescape(value or ""), "html.parser").get_text(" ", strip=True)).strip()


def _reject_linked_article_blurb(raw: str, target_doi: str) -> tuple[str, str, str]:
    """Reject cover/recommendation blurbs that explicitly point to another DOI.

    Returns (cleaned_text, doi_error, article_number).  The article_number is
    extracted from patterns like ``In article number e70892`` and is used by the
    related-DOI fallback when no explicit DOI is embedded in the blurb.
    """
    from .abstract_candidates import extract_article_number_from_text

    match = re.search(
        r"\b(?:in\s+(?:their|the)\s+research article|research article)\s*"
        r"(?:\(|\[)?\s*(?:doi\s*:\s*)?(10\.\d{4,9}/[^\s)\]]+)",
        raw or "",
        re.IGNORECASE,
    )
    if match and _normalize_doi(match.group(1).rstrip(".,;")) != _normalize_doi(target_doi):
        article_number = extract_article_number_from_text(raw)
        return "", f"description refers to a different research DOI: {match.group(1)}", article_number
    # Even without an explicit DOI, extract article number for potential fallback
    article_number = extract_article_number_from_text(raw)
    return raw, "", article_number
def _cache_path(provider: str, doi: str, suffix: str = "") -> Path:
    digest = hashlib.sha256(f"{provider}:{_normalize_doi(doi)}:{suffix}".encode("utf-8")).hexdigest()
    return _CACHE_DIR / provider / f"{digest}.json"


def _get_json(
    provider: str,
    doi: str,
    url: str,
    *,
    params: dict | None = None,
    session: requests.Session,
    suffix: str = "",
) -> tuple[object | None, int | None, str]:
    path = _cache_path(provider, doi, suffix)
    try:
        if path.exists() and time.time() - path.stat().st_mtime <= _CACHE_TTL:
            return json.loads(path.read_text(encoding="utf-8")), 200, ""
    except (OSError, json.JSONDecodeError):
        pass

    try:
        response = session.get(url, params=params, timeout=(10, 20))
    except requests.exceptions.Timeout:
        return None, None, f"timeout: {provider} 20s"
    except requests.exceptions.ConnectionError as exc:
        return None, None, f"connection_error: {provider} {exc}"
    except requests.RequestException as exc:
        return None, None, f"request_error: {provider} {type(exc).__name__}: {exc}"

    if response.status_code == 429:
        return None, 429, f"rate_limited: {provider} HTTP 429"
    if response.status_code != 200:
        return None, response.status_code, f"http_error: {provider} HTTP {response.status_code}"
    try:
        payload = response.json()
    except ValueError as exc:
        return None, response.status_code, f"parse_error: {provider} JSON {exc}"

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_suffix(".tmp")
        temp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        temp_path.replace(path)
    except OSError:
        pass
    return payload, response.status_code, ""


def _semantic_json(
    doi: str,
    *,
    session: requests.Session,
) -> tuple[object | None, int | None, str]:
    global _SEMANTIC_COOLDOWN_UNTIL

    with _SEMANTIC_GATE:
        if time.time() < _SEMANTIC_COOLDOWN_UNTIL:
            return None, 429, "rate_limited: semantic_scholar cooldown"
        payload, status, error = _get_json(
            "semantic_scholar",
            doi,
            f"https://api.semanticscholar.org/graph/v1/paper/DOI:{quote(doi, safe='')}",
            params={"fields": "title,abstract,externalIds,venue"},
            session=session,
        )
        if status == 429 or "429" in error or "RetryError" in error:
            _SEMANTIC_COOLDOWN_UNTIL = time.time() + 300
        return payload, status, error
def reconstruct_openalex_abstract(inverted_index: dict | None) -> str:
    if not inverted_index:
        return ""
    positions: dict[int, str] = {}
    for token, indexes in inverted_index.items():
        for index in indexes or []:
            if isinstance(index, int) and index >= 0:
                positions[index] = str(token)
    return _plain_text(" ".join(positions[index] for index in sorted(positions)))


def openalex_candidate(payload: dict | None, doi: str, title: str, *, status: int | None = 200, error: str = "") -> AbstractCandidate:
    payload = payload if isinstance(payload, dict) else {}
    returned_doi = _normalize_doi(str(payload.get("doi", "")))
    matched_title = _plain_text(str(payload.get("title", "")))
    raw = reconstruct_openalex_abstract(payload.get("abstract_inverted_index"))
    raw, blurb_error, article_number = _reject_linked_article_blurb(raw, doi)
    error = error or blurb_error
    doi_match = returned_doi == _normalize_doi(doi) if returned_doi else None
    if not raw and not error:
        error = "OpenAlex has no abstract"
    return evaluate_candidate(
        raw,
        "openalex",
        title=title,
        status_code=status,
        error=error,
        confidence=0.88,
        boundary="explicit",
        matched_title=matched_title,
        doi_match=doi_match,
        related_article_number=article_number,
    )


def europe_pmc_candidate(payload: dict | None, doi: str, title: str, *, status: int | None = 200, error: str = "") -> AbstractCandidate:
    results = payload.get("resultList", {}).get("result", []) if isinstance(payload, dict) else []
    exact = [item for item in results if _normalize_doi(str(item.get("doi", ""))) == _normalize_doi(doi)]
    item = exact[0] if exact else {}
    source = "pubmed" if item.get("source") == "MED" and item.get("pmid") else "europe_pmc"
    raw = _plain_text(str(item.get("abstractText", "") or ""))
    matched_title = _plain_text(str(item.get("title", "") or ""))
    if not exact and not error:
        error = "Europe PMC has no exact DOI result"
    elif not raw and not error:
        error = f"{source} has no abstract"
    return evaluate_candidate(
        raw,
        source,
        title=title,
        status_code=status,
        error=error,
        confidence=0.94 if source == "pubmed" else 0.9,
        boundary="explicit",
        matched_title=matched_title,
        doi_match=True if exact else (None if error else False),
    )


def semantic_scholar_candidate(payload: dict | None, doi: str, title: str, *, status: int | None = 200, error: str = "") -> AbstractCandidate:
    payload = payload if isinstance(payload, dict) else {}
    returned_doi = _normalize_doi(str(payload.get("externalIds", {}).get("DOI", "")))
    matched_title = _plain_text(str(payload.get("title", "")))
    raw = _plain_text(str(payload.get("abstract", "") or ""))
    raw, blurb_error, article_number = _reject_linked_article_blurb(raw, doi)
    error = error or blurb_error
    doi_match = returned_doi == _normalize_doi(doi) if returned_doi else None
    if not raw and not error:
        error = "Semantic Scholar has no abstract"
    return evaluate_candidate(
        raw,
        "semantic_scholar",
        title=title,
        status_code=status,
        error=error,
        confidence=0.84,
        boundary="explicit",
        matched_title=matched_title,
        doi_match=doi_match,
        related_article_number=article_number,
    )


def figshare_candidate(search_payload: object, detail_payload: dict | None, doi: str, title: str, *, status: int | None = 200, error: str = "") -> AbstractCandidate:
    items = search_payload if isinstance(search_payload, list) else []
    exact = [item for item in items if _normalize_doi(str(item.get("resource_doi", ""))) == _normalize_doi(doi)]
    detail = detail_payload if isinstance(detail_payload, dict) else {}
    matched_title = _plain_text(str(detail.get("resource_title") or detail.get("title") or ""))
    defined_type = str(detail.get("defined_type_name", "")).lower().strip()
    raw = _plain_text(str(detail.get("description", "") or ""))
    raw, blurb_error, article_number = _reject_linked_article_blurb(raw, doi)
    error = error or blurb_error
    unsafe = bool(re.search(r"\b(?:supporting information|supplementary (?:data|material)|dataset description)\b", matched_title, re.I))
    valid_record = bool(exact) and defined_type == "journal contribution" and not unsafe
    if not valid_record:
        raw = ""
        if not error:
            error = "Figshare record is not an exact journal contribution"
    elif not raw and not error:
        error = "Figshare journal contribution has no description"
    source = "figshare:publisher" if "figshare" in str(detail.get("url_public_html", "")) else "figshare"
    return evaluate_candidate(
        raw,
        source,
        title=title,
        status_code=status,
        error=error,
        confidence=0.78,
        boundary="explicit",
        matched_title=matched_title,
        doi_match=True if valid_record else (False if exact else None),
        related_article_number=article_number,
    )


def collect_external_abstract_candidates(
    doi: str,
    title: str,
    *,
    session: requests.Session,
) -> list[AbstractCandidate]:
    """Collect strict metadata candidates, then use Figshare only as a last resort."""
    normalized_doi = _normalize_doi(doi)
    if not normalized_doi:
        return []

    candidates: list[AbstractCandidate] = []

    openalex_payload, status, error = _get_json(
        "openalex",
        normalized_doi,
        f"https://api.openalex.org/works/{quote(f'https://doi.org/{normalized_doi}', safe='')}",
        session=session,
    )
    candidates.append(openalex_candidate(openalex_payload, normalized_doi, title, status=status, error=error))

    epmc_payload, status, error = _get_json(
        "europe_pmc",
        normalized_doi,
        "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
        params={"query": f'DOI:"{normalized_doi}"', "format": "json", "resultType": "core"},
        session=session,
    )
    candidates.append(europe_pmc_candidate(epmc_payload, normalized_doi, title, status=status, error=error))

    if choose_best_candidate(candidates)[0] is None:
        semantic_payload, status, error = _semantic_json(
            normalized_doi,
            session=session,
        )
        candidates.append(semantic_scholar_candidate(
            semantic_payload,
            normalized_doi,
            title,
            status=status,
            error=error,
        ))

    if choose_best_candidate(candidates)[0] is None:
        search_payload, status, error = _get_json(
            "figshare",
            normalized_doi,
            "https://api.figshare.com/v2/articles",
            params={"resource_doi": normalized_doi},
            session=session,
            suffix="search",
        )
        exact = [
            item for item in search_payload or []
            if _normalize_doi(str(item.get("resource_doi", ""))) == normalized_doi
        ] if isinstance(search_payload, list) else []
        detail_payload = None
        if exact:
            detail_payload, detail_status, detail_error = _get_json(
                "figshare",
                normalized_doi,
                str(exact[0].get("url_public_api") or f"https://api.figshare.com/v2/articles/{exact[0].get('id')}"),
                session=session,
                suffix="detail",
            )
            status = detail_status
            error = detail_error
        candidates.append(figshare_candidate(search_payload, detail_payload, normalized_doi, title, status=status, error=error))

    return candidates
