"""Pure candidate scoring and selection for abstract completion."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from difflib import SequenceMatcher
import re


_SOURCE_RANKS = {
    "publisher_selector": 100,
    "article_meta:citation_abstract": 98,
    "article_meta:dc.description.abstract": 97,
    "article_meta:dc.description": 58,
    "crossref": 92,
    "rss:wiley_abstract": 90,
    "rss:rsc_structured": 89,
    "rss:structured": 88,
    "body_abstract_section": 86,
    "trafilatura": 84,
    "readability": 83,
    "json_ld:abstract": 82,
    "crossref_title_search": 80,
    "json_ld:description": 58,
    "article_meta:description": 55,
    "article_meta:og:description": 52,
    "rss:content": 50,
    "rss:summary": 48,
    "rss:description": 45,
}

_GENERIC_SOURCES = {
    "json_ld:description",
    "article_meta:description",
    "article_meta:dc.description",
    "article_meta:og:description",
    "article_meta:twitter:description",
    "rss:content",
    "rss:summary",
    "rss:description",
}

_CONTAMINATION_PATTERNS = (
    re.compile(r"\bto cite this article before page numbers are assigned\b", re.I),
    re.compile(r"\bthe content of this rss feed\b", re.I),
    re.compile(r"\[(?:phys\.\s*rev\.|physical review)[^\]]+\]\s*published\b", re.I),
    re.compile(r"\b(?:recommended|related) articles?\b", re.I),
    re.compile(r"^\s*(?:source data fig\.|authors? and affiliations?|author notes)(?:\s|$)", re.I),
    re.compile(r"\bview author publications\b", re.I),
)


@dataclass(slots=True)
class AbstractCandidate:
    """One independently auditable abstract candidate."""

    text_raw: str
    text_clean: str
    source: str
    source_rank: int
    quality: str
    confidence: float
    final_url: str = ""
    status_code: int | None = None
    error: str = ""
    title_similarity: float | None = None
    doi_match: bool | None = None
    boundary: str = "generic"

    def to_dict(self) -> dict:
        return asdict(self)


def source_rank(source: str) -> int:
    """Return the trust rank for a possibly namespaced source."""
    if source.startswith("publisher_selector:"):
        return _SOURCE_RANKS["publisher_selector"]
    for prefix, rank in _SOURCE_RANKS.items():
        if source == prefix or source.startswith(f"{prefix}:"):
            return rank
    return 30


def normalize_title(value: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", (value or "").lower()))


def title_similarity(left: str, right: str) -> float:
    """Conservative title match using sequence and token overlap."""
    a = normalize_title(left)
    b = normalize_title(right)
    if not a or not b:
        return 0.0
    seq = SequenceMatcher(None, a, b).ratio()
    a_tokens = set(a.split())
    b_tokens = set(b.split())
    overlap = len(a_tokens & b_tokens) / max(1, len(a_tokens | b_tokens))
    return round((0.65 * seq) + (0.35 * overlap), 4)


def has_known_contamination(text: str) -> bool:
    normalized = re.sub(r"\s+", " ", text or "").strip()
    return any(pattern.search(normalized) for pattern in _CONTAMINATION_PATTERNS)


def _strict_generic_complete(text: str) -> bool:
    """Generic descriptions need substantially stronger evidence than abstracts."""
    if len(text) < 320:
        return False
    sentences = [
        part for part in re.split(r"(?<=[.!?])\s+", text)
        if len(re.findall(r"[A-Za-z][A-Za-z'\-]+", part)) >= 5
    ]
    return len(sentences) >= 3


def _has_natural_ending(text: str) -> bool:
    return bool(re.search(r"[.!?][\]\)\}\"']*$", text.strip()))


def evaluate_candidate(
    raw_text: str,
    source: str,
    *,
    title: str = "",
    final_url: str = "",
    status_code: int | None = None,
    error: str = "",
    confidence: float = 0.75,
    boundary: str = "generic",
    matched_title: str = "",
    doi_match: bool | None = None,
) -> AbstractCandidate:
    """Clean and classify one candidate without comparing it to other candidates."""
    from .parser import clean_abstract_text, classify_abstract_quality

    cleaned = clean_abstract_text(raw_text or "")
    quality = classify_abstract_quality(cleaned)
    similarity = None

    if title and cleaned and normalize_title(title) == normalize_title(cleaned):
        quality = "metadata"
        error = _join_error(error, "candidate equals article title")

    if has_known_contamination(cleaned):
        quality = "metadata"
        error = _join_error(error, "known citation/copyright/navigation text remains")

    if quality == "complete" and not _has_natural_ending(cleaned):
        quality = "truncated"
        error = _join_error(error, "candidate lacks a complete natural-language ending")

    if quality == "complete" and source in _GENERIC_SOURCES and not _strict_generic_complete(cleaned):
        quality = "short"
        error = _join_error(error, "generic description lacks strict completeness evidence")

    if source.startswith("crossref_title_search") and matched_title:
        similarity = title_similarity(title, matched_title)
        if similarity < 0.86:
            quality = "metadata"
            confidence = min(confidence, 0.2)
            error = _join_error(error, f"Crossref title similarity {similarity:.3f} below 0.860")

    if doi_match is False:
        quality = "metadata"
        confidence = min(confidence, 0.2)
        error = _join_error(error, "candidate DOI does not match target DOI")

    return AbstractCandidate(
        text_raw=raw_text or "",
        text_clean=cleaned,
        source=source,
        source_rank=source_rank(source),
        quality=quality,
        confidence=max(0.0, min(1.0, confidence)),
        final_url=final_url,
        status_code=status_code,
        error=error,
        title_similarity=similarity,
        doi_match=doi_match,
        boundary=boundary,
    )


def choose_best_candidate(candidates: list[AbstractCandidate]) -> tuple[AbstractCandidate | None, AbstractCandidate | None]:
    """Choose a complete abstract and a separate best preview.

    Length is only a small tie breaker after quality, source trust, boundary and
    confidence, so a long generic page description cannot beat a bounded abstract.
    """
    complete = [c for c in candidates if c.quality == "complete" and c.text_clean]
    previews = [c for c in candidates if c.quality in {"truncated", "short"} and c.text_clean]

    def score(candidate: AbstractCandidate) -> tuple:
        boundary_bonus = 8 if candidate.boundary == "explicit" else 0
        length_bonus = min(len(candidate.text_clean), 1200) / 1200
        return (
            candidate.source_rank,
            boundary_bonus,
            candidate.confidence,
            length_bonus,
        )

    best = max(complete, key=score) if complete else None
    preview = max(previews, key=score) if previews else None
    return best, preview


def _join_error(current: str, addition: str) -> str:
    return "; ".join(part for part in (current, addition) if part)
