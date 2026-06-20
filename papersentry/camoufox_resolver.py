"""Optional public-page browser fallback for ACS metadata.

The browser is never part of normal refresh/enrichment. It is only called by
explicit bounded workflows, and the subprocess must return one JSON object on
stdout. All extraction below is deterministic and testable from HTML fixtures.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import unquote, urljoin, urlparse

from bs4 import BeautifulSoup

from .abstract_candidates import AbstractCandidate, choose_best_candidate, evaluate_candidate, source_profile, title_similarity
from .config import PROJECT_ROOT, settings


_ACCESS_RESTRICTED = re.compile(
    r"just a moment|cf-challenge|enable javascript and cookies|captcha|verify you are human|access denied|"
    r"log in to access|sign in to access|subscribe to access|subscription required|"
    r"institutional access required|access through your institution",
    re.I,
)

_ACS_STOP_BOUNDARIES = (
    "License",
    "Subjects",
    "Introduction",
    "Supporting Information",
    "Associated Content",
    "Cited By",
    "References",
)
_REJECT_IMAGE_TERMS = re.compile(
    r"(?:^|[/_.-])(?:logo|favicon|avatar|author|profile|placeholder|default|social)(?:[/_.-]|$)",
    re.I,
)


@dataclass(slots=True)
class BrowserMetadata:
    status: str
    abstract: str = ""
    abstract_raw: str = ""
    abstract_source: str = "none"
    abstract_source_label: str = "摘要缺失"
    abstract_reliability: str = "低"
    abstract_source_warning: str = ""
    image_url: str = ""
    image_source: str = ""
    image_browser_validated: bool = False
    image_width: int = 0
    image_height: int = 0
    final_url: str = ""
    status_code: int | None = None
    error: str = ""
    candidates: list[dict] | None = None
    toc_candidates: list[dict] | None = None

    def to_dict(self) -> dict:
        data = asdict(self)
        data["candidates"] = data["candidates"] or []
        data["toc_candidates"] = data["toc_candidates"] or []
        return data


def _normalize_doi(value: str) -> str:
    value = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", value or "", flags=re.I)
    return unquote(value).strip().strip("./ ").lower()


def _meta_content(soup: BeautifulSoup, *, name: str = "", property_name: str = "") -> str:
    attrs = {"name": name} if name else {"property": property_name}
    tag = soup.find("meta", attrs=attrs)
    return str(tag.get("content", "")).strip() if tag else ""


def _page_title(soup: BeautifulSoup) -> str:
    value = (
        _meta_content(soup, name="citation_title")
        or _meta_content(soup, name="dc.title")
        or _meta_content(soup, property_name="og:title")
    )
    if value:
        return value
    title = soup.find("title")
    return title.get_text(" ", strip=True) if title else ""


def _doi_from_final_url(final_url: str) -> str:
    match = re.search(r"/doi/(?:abs/|full/)?(10\.\d{4,9}/[^?#]+)", unquote(final_url or ""), re.I)
    return _normalize_doi(match.group(1)) if match else ""


def _strip_title_suffix(title: str) -> str:
    return re.sub(r"\s*[|:-]\s*(?:ACS Publications|American Chemical Society).*$", "", title or "", flags=re.I).strip()


def _identity_ok(soup: BeautifulSoup, final_url: str, title: str, doi: str) -> tuple[bool, str]:
    target_doi = _normalize_doi(doi)
    page_doi = _normalize_doi(
        _meta_content(soup, name="citation_doi")
        or _meta_content(soup, name="dc.identifier")
    )
    url_doi = _doi_from_final_url(final_url)
    if target_doi:
        if page_doi and page_doi != target_doi:
            return False, f"page DOI mismatch: expected {doi}, got {page_doi}"
        if not page_doi and url_doi and url_doi != target_doi:
            return False, f"URL DOI mismatch: expected {doi}, got {url_doi}"
        if not page_doi and not url_doi:
            return False, "page does not expose a verifiable DOI"

    page_title = _strip_title_suffix(_page_title(soup))
    if title and page_title:
        similarity = title_similarity(title, page_title)
        if similarity < 0.65:
            return False, f"page title similarity {similarity:.3f} below 0.650"
    return True, ""


def access_restricted_html(html: str, title: str = "") -> bool:
    soup = BeautifulSoup(html or "", "html.parser")
    body_text = soup.get_text(" ", strip=True)[:5000]
    return bool(_ACCESS_RESTRICTED.search(f"{title} {body_text}"))


def _clean_acs_abstract(raw: str) -> str:
    text = re.sub(r"\s+", " ", raw or "").strip()
    text = re.sub(
        r"^Abstract\s*(?:Click to copy section link\s*Section link copied!\s*)?",
        "",
        text,
        flags=re.I,
    ).strip()
    text = re.sub(
        r"High Resolution Image\s+Download\s+MS PowerPoint Slide",
        " ",
        text,
        flags=re.I,
    )
    for boundary in _ACS_STOP_BOUNDARIES:
        match = re.search(rf"\s+{re.escape(boundary)}\s+", text, re.I)
        if match and match.start() >= 80:
            text = text[: match.start()]
            break
    return re.sub(r"\s+", " ", text).strip()


def _strict_complete_description(text: str) -> bool:
    if len(text or "") < 300:
        return False
    sentences = [part for part in re.split(r"(?<=[.!?])\s+", text) if len(part.split()) >= 6]
    return len(sentences) >= 3 and bool(re.search(r"[.!?][\])}\"']*$", text.strip()))


def _candidate(raw: str, source: str, title: str, final_url: str, status_code: int | None, *, confidence: float, explicit: bool) -> AbstractCandidate | None:
    cleaned = _clean_acs_abstract(raw)
    if not cleaned:
        return None
    candidate = evaluate_candidate(
        cleaned,
        source,
        title=title,
        final_url=final_url,
        status_code=status_code,
        confidence=confidence,
        boundary="explicit" if explicit else "generic",
    )
    if source.endswith("og_description") and not _strict_complete_description(candidate.text_clean):
        candidate.quality = "short"
        candidate.error = "; ".join(part for part in (candidate.error, "ACS og:description lacks strict completeness evidence") if part)
    return candidate


def _find_acs_abstract_container(soup: BeautifulSoup):
    containers = []
    for element in soup.find_all(["section", "div", "article"]):
        marker = " ".join(str(element.get(attr, "")) for attr in ("id", "class", "aria-label"))
        text = element.get_text(" ", strip=True)
        if "abstract" in marker.lower() and len(text) >= 120:
            containers.append((len(text), element))
    if containers:
        return sorted(containers, key=lambda item: item[0])[0][1]

    for heading in soup.find_all(["h1", "h2", "h3", "h4", "span", "div"]):
        heading_text = heading.get_text(" ", strip=True).lower().rstrip(":")
        if heading_text != "abstract":
            continue
        parent = heading.find_parent(["section", "div", "article"])
        if parent and len(parent.get_text(" ", strip=True)) >= 120:
            return parent
    return None


def _jsonld_items(soup: BeautifulSoup):
    def walk(value):
        if isinstance(value, dict):
            yield value
            for child in value.values():
                if isinstance(child, (dict, list)):
                    yield from walk(child)
        elif isinstance(value, list):
            for child in value:
                yield from walk(child)

    for script in soup.find_all("script", type="application/ld+json"):
        try:
            payload = json.loads(script.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        yield from walk(payload)


def _collect_acs_abstract_candidates(soup: BeautifulSoup, title: str, final_url: str, status_code: int | None) -> list[AbstractCandidate]:
    candidates: list[AbstractCandidate] = []
    citation = _meta_content(soup, name="citation_abstract")
    item = _candidate(citation, "publisher_browser:acs:citation_abstract", title, final_url, status_code, confidence=0.98, explicit=True)
    if item:
        candidates.append(item)

    container = _find_acs_abstract_container(soup)
    if container is not None:
        item = _candidate(container.get_text(" ", strip=True), "publisher_browser:acs:abstract_section", title, final_url, status_code, confidence=0.97, explicit=True)
        if item:
            candidates.append(item)

    og = _meta_content(soup, property_name="og:description")
    item = _candidate(og, "publisher_browser:acs:og_description", title, final_url, status_code, confidence=0.93, explicit=False)
    if item:
        candidates.append(item)

    for node in _jsonld_items(soup):
        node_type = node.get("@type", "")
        types = node_type if isinstance(node_type, list) else [node_type]
        if not {str(value).lower() for value in types}.intersection({"article", "scholarlyarticle"}):
            continue
        for field in ("abstract", "description"):
            raw = node.get(field, "")
            if not isinstance(raw, str) or not raw.strip():
                continue
            source = f"publisher_browser:acs:json_ld_{field}"
            item = _candidate(raw, source, title, final_url, status_code, confidence=0.92 if field == "description" else 0.94, explicit=field == "abstract")
            if item:
                candidates.append(item)
    return _dedupe_candidates(candidates)


def _doi_in_image_url(doi: str, image_url: str) -> bool:
    target = _normalize_doi(doi)
    value = unquote(image_url or "").lower()
    return bool(target and target in value)


def _valid_acs_asset_image(image_url: str, doi: str, alt: str = "") -> bool:
    parsed = urlparse(image_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    path = parsed.path.lower()
    if _REJECT_IMAGE_TERMS.search(path) or re.search(r"\bfigure\s+\d+\b", alt or "", re.I):
        return False
    if not re.search(r"\.(?:gif|png|jpe?g|webp)$", path):
        return False
    return _doi_in_image_url(doi, image_url) and "/asset/images/" in path


def _browser_image_evidence(browser_images: list[dict] | None, image_url: str) -> dict:
    target = unquote(image_url or "").lower()
    for item in browser_images or []:
        if not isinstance(item, dict) or unquote(str(item.get("src", ""))).lower() != target:
            continue
        width = int(item.get("natural_width") or 0)
        height = int(item.get("natural_height") or 0)
        loaded = bool(item.get("complete")) and width >= 80 and height >= 80
        return {"browser_validated": loaded, "width": width, "height": height}
    return {"browser_validated": False, "width": 0, "height": 0}


def _collect_acs_toc_candidates(
    soup: BeautifulSoup,
    final_url: str,
    doi: str,
    browser_images: list[dict] | None = None,
) -> list[dict]:
    candidates: list[dict] = []
    container = _find_acs_abstract_container(soup)
    if container is not None:
        for image in container.find_all("img"):
            value = image.get("src") or image.get("data-src") or image.get("data-original") or ""
            image_url = urljoin(final_url, str(value).strip())
            if _valid_acs_asset_image(image_url, doi, str(image.get("alt", "") or "")):
                evidence = _browser_image_evidence(browser_images, image_url)
                candidates.append({"source": "publisher_browser:acs:abstract_image", "url": image_url, **evidence})
                break
    if not candidates:
        for image in soup.find_all("img"):
            value = image.get("src") or image.get("data-src") or image.get("data-original") or ""
            image_url = urljoin(final_url, str(value).strip())
            if _valid_acs_asset_image(image_url, doi, str(image.get("alt", "") or "")):
                evidence = _browser_image_evidence(browser_images, image_url)
                candidates.append({"source": "publisher_browser:acs:abstract_image", "url": image_url, **evidence})
                break
    return _dedupe_toc(candidates)


def _dedupe_candidates(candidates: list[AbstractCandidate]) -> list[AbstractCandidate]:
    seen = set()
    unique = []
    for candidate in candidates:
        key = (candidate.source, re.sub(r"\s+", " ", candidate.text_clean).strip())
        if key in seen:
            continue
        seen.add(key)
        unique.append(candidate)
    return unique


def _dedupe_toc(candidates: list[dict]) -> list[dict]:
    seen = set()
    unique = []
    for candidate in candidates:
        url = candidate.get("url", "")
        if not url or url in seen:
            continue
        seen.add(url)
        unique.append(candidate)
    return unique


def extract_browser_metadata_from_html(
    html: str,
    *,
    final_url: str,
    title: str,
    doi: str,
    status_code: int | None = None,
    browser_images: list[dict] | None = None,
) -> BrowserMetadata:
    soup = BeautifulSoup(html or "", "html.parser")
    if access_restricted_html(html, _page_title(soup)):
        return BrowserMetadata(status="access_restricted", final_url=final_url, status_code=status_code, error="access_restricted: browser page contains challenge/login/subscription text")

    # Symmetric with the subprocess: a 401/403 response is an access-control
    # outcome even when the body carries no subscription keyword. Block before
    # identity checks so a paywall that still renders the article header cannot
    # leak an empty "ok" extraction.
    if status_code in {401, 403}:
        return BrowserMetadata(status="access_restricted", final_url=final_url, status_code=status_code, error="access_restricted: http status 401/403")

    ok, identity_error = _identity_ok(soup, final_url, title, doi)
    if not ok:
        return BrowserMetadata(status="identity_mismatch", final_url=final_url, status_code=status_code, error=identity_error)

    host = urlparse(final_url or "").netloc.lower()
    if "acs.org" not in host:
        return BrowserMetadata(status="unsupported_publisher", final_url=final_url, status_code=status_code, error="browser fallback currently supports ACS pages only")

    candidates = _collect_acs_abstract_candidates(soup, title, final_url, status_code)
    toc_candidates = _collect_acs_toc_candidates(soup, final_url, doi, browser_images)
    best, preview = choose_best_candidate(candidates)
    profile = source_profile(best.source if best else "none")
    return BrowserMetadata(
        status="ok",
        abstract=best.text_clean if best else "",
        abstract_raw=best.text_raw if best else "",
        abstract_source=best.source if best else "none",
        abstract_source_label=profile["label"],
        abstract_reliability=profile["reliability"],
        abstract_source_warning=profile["warning"],
        image_url=toc_candidates[0]["url"] if toc_candidates else "",
        image_source=toc_candidates[0]["source"] if toc_candidates else "",
        image_browser_validated=bool(toc_candidates and toc_candidates[0].get("browser_validated")),
        image_width=int(toc_candidates[0].get("width") or 0) if toc_candidates else 0,
        image_height=int(toc_candidates[0].get("height") or 0) if toc_candidates else 0,
        final_url=final_url,
        status_code=status_code,
        error="" if best else "; ".join(c.error for c in candidates if c.error)[:4000],
        candidates=[candidate.to_dict() for candidate in candidates],
        toc_candidates=toc_candidates,
    )


def _validate_extractor_payload(payload: object) -> tuple[dict | None, str]:
    if not isinstance(payload, dict):
        return None, "extractor returned non-object JSON"
    status = payload.get("status")
    if status not in {"ok", "access_restricted", "error"}:
        return None, "extractor returned invalid status"
    if status != "ok":
        return payload, str(payload.get("error") or status)
    html = payload.get("html")
    final_url = payload.get("final_url")
    if not isinstance(html, str) or not isinstance(final_url, str):
        return None, "extractor JSON is missing html/final_url strings"
    if "images" in payload and not isinstance(payload["images"], list):
        return None, "extractor JSON images must be a list"
    return payload, ""


def run_camoufox_extractor(
    url: str,
    title: str,
    doi: str,
    *,
    explicit_run: bool = False,
) -> tuple[dict | None, str]:
    if not explicit_run and not settings.CAMOUFOX_ENABLED:
        return None, "browser fallback disabled"
    python_path = Path(settings.CAMOUFOX_PYTHON)
    executable_path = Path(settings.CAMOUFOX_EXECUTABLE)
    if not python_path.exists():
        return None, f"configured Camoufox Python not found: {python_path}"
    if not executable_path.exists():
        return None, f"configured Camoufox executable not found: {executable_path}"

    script_path = PROJECT_ROOT / "scripts" / "camoufox_extract.py"
    timeout = max(5, settings.CAMOUFOX_TIMEOUT)
    command = [
        str(python_path),
        "-B",
        str(script_path),
        "--url",
        url,
        "--title",
        title or "",
        "--doi",
        doi or "",
        "--executable",
        str(executable_path),
        "--timeout",
        str(timeout),
    ]
    try:
        completed = subprocess.run(
            command,
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=False,
            timeout=timeout + 8,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, f"browser timeout: {timeout}s"
    except OSError as exc:
        return None, f"browser launch failed: {type(exc).__name__}: {exc}"

    stdout = (completed.stdout or b"").decode("utf-8", errors="replace").strip()
    if not stdout:
        stderr_text = (completed.stderr or b"").decode("utf-8", errors="replace")
        stderr = stderr_text.strip().splitlines()[-1:] or [""]
        return None, f"browser extractor returned empty stdout: {stderr[0][:300]}"
    if "\n" in stdout:
        return None, "browser extractor stdout contained multiple lines"
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        return None, f"browser extractor returned invalid JSON: {exc}"
    payload, error = _validate_extractor_payload(payload)
    if error and not payload:
        return None, error
    return payload, error


def resolve_with_camoufox(
    url: str,
    title: str,
    doi: str,
    *,
    explicit_run: bool = False,
) -> dict:
    payload, error = run_camoufox_extractor(url, title, doi, explicit_run=explicit_run)
    if payload is None:
        return BrowserMetadata(status="error", final_url=url, error=error).to_dict()
    if payload.get("status") != "ok":
        return BrowserMetadata(
            status=str(payload.get("status") or "error"),
            final_url=str(payload.get("final_url") or url),
            status_code=payload.get("status_code"),
            error=error or str(payload.get("error") or "browser extractor failed"),
        ).to_dict()
    return extract_browser_metadata_from_html(
        str(payload.get("html") or ""),
        final_url=str(payload.get("final_url") or url),
        title=title,
        doi=doi,
        status_code=payload.get("status_code"),
        browser_images=payload.get("images") or [],
    ).to_dict()