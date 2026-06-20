"""Pure candidate scoring and selection for abstract completion."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from difflib import SequenceMatcher
import re


_SOURCE_RANKS = {
    "publisher_selector": 100,
    "article_meta:citation_abstract": 98,
    "article_meta:dc.description.abstract": 97,
    "json_ld:abstract": 96,
    "body_abstract_section": 96,
    "publisher_browser:acs:abstract_section": 97,
    "publisher_browser:acs:citation_abstract": 98,
    "publisher_browser:acs:og_description": 93,
    "publisher_browser:acs:json_ld_abstract": 94,
    "publisher_browser:acs:json_ld_description": 92,
    "pubmed": 95,
    "article_meta:dc.description": 58,
    "crossref": 92,
    "europe_pmc": 91,
    "rss:wiley_abstract": 90,
    "rss:rsc_structured": 89,
    "rss:structured": 88,
    "openalex": 88,
    "trafilatura": 84,
    "readability": 83,
    "semantic_scholar": 84,
    "institutional_repository": 82,
    "crossref_title_search": 80,
    "figshare": 78,
    "related_doi:openalex": 86,
    "related_doi:crossref": 90,
    "related_doi:crossref_title_search": 79,
    "json_ld:description": 58,
    "article_meta:description": 55,
    "article_meta:og:description": 52,
    "rss:content": 50,
    "rss:summary": 48,
    "rss:description": 45,
}

_THIRD_PARTY_SOURCES = {
    "crossref",
    "crossref_title_search",
    "openalex",
    "pubmed",
    "europe_pmc",
    "semantic_scholar",
    "figshare",
    "institutional_repository",
    "related_doi",
}

_GENERIC_SOURCES = {    "json_ld:description",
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
    re.compile(r"\bthe cover illustrates\b", re.I),
    re.compile(r"\bin article number\s+[A-Za-z0-9]+\b", re.I),
    re.compile(r"\bin (?:their|the) research article\b", re.I),
    re.compile(r"\bfind out more about\b.*\bintroducing\b.*\bprofile\b", re.I),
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
    related_article_number: str = ""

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
    related_article_number: str = "",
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

    if matched_title:
        similarity = title_similarity(title, matched_title)
        third_party = any(
            source == item or source.startswith(f"{item}:")
            for item in _THIRD_PARTY_SOURCES
        )
        if third_party and similarity < 0.86:
            quality = "metadata"
            confidence = min(confidence, 0.2)
            label = "Crossref" if source.startswith("crossref") else source
            error = _join_error(error, f"{label} title similarity {similarity:.3f} below 0.860")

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
        related_article_number=related_article_number,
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


def source_profile(source: str) -> dict:
    """Return a user-facing source label, reliability and verification warning."""
    source = (source or "none").strip()
    official_high = (
        "publisher_selector:",
        "article_meta:citation_abstract",
        "article_meta:dc.description.abstract",
        "json_ld:abstract",
        "body_abstract_section",
        "publisher_browser:acs:",
        "rss:wiley_abstract",
        "rss:rsc_structured",
        "rss:structured",
    )
    official_medium = (
        "article_meta:description",
        "article_meta:dc.description",
        "article_meta:og:description",
        "article_meta:twitter:description",
        "json_ld:description",
        "trafilatura",
        "readability",
        "rss:",
    )
    if source == "none":
        return {
            "label": "摘要缺失",
            "reliability": "低",
            "official": False,
            "warning": "未找到可靠摘要",
        }
    if source.startswith(official_high):
        label = "出版社 RSS" if source.startswith("rss:") else "出版社页面"
        return {"label": label, "reliability": "高", "official": True, "warning": ""}
    if source.startswith(official_medium):
        label = "出版社 RSS" if source.startswith("rss:") else "出版社页面"
        return {"label": label, "reliability": "中", "official": True, "warning": ""}

    labels = {
        "pubmed": ("PubMed（经 Europe PMC API）", "高"),
        "crossref": ("Crossref", "中"),
        "crossref_title_search": ("Crossref 题名检索", "中"),
        "openalex": ("OpenAlex", "中"),
        "europe_pmc": ("Europe PMC", "中"),
        "semantic_scholar": ("Semantic Scholar", "中"),
        "figshare": ("Figshare", "低"),
        "institutional_repository": ("机构仓库", "低"),
    }
    # Related DOI sources carry a specific warning
    if source.startswith("related_doi:"):
        inner = source[len("related_doi:"):]
        inner_label = labels.get(inner, (inner, "中"))[0]
        return {
            "label": f"关联 DOI（{inner_label}）",
            "reliability": "中",
            "official": False,
            "warning": "该摘要来自 Wiley 关联研究论文 DOI，不是 RSS 条目 DOI，需核对",
        }
    for prefix, (label, reliability) in labels.items():
        if source == prefix or source.startswith(f"{prefix}:"):
            return {
                "label": label,
                "reliability": reliability,
                "official": False,
                "warning": "非官方摘要来源，需要核对",
            }
    return {
        "label": source,
        "reliability": "低",
        "official": False,
        "warning": "非官方摘要来源，需要核对",
    }


def detect_source_conflicts(
    selected: AbstractCandidate | None,
    candidates: list[AbstractCandidate],
) -> list[str]:
    """Flag materially different complete abstracts from distinct sources."""
    if selected is None:
        return []
    selected_tokens = set(normalize_title(selected.text_clean).split())
    conflicts = []
    for candidate in candidates:
        if candidate is selected or candidate.quality != "complete" or not candidate.text_clean:
            continue
        if candidate.source == selected.source:
            continue
        candidate_tokens = set(normalize_title(candidate.text_clean).split())
        intersection = len(selected_tokens & candidate_tokens)
        overlap = intersection / max(1, len(selected_tokens | candidate_tokens))
        shorter_coverage = intersection / max(
            1,
            min(len(selected_tokens), len(candidate_tokens)),
        )
        sequence = SequenceMatcher(
            None,
            normalize_title(selected.text_clean),
            normalize_title(candidate.text_clean),
        ).ratio()
        if shorter_coverage < 0.90 and overlap < 0.58 and sequence < 0.62:
            conflicts.append(
                f"{source_profile(selected.source)['label']} 与 "
                f"{source_profile(candidate.source)['label']} 摘要内容存在差异"
            )
    return list(dict.fromkeys(conflicts))
def _join_error(current: str, addition: str) -> str:
    return "; ".join(part for part in (current, addition) if part)


# ======== Wiley TOC / Cover Wrapper Detection ========

_WILEY_JOURNAL_SUFFIX = re.compile(
    r"\(Adv(?:iance|\.\s*(?:Mater(?:ials)?|Energy\s*Mater(?:ials)?|Funct(?:ional)?\s*Mater(?:ials)?|"
    r"Sci(?:ence)?|Drug\s*Deliv(?:ery)?|Opt(?:ical)?\s*Mater(?:ials)?|Biosens(?:ors)?))[^)]*\)",
    re.IGNORECASE,
)
_WILEY_ISSUE_PATTERN = re.compile(
    r"\b(?:\d+/\d{4})\s*\)",  # e.g., "22/2026)"
    re.IGNORECASE,
)
_RELATED_DOI_FROM_ERROR = re.compile(
    r"description refers to a different research DOI:\s*(10\.\d{4,9}/[^\s;]+)",
    re.IGNORECASE,
)
_RELATED_ARTICLE_NUMBER = re.compile(
    r"\bin article number\s+([A-Za-z0-9]+)",
    re.IGNORECASE,
)


def is_wiley_toc_cover_wrapper(title: str, doi: str) -> bool:
    """Return True when the title/DOI pattern indicates a Wiley TOC, cover, or issue entry."""
    if not (doi or "").lower().startswith("10.1002/"):
        return False
    title_text = title or ""
    if _WILEY_JOURNAL_SUFFIX.search(title_text):
        return True
    if _WILEY_ISSUE_PATTERN.search(title_text):
        return True
    return False


def extract_related_doi_from_errors(errors: list[str]) -> str:
    """Extract a related research DOI from candidate error strings.

    Looks for the pattern emitted by ``_reject_linked_article_blurb``:
    ``description refers to a different research DOI: 10.xxxx/...``
    """
    for error in errors:
        match = _RELATED_DOI_FROM_ERROR.search(error)
        if match:
            return match.group(1).rstrip(".,;)")
    return ""


def extract_article_number_from_text(text: str) -> str:
    """Extract an article number from blurb text like 'In article number e70892'."""
    match = _RELATED_ARTICLE_NUMBER.search(text or "")
    return match.group(1) if match else ""
