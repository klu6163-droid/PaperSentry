"""PaperSentry RSS 解析器"""

import re
import json
import hashlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from typing import Optional
from urllib.parse import quote, urljoin


def _to_plain(obj):
    """递归把 feedparser 的 FeedParserDict / struct_time 等转成纯 JSON 可序列化值。

    比 json.loads(json.dumps(entry, default=str)) 更轻：只在遇到不可序列化
    类型时才退化为 str，其余保留原类型。
    """
    if isinstance(obj, dict):
        return {k: _to_plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_plain(v) for v in obj]
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    # struct_time / datetime / set 等不可直接 JSON 序列化的类型
    return str(obj)

import feedparser
import requests
from bs4 import BeautifulSoup
from dateutil import parser as dateparser

from .config import settings
from .db import SessionLocal, get_session
from .feeds import get_feed_fallback
from .models import Feed, Article
from .time_utils import now_local_naive, to_local_naive

_CROSSREF_FALLBACK_GATE = threading.Lock()
_CROSSREF_FALLBACK_LAST_REQUEST = 0.0


def _make_guid(link: str, title: str) -> str:
    """生成文章唯一标识"""
    raw = f"{link}|{title}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def _parse_date(date_str: str) -> Optional[datetime]:
    """解析日期字符串"""
    if not date_str:
        return None
    try:
        return to_local_naive(dateparser.parse(date_str))
    except (ValueError, OverflowError):
        return None


def _extract_doi(entry) -> str:
    """从 RSS entry 提取 DOI"""
    # 尝试从 prisms_doi 或 dc_doi
    for field in ["prism_doi", "dc_doi", "doi"]:
        doi = getattr(entry, field, None) or entry.get(field, "")
        if doi:
            return str(doi).strip()

    # 从链接中提取
    link = entry.get("link", "")
    doi_match = re.search(r"(10\.\d{4,}/[^\s]+)", link)
    if doi_match:
        return doi_match.group(1)

    return ""


def _extract_image(entry) -> str:
    """从 RSS entry 提取图片 URL"""
    def normalize(url: str) -> str:
        url = (url or "").strip()
        if not url:
            return ""
        if url.startswith("//"):
            return f"https:{url}"
        return urljoin(entry.get("link", ""), url)

    # Publisher-specific direct image fields.
    for field in (
        "image_url", "image", "thumbnail", "cover",
        "prism_teaserimage", "dc_image",
    ):
        value = entry.get(field, "")
        if isinstance(value, dict):
            value = value.get("href", "") or value.get("url", "")
        image_url = normalize(str(value)) if value else ""
        if image_url:
            return image_url

    # media_content
    media = entry.get("media_content", [])
    if media and isinstance(media, list):
        for m in media:
            image_url = normalize(m.get("url", "") or m.get("href", ""))
            if image_url:
                return image_url

    # media_thumbnail
    thumbs = entry.get("media_thumbnail", [])
    if thumbs and isinstance(thumbs, list):
        for t in thumbs:
            image_url = normalize(t.get("url", "") or t.get("href", ""))
            if image_url:
                return image_url

    # enclosure / links
    for item in entry.get("enclosures", []) + entry.get("links", []):
        url = item.get("href", "") or item.get("url", "")
        content_type = item.get("type", "")
        if url and content_type.startswith("image/"):
            return normalize(url)

    # 从 summary / content HTML 中提取
    html_values = [entry.get("summary", ""), entry.get("description", "")]
    html_values.extend(
        item.get("value", "") for item in entry.get("content", [])
        if isinstance(item, dict)
    )
    for html_value in html_values:
        if not html_value:
            continue
        soup = BeautifulSoup(html_value, "html.parser")
        img = soup.find("img")
        if img:
            src = (
                img.get("src") or img.get("data-src")
                or img.get("data-lazy-src") or img.get("data-original")
            )
            if src:
                return normalize(src)

    return ""


def _remote_toc_candidates(link: str) -> list[str]:
    """Build publisher CDN candidates that can be validated without page scraping."""
    pii_match = re.search(r"sciencedirect\.com/science/article/pii/([A-Z0-9]+)", link)
    if not pii_match:
        return []
    pii = pii_match.group(1)
    base = f"https://ars.els-cdn.com/content/image/1-s2.0-{pii}"
    return [f"{base}-ga1_lrg.jpg", f"{base}-fx1_lrg.jpg"]


def discover_remote_toc_image(link: str) -> str:
    """Return the first prefix-validated publisher TOC image."""
    from .page_toc_workflow import validate_remote_image

    with requests.Session() as session:
        session.trust_env = not settings.IGNORE_SYSTEM_PROXY
        session.headers.update({"User-Agent": settings.USER_AGENT})
        for candidate in _remote_toc_candidates(link):
            valid, _error = validate_remote_image(candidate, session=session)
            if valid:
                return candidate
    return ""


# 摘要前导 boilerplate 行：只在正文出现前剥离，正文一旦开始就保留全部。
# （不再逐行过滤正文，避免把含 source/doi/volume 的正文句子误删。）
_SUMMARY_LEAD_BOILERPLATE = (
    re.compile(r"^\s*abstract\s*[:\n]", re.IGNORECASE),
    re.compile(r"^\s*author\(s\)\s*:", re.IGNORECASE),
    re.compile(r"^\s*doi\s*:", re.IGNORECASE),
    re.compile(r"^\s*to cite this article", re.IGNORECASE),
    re.compile(r"^\s*the (?:content|location) of this rss feed", re.IGNORECASE),
    re.compile(r"^\s*copyright\b", re.IGNORECASE),
    re.compile(r"^\s*all rights reserved\b", re.IGNORECASE),
    re.compile(
        r"^\s*[\w& ]+,\s*(?:volume\s+\d+.*|earlyview|\d{4},\s*(?:advance article|volume\b).*)$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^\s*[\w& ]+,\s*published online:.*doi:10\.\d{4,}", re.IGNORECASE
    ),
    re.compile(
        r"^\s*nature [\w &]+,\s*published online:.*?", re.IGNORECASE
    ),
    re.compile(
        r"^\s*science advances,.*volume\s+\d+,\s*issue\s+\d+", re.IGNORECASE
    ),
    re.compile(r"^\s*publication date\s*:.*source\s*:", re.IGNORECASE),
)

_SUMMARY_TRAIL_BOILERPLATE = (
    re.compile(
        r"^\s*\[(?:Phys\.\s*Rev\.|Physical Review)[^\]]+\]\s*Published\b",
        re.IGNORECASE,
    ),
    re.compile(r"^\s*(?:copyright|\u00a9)\s+\d{4}\b", re.IGNORECASE),
    re.compile(r"^\s*(?:view|read)\s+(?:full\s+)?(?:article|text)\b", re.IGNORECASE),
    re.compile(r"^\s*article\s+(?:history|number)\s*:?", re.IGNORECASE),
)

_TRUNCATED_ABSTRACT_END = re.compile(
    r"(?:\.\s*\.\s*\.|\u2026|\[\s*(?:\.\.\.|\u2026)\s*\]|\b(?:read|view)\s+more\s*[>\u203a]?)[\s\u00a0]*$",
    re.IGNORECASE,
)

_ISSUE_TITLE = re.compile(
    r"^(?:issue information|in this issue|table of contents|contents|masthead|editorial board|"
    r"front cover|back cover|inside cover|cover picture|cover image|about the cover|"
    r"the location of this rss feed has changed)\b",
    re.IGNORECASE,
)

_NOTICE_TITLE = re.compile(
    r"^(?:correction(?:\s+to)?|author correction|publisher correction|erratum|"
    r"retraction(?:\s+notice)?|expression of concern|addendum|editorial)\b",
    re.IGNORECASE,
)


def _is_lead_boilerplate_line(line: str) -> bool:
    normalized = re.sub(r"\s+", " ", line).strip()
    if not normalized:
        return True
    return any(pattern.search(normalized) for pattern in _SUMMARY_LEAD_BOILERPLATE)


def _is_trail_boilerplate_line(line: str) -> bool:
    normalized = re.sub(r"\s+", " ", line).strip()
    return any(pattern.search(normalized) for pattern in _SUMMARY_TRAIL_BOILERPLATE)


def _strip_trailing_boilerplate(lines: list[str]) -> list[str]:
    body = list(lines)
    while body and _is_trail_boilerplate_line(body[-1]):
        body.pop()
    return body


def _clean_summary_value(value: str) -> str:
    """提取摘要正文：轻量清洗 + 只剥前导 boilerplate，正文整段保留。

    与旧实现的关键区别：不再逐行用正则过滤正文（曾误删含 doi/source/volume
    的正文句子乃至整篇清空）。前导 boilerplate 行只在线性出现于正文之前时剥离，
    一旦遇到首个正文行就停止剥离，此后内容全部保留。
    """
    if not value:
        return ""

    soup = BeautifulSoup(str(value), "html.parser")
    for tag in soup.find_all(["img", "script", "style"]):
        tag.decompose()
    for tag in soup.find_all("br"):
        tag.replace_with("\n")
    for tag in soup.find_all(["p", "div", "li", "section"]):
        tag.append("\n")

    text = soup.get_text(separator=" ", strip=False).replace("\r", "\n")
    # 折叠多余空白行
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)

    # 前导剥离策略：
    # 1) 若含独立的 abstract 标记行（"Abstract" / "Abstract:"），正文从该标记之后开始，
    #    标记及之前的所有行（含出版信息、editorial 导言等）一律视作前导。
    # 2) 否则逐行跳过已知 boilerplate 行（出版信息/版权等），首个实质行起保留全部。
    lines = [line.strip() for line in text.splitlines() if line.strip()]

    abstract_idx = None
    for i, line in enumerate(lines):
        if re.match(r"^abstract\s*:?\s*$", line, re.IGNORECASE):
            abstract_idx = i
            break

    if abstract_idx is not None:
        body = lines[abstract_idx + 1:]
    else:
        # If every line is boilerplate, the body must stay empty. Starting at
        # zero caused issue metadata such as "Volume 12, Issue 3" to leak back
        # into article.summary after it had correctly been identified.
        start = len(lines)
        for i, line in enumerate(lines):
            if _is_lead_boilerplate_line(line):
                continue
            start = i
            break
        body = lines[start:]

    cleaned = " ".join(_strip_trailing_boilerplate(body)).strip()
    return cleaned[:8000]


def _is_metadata_only_summary(value: str) -> bool:
    """仅当清洗后是 RSS 错误串/纯出版元数据（非正文 abstract）才判为元数据。

    阈值放宽：不再因「像作者列表」清空正文。但若清洗后整段仍只是出版信息
    （Volume/Issue/Published online/EarlyView 等且篇幅短、无实义长句），判为元数据。
    """
    normalized = re.sub(r"\s+", " ", value or "").strip()
    if not normalized:
        return True
    lower = normalized.lower()
    if lower.startswith("the location of this rss feed has changed"):
        return True
    if lower.startswith("publication date:") and "source:" in lower:
        return True
    if re.fullmatch(
        r"[^.]{2,180},\s*(?:earlyview|volume\s+\d+[^.]*|published online:[^.]*)\.?",
        normalized,
        re.IGNORECASE,
    ):
        return True
    # 极短且无句号、无实义，判定为纯元数据残留
    if len(normalized) < 30 and not re.search(r"[.!?]", normalized):
        return True
    # 篇幅短的纯出版元数据（如 "Science Advances, Volume 12, Issue 24, June 2026."）
    metadata_markers = ("volume", "issue", "published online", "earlyview", "advance article")
    if (
        len(normalized) < 150
        and any(m in lower for m in metadata_markers)
        and not _has_substantive_content(normalized)
    ):
        return True
    return False


def _has_substantive_content(text: str) -> bool:
    """片段是否含有实质正文（动词性长句），用于区分 abstract 与出版元数据。"""
    # 含 6 个以上英文单词且至少一个句号分隔的长句才视为正文
    sentences = re.split(r"[.!?]", text)
    for sentence in sentences:
        words = re.findall(r"[A-Za-z][A-Za-z'\-]+", sentence)
        if len(words) >= 6:
            return True
    return False


def clean_abstract_text(text: str) -> str:
    """安全清洗摘要：HTML→纯文本 + 前导 boilerplate 剥离，不做截断。

    设计原则：宁可保留冗余，不误删科学内容。不删除 DOI、括号、化学式、
    希腊字母、特殊符号、单位等科学表达。
    """
    if not text:
        return ""

    soup = BeautifulSoup(str(text), "html.parser")
    # 只移除无内容标签，保留正文
    for tag in soup.find_all(["script", "style", "img", "noscript"]):
        tag.decompose()
    # 块级标签转为换行，保留段落结构
    for tag in soup.find_all("br"):
        tag.replace_with("\n")
    for tag in soup.find_all(["p", "div", "li", "section"]):
        tag.append("\n")

    text = soup.get_text(separator=" ", strip=False).replace("\r", "\n")
    # 合并连续空白（不删内容）
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    text = re.sub(
        r"^\s*High Resolution Image\s+Download\s+MS PowerPoint Slide\s+",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"^\s*ABSTRACT\s+", "", text, flags=re.IGNORECASE)
    for _style_pass in range(2):
        text = re.sub(
            r"\\(?:textbf|textit|emph)\s*\{([^{}]*)\}",
            r"\1",
            text,
        )

    # 前导 boilerplate 剥离：只在正文出现前剥离，正文一旦开始就保留全部
    lines = [line.strip() for line in text.splitlines() if line.strip()]

    # 1) 若含独立的 abstract 标记行，正文从该标记之后开始
    abstract_idx = None
    for i, line in enumerate(lines):
        if re.match(r"^abstract\s*:?\s*$", line, re.IGNORECASE):
            abstract_idx = i
            break

    if abstract_idx is not None:
        body = lines[abstract_idx + 1:]
    else:
        # 2) 逐行跳过已知 boilerplate 行，首个实质行起保留全部
        start = len(lines)
        for i, line in enumerate(lines):
            if _is_lead_boilerplate_line(line):
                continue
            start = i
            break
        body = lines[start:]

    cleaned = " ".join(_strip_trailing_boilerplate(body)).strip()
    return cleaned


def is_valid_abstract(text: str) -> bool:
    """判断文本是否像一篇有效摘要（仅判断，不裁剪）。

    - 少于 80 个字符返回 False
    - 只含 DOI / 期刊名 / TOC Graphic / Latest Articles 返回 False
    - 含多个自然语言句子或明显科学描述返回 True
    - 不因含 DOI、版权符号、特殊符号、化学式、希腊字母而返回 False
    """
    if not text or len(text.strip()) < 80:
        return False

    normalized = re.sub(r"\s+", " ", text).strip()
    lower = normalized.lower()

    if _is_metadata_only_summary(normalized) or is_truncated_abstract(normalized):
        return False

    # 纯 DOI / 链接 / 期刊元数据
    if re.match(r"^https?://\S+$", normalized):
        return False
    if re.match(r"^10\.\d{4,}/\S+$", normalized):
        return False
    if lower in ("toc graphic", "latest articles", "graphical abstract"):
        return False

    # 含自然语言句子（句号/叹号/问号分隔）→ 有效
    sentences = re.split(r"[.!?]", normalized)
    substantive = [
        s for s in sentences
        if len(re.findall(r"[A-Za-z][A-Za-z'\-]+", s)) >= 4
    ]
    if len(substantive) >= 2:
        return True

    # 单句但较长且含动词性描述 → 有效（科学摘要常为一整句）
    if len(normalized) > 100 and _has_substantive_content(normalized):
        return True

    return False


def is_truncated_abstract(text: str) -> bool:
    """Return True when a feed clearly ends an abstract with an ellipsis/link teaser."""
    normalized = re.sub(r"\s+", " ", text or "").strip()
    return bool(normalized and _TRUNCATED_ABSTRACT_END.search(normalized))


def classify_abstract_quality(text: str) -> str:
    """Classify stored text without mistaking an RSS teaser for a full abstract."""
    normalized = re.sub(r"\s+", " ", text or "").strip()
    if not normalized:
        return "missing"
    if _is_metadata_only_summary(normalized):
        return "metadata"
    if is_truncated_abstract(normalized):
        return "truncated"
    if not is_valid_abstract(normalized):
        return "short"
    return "complete"


def classify_content_kind(title: str) -> str:
    """Separate journal issue furniture and notices from research articles."""
    normalized = re.sub(r"\s+", " ", title or "").strip()
    if _ISSUE_TITLE.search(normalized):
        return "issue"
    if _NOTICE_TITLE.search(normalized):
        return "notice"
    return "article"


def extract_doi_from_text(text: str) -> str:
    """从文本中提取 DOI（只提取，不修改原文）。

    查找标准 DOI 格式：10.xxxx/... 或 dx.doi.org/10.xxxx/...
    """
    if not text:
        return ""
    # 标准 DOI 模式
    doi_match = re.search(r"(10\.\d{4,}/[^\s,;]+)", text)
    if doi_match:
        return doi_match.group(1).rstrip(".")
    # URL 形式
    url_match = re.search(r"dx\.doi\.org/(10\.\d{4,}/[^\s]+)", text)
    if url_match:
        return url_match.group(1).rstrip(".")
    return ""


def _extract_rsc_structured_abstract(value: str) -> str:
    """Extract the bounded scientific text from the known RSC RSS container.

    RSC places publication metadata in one div and authors, the scientific
    text, citation guidance and copyright in the following div. We use
    those structural boundaries and exact sentinels instead of broad line
    deletion, which could remove legitimate sentences containing DOI or source.
    """
    if not value:
        return ""
    soup = BeautifulSoup(str(value), "html.parser")
    for tag in soup.find_all(["img", "script", "style"]):
        tag.decompose()

    sentinels = (
        "to cite this article before page numbers are assigned",
        "the content of this rss feed",
    )
    containers = list(soup.find_all("div")) or [soup]
    for container in reversed(containers):
        lower = container.get_text(" ", strip=True).lower()
        if not any(sentinel in lower for sentinel in sentinels):
            continue
        lines = [
            re.sub(r"\s+", " ", part).strip()
            for part in container.get_text("\n", strip=True).splitlines()
            if re.sub(r"\s+", " ", part).strip()
        ]
        bounded = []
        for line in lines:
            if any(line.lower().startswith(sentinel) for sentinel in sentinels):
                break
            bounded.append(line)
        if len(bounded) >= 2 and _looks_like_rsc_author_line(bounded[0]):
            bounded = bounded[1:]
        text = " ".join(bounded).strip()
        if text:
            return text
    return ""


def _looks_like_rsc_author_line(value: str) -> bool:
    normalized = re.sub(r"\s+", " ", value or "").strip()
    if not normalized or len(normalized) > 1000:
        return False
    fragments = re.split(r"\s*,\s*|\s+and\s+", normalized)
    fragments = [fragment for fragment in fragments if fragment]
    return len(fragments) >= 2 and all(
        1 <= len(re.findall(r"[A-Za-z][A-Za-z.'\-]+", fragment)) <= 5
        for fragment in fragments
    )

def _extract_summary(entry) -> dict:
    """Collect, classify and select RSS abstract candidates without length bias."""
    from .abstract_candidates import choose_best_candidate, evaluate_candidate

    result = {
        "summary": "",
        "abstract_raw": "",
        "abstract_source": "none",
        "abstract_error": "",
        "rss_summary": "",
        "abstract_quality": "missing",
    }

    rss_candidates = []
    content = entry.get("content", [])
    if isinstance(content, list):
        rss_candidates.extend(
            ("content", item.get("value", ""))
            for item in content
            if isinstance(item, dict)
        )
    for field in ("summary", "abstract", "dc_description", "description"):
        value = entry.get(field, "")
        if value:
            rss_candidates.append((field, value))

    link = str(entry.get("link", "") or "")
    title = str(entry.get("title", "") or "")
    is_rsc = "rsc.org" in link.lower()
    evaluated = []

    if is_rsc:
        for _field_name, raw_value in rss_candidates:
            rsc_text = _extract_rsc_structured_abstract(str(raw_value))
            if rsc_text:
                evaluated.append(evaluate_candidate(
                    rsc_text,
                    "rss:rsc_structured",
                    title=title,
                    confidence=0.92,
                    boundary="explicit",
                ))
                break

    for field_name, raw_value in rss_candidates:
        if not raw_value or is_rsc:
            continue
        raw_text = _html_to_plain_text(str(raw_value))
        if not raw_text:
            continue
        explicit = (
            field_name in {"abstract", "dc_description"}
            or bool(re.search(
                r"(?:^|\n)\s*abstract\s*:?(?:\n|$)",
                str(raw_value),
                re.IGNORECASE,
            ))
            or entry.get("_papersentry_source") == "crossref"
        )
        if entry.get("_papersentry_source") == "crossref":
            source = "crossref"
        elif explicit and "wiley.com" in link.lower():
            source = "rss:wiley_abstract"
        elif explicit:
            source = "rss:structured"
        else:
            source = f"rss:{field_name}"
        evaluated.append(evaluate_candidate(
            str(raw_value),
            source,
            title=title,
            confidence=0.88 if explicit else 0.62,
            boundary="explicit" if explicit else "generic",
        ))

    best, preview = choose_best_candidate(evaluated)
    if best:
        result["summary"] = best.text_clean
        result["abstract_raw"] = best.text_raw
        result["abstract_source"] = best.source
        result["abstract_quality"] = "complete"
    if preview:
        result["rss_summary"] = preview.text_clean
        if not best:
            result["abstract_quality"] = preview.quality
    elif not best and any(candidate.quality == "metadata" for candidate in evaluated):
        result["abstract_quality"] = "metadata"
    if best:
        return result

    # Embedded page metadata is uncommon in RSS, but retain the existing
    # offline fallback and apply the same strict final classification.
    raw_entry = entry.get("raw_json") or entry
    page_result = _extract_abstract_from_page_metadata(raw_entry)
    if page_result["summary"]:
        candidate = evaluate_candidate(
            page_result["summary"],
            page_result["abstract_source"],
            title=title,
            confidence=0.75,
            boundary="explicit" if page_result["abstract_source"] == "citation_abstract" else "generic",
        )
        if candidate.quality == "complete":
            result.update(page_result)
            result["summary"] = candidate.text_clean
            result["abstract_quality"] = "complete"
        elif not result["rss_summary"] and candidate.quality in {"short", "truncated"}:
            result["rss_summary"] = candidate.text_clean
            result["abstract_quality"] = candidate.quality

    return result

def _html_to_plain_text(html: str) -> str:
    """HTML 转纯文本（不做清洗，仅去标签）。"""
    if not html:
        return ""
    soup = BeautifulSoup(str(html), "html.parser")
    for tag in soup.find_all(["script", "style"]):
        tag.decompose()
    text = soup.get_text(separator=" ", strip=True)
    return re.sub(r"\s+", " ", text).strip()


def _extract_abstract_from_page_metadata(entry: dict) -> dict:
    """从 RSS entry 中存储的页面 HTML 元数据提取摘要。

    优先级：JSON-LD description > meta[description] > meta[citation_abstract]
    """
    result = {
        "summary": "",
        "abstract_raw": "",
        "abstract_source": "none",
        "abstract_error": "",
        "rss_summary": "",
    }
    # 从 content HTML 中查找 meta 标签
    html_values = []
    content = entry.get("content", [])
    if isinstance(content, list):
        html_values.extend(
            item.get("value", "") for item in content if isinstance(item, dict)
        )
    summary_val = entry.get("summary", "")
    if summary_val:
        html_values.append(summary_val)

    for html in html_values:
        if not html or len(html) < 100:
            continue
        try:
            soup = BeautifulSoup(str(html), "html.parser")

            # JSON-LD
            for script in soup.find_all("script", type="application/ld+json"):
                try:
                    ld = json.loads(script.string or "")
                    desc = ld.get("description", "")
                    if desc and len(desc) > len(result["summary"]):
                        cleaned = clean_abstract_text(desc)
                        if cleaned and is_valid_abstract(cleaned):
                            result["summary"] = cleaned
                            result["abstract_raw"] = desc
                            result["abstract_source"] = "json_ld"
                except (json.JSONDecodeError, AttributeError):
                    pass

            # meta[citation_abstract]
            meta_citation = soup.find("meta", attrs={"name": "citation_abstract"})
            if meta_citation:
                desc = meta_citation.get("content", "")
                if desc and len(desc) > len(result["summary"]):
                    cleaned = clean_abstract_text(desc)
                    if cleaned and is_valid_abstract(cleaned):
                        result["summary"] = cleaned
                        result["abstract_raw"] = desc
                        result["abstract_source"] = "citation_abstract"

            # meta[description]
            meta_desc = soup.find("meta", attrs={"name": "description"})
            if meta_desc:
                desc = meta_desc.get("content", "")
                if desc and len(desc) > len(result["summary"]):
                    cleaned = clean_abstract_text(desc)
                    if cleaned and is_valid_abstract(cleaned):
                        result["summary"] = cleaned
                        result["abstract_raw"] = desc
                        result["abstract_source"] = "page_description"

            # meta[og:description]
            meta_og = soup.find("meta", attrs={"property": "og:description"})
            if meta_og:
                desc = meta_og.get("content", "")
                if desc and len(desc) > len(result["summary"]):
                    cleaned = clean_abstract_text(desc)
                    if cleaned and is_valid_abstract(cleaned):
                        result["summary"] = cleaned
                        result["abstract_raw"] = desc
                        result["abstract_source"] = "og_description"
        except Exception as e:
            result["abstract_error"] = str(e)[:500]

    return result


# ======== 作者解析 ========

# 尾部机构/单位关键词，用于从脏作者字符串里剥离机构残留（PNAS 等）
_AFFILIATION_KEYWORDS = (
    "university", "institute", "department", "laboratory", " lab", "center",
    "centre", "college", "school", "academy", "hospital", "faculty",
)


def _scrub_author_name(name: str) -> str:
    """剥离作者名里的 URL 与尾部机构残留（PNAS 等脏字符串）。

    PNAS 等把 URL+从属机构直接拼在人名后（无分隔逗号），URL 之后基本全是
    机构信息，故 URL 处截断、保留 URL 之前的人名部分。
    """
    if not name:
        return ""
    # 若含 URL：URL 之前视为人名，URL 及之后视为从属机构残留，整段丢弃
    url_match = re.search(r"https?://", name)
    if url_match:
        name = name[: url_match.start()].strip()
    # 反复剥离尾部机构片段直至稳定
    prev = None
    while prev != name:
        prev = name
        name = re.sub(
            r",?\s+[^,]*(?:" + "|".join(_AFFILIATION_KEYWORDS) + r")[^,]*$",
            "",
            name,
            flags=re.IGNORECASE,
        )
    return name.strip(" ,;")


def _looks_like_person(fragment: str) -> bool:
    """片段是否像一个人名（词数 1-4，首字母大写为主）。"""
    fragment = fragment.strip()
    if not fragment or len(fragment) > 80:
        return False
    words = re.findall(r"[A-Za-z][A-Za-z.'\-]+", fragment)
    if not (1 <= len(words) <= 4):
        return False
    capitalized = sum(1 for w in words if w[0].isupper())
    return capitalized / len(words) >= 0.6


def _split_author_string(value: str) -> list[str]:
    """把 "A, B, C, and D" 形式的字符串切分为作者列表。

    仅当切分后片段≥2 且每片段像人名才采用切分；否则视为单作者原样返回。
    """
    if not value:
        return []
    normalized = value.strip()
    # 含 " and " 或多个逗号才尝试切分
    if " and " not in normalized.lower() and normalized.count(",") < 2:
        return [normalized] if normalized else []

    parts = re.split(r"\s*,\s*|\s+and\s+", normalized, flags=re.IGNORECASE)
    # split 后某些片段可能残留前导 "and "（逗号先切分的情况），统一剥离
    parts = [re.sub(r"^\s*and\s+", "", p, flags=re.IGNORECASE).strip() for p in parts]
    parts = [p for p in parts if p]
    if len(parts) >= 2 and all(_looks_like_person(p) for p in parts):
        return parts
    return [normalized] if normalized else []


def _normalize_author_names(names: list[str]) -> dict:
    """把一组原始作者名规整为结构化作者信息。"""
    cleaned: list[str] = []
    for raw in names:
        if not raw:
            continue
        scrubbed = _scrub_author_name(raw)
        if not scrubbed:
            continue
        # 单个 name 内若含 "A, B, and C" 形式则展开
        expanded = _split_author_string(scrubbed)
        for name in expanded:
            name = name.strip(" .,;")
            if name and name not in cleaned:
                cleaned.append(name)

    if not cleaned:
        return {
            "first": "", "second": "", "last": "",
            "last_is_corresponding": False, "all": [],
        }

    first = cleaned[0]
    second = cleaned[1] if len(cleaned) >= 2 else ""
    last = cleaned[-1] if len(cleaned) >= 2 else ""
    return {
        "first": first,
        "second": second,
        "last": last,
        "last_is_corresponding": len(cleaned) >= 2,
        "all": cleaned,
    }


def _extract_authors_crossref(item: dict) -> dict:
    """Crossref item.author: [{given, family, sequence, ...}]。"""
    raw = item.get("author") or []
    names: list[str] = []
    for a in raw:
        if not isinstance(a, dict):
            continue
        given = (a.get("given") or "").strip()
        family = (a.get("family") or "").strip()
        name = f"{given} {family}".strip() or given or family
        if name:
            names.append(name)
    # Crossref 按数组原序，sequence=first 标记一作；保持原序即可
    return _normalize_author_names(names)


def _extract_authors_from_content(entry) -> dict:
    """Wiley 兜底：从 content HTML 抽 Author(s): ... 行。"""
    for html in _content_values(entry):
        if not html:
            continue
        match = re.search(r"author\(s\)\s*:\s*(.+?)(?:</p>|<br|$)", html, re.IGNORECASE)
        if match:
            return _normalize_author_names([re.sub(r"<[^>]+>", "", match.group(1))])
    return _normalize_author_names([])


def _content_values(entry) -> list[str]:
    content = entry.get("content", [])
    if isinstance(content, list):
        return [item.get("value", "") for item in content if isinstance(item, dict)]
    return []


def _extract_authors(entry) -> dict:
    """解析作者，兼容各出版社 RSS 格式与 Crossref 回退。

    Returns: {first, second, last, last_is_corresponding, all}
    """
    # 1. Crossref 回退项
    if entry.get("_papersentry_source") == "crossref" and entry.get("_crossref"):
        return _extract_authors_crossref(entry["_crossref"])

    # 2. feedparser authors list（注意 Wiley 的 [{}] 空 dict）
    authors_raw = entry.get("authors") or []
    if isinstance(authors_raw, list):
        names = [
            a.get("name", "") for a in authors_raw
            if isinstance(a, dict) and a.get("name")
        ]
        if names:
            return _normalize_author_names(names)

    # 3. author 字符串兜底（APS/AAAS 的 "A, B, and C"）
    author_str = entry.get("author", "")
    if author_str:
        result = _normalize_author_names([author_str])
        if result["all"]:
            return result

    # 4. 从 content HTML 抽 Author(s): 行（Wiley 兜底）
    return _extract_authors_from_content(entry)


def _clean_title(title: str) -> str:
    """清理标题"""
    if not title:
        return ""
    soup = BeautifulSoup(title, "html.parser")
    return soup.get_text(strip=True)


def _crossref_date(item: dict) -> str:
    for field in ("published-online", "published-print", "published", "created"):
        date_parts = item.get(field, {}).get("date-parts", [])
        if not date_parts or not date_parts[0]:
            continue
        parts = date_parts[0]
        year = int(parts[0])
        month = int(parts[1]) if len(parts) > 1 else 1
        day = int(parts[2]) if len(parts) > 2 else 1
        try:
            return date(year, month, day).isoformat()
        except ValueError:
            continue
    return ""


def _make_request_session() -> requests.Session:
    session = requests.Session()
    session.trust_env = not settings.IGNORE_SYSTEM_PROXY
    session.headers.update({"User-Agent": settings.USER_AGENT})
    return session


def _crossref_fallback_get(session: requests.Session, endpoint: str, params: dict) -> requests.Response:
    global _CROSSREF_FALLBACK_LAST_REQUEST
    for attempt in range(2):
        with _CROSSREF_FALLBACK_GATE:
            min_interval = max(0.0, settings.CROSSREF_MIN_INTERVAL)
            elapsed = time.monotonic() - _CROSSREF_FALLBACK_LAST_REQUEST
            if elapsed < min_interval:
                time.sleep(min_interval - elapsed)
            _CROSSREF_FALLBACK_LAST_REQUEST = time.monotonic()
        response = session.get(
            endpoint,
            params=params,
            timeout=settings.REQUEST_TIMEOUT,
        )
        if response.status_code != 429 or attempt == 1:
            return response
        retry_after = response.headers.get("Retry-After", "")
        try:
            delay = float(retry_after)
        except ValueError:
            delay = max(2.0, settings.CROSSREF_MIN_INTERVAL * 2)
        response.close()
        time.sleep(min(delay, 30.0))
    return response


def _fetch_crossref_entries(feed: Feed, fallback: dict) -> list[dict]:
    """Fetch journal works from Crossref when a publisher RSS blocks access."""
    issn = fallback.get("issn", "").strip()
    if not issn:
        raise ValueError(f"{feed.title} 未配置 Crossref ISSN")

    from_date = date.today() - timedelta(days=settings.CROSSREF_LOOKBACK_DAYS)
    endpoint = f"https://api.crossref.org/journals/{quote(issn)}/works"
    params = {
        "filter": f"from-pub-date:{from_date.isoformat()}",
        "rows": settings.CROSSREF_ROWS,
        "sort": "published",
        "order": "desc",
        "select": (
            "DOI,title,URL,abstract,published-online,published-print,"
            "published,created,publisher,type"
        ),
    }
    if settings.CROSSREF_MAILTO:
        params["mailto"] = settings.CROSSREF_MAILTO
    with _make_request_session() as session:
        response = _crossref_fallback_get(session, endpoint, params)
    response.raise_for_status()

    entries = []
    for item in response.json().get("message", {}).get("items", []):
        title_values = item.get("title", [])
        title = title_values[0] if title_values else ""
        doi = item.get("DOI", "").strip()
        link = item.get("URL", "") or (f"https://doi.org/{doi}" if doi else "")
        if not title or not link:
            continue
        entries.append({
            "title": title,
            "link": link,
            "id": doi or link,
            "doi": doi,
            "published": _crossref_date(item),
            "summary": item.get("abstract", ""),
            "_papersentry_source": "crossref",
            "_crossref": item,
        })
    return entries


def _fetch_entries(feed: Feed) -> tuple[list, str]:
    """Fetch RSS entries, falling back to Crossref when configured."""
    try:
        with _make_request_session() as session:
            response = session.get(
                feed.url,
                timeout=settings.REQUEST_TIMEOUT,
                allow_redirects=True,
            )
            response.raise_for_status()
            return list(feedparser.parse(response.content).entries), "rss"
    except requests.RequestException as rss_error:
        fallback = get_feed_fallback(feed.url)
        if fallback.get("provider") != "crossref":
            raise
        try:
            entries = _fetch_crossref_entries(feed, fallback)
        except Exception as fallback_error:
            raise RuntimeError(
                f"RSS 失败 ({rss_error}); Crossref 回退失败 ({fallback_error})"
            ) from fallback_error
        print(f"  [FALLBACK] {feed.title}: RSS 不可用，Crossref 返回 {len(entries)} 条")
        return entries, "crossref"


# 抓取阶段对每条 entry 预处理出构造 Article 所需字段（含远程 TOC 发现等 IO），
# 把所有网络调用集中在并发抓取里，入库阶段只做纯 DB 操作。
def _prepare_article_fields(feed_id: int, entry) -> dict:
    title = _clean_title(entry.get("title", ""))
    link = entry.get("link", "")
    guid = entry.get("id", "") or _make_guid(link, title)

    image_url = _extract_image(entry)
    if not image_url:
        image_url = discover_remote_toc_image(link)

    summary_data = _extract_summary(entry)

    return {
        "feed_id": feed_id,
        "title": title,
        "link": link,
        "guid": guid,
        "doi": _extract_doi(entry),
        "published_at": _parse_date(
            entry.get("published", "") or entry.get("updated", "")
        ),
        "summary": summary_data["summary"],
        "abstract_raw": summary_data["abstract_raw"],
        "abstract_source": summary_data["abstract_source"],
        "abstract_error": summary_data["abstract_error"],
        "rss_summary": summary_data["rss_summary"],
        "abstract_quality": summary_data["abstract_quality"],
        "content_kind": classify_content_kind(title),
        "image_url": image_url,
        "raw_json": _to_plain(dict(entry)),
        "authors": _extract_authors(entry),
    }


def _classify_fetch_error(e: Exception) -> str:
    """把网络异常转成可读的 feed 错误信息。"""
    if isinstance(e, requests.exceptions.HTTPError):
        return f"HTTP {e.response.status_code}: {e}"
    if isinstance(e, requests.exceptions.Timeout):
        return f"请求超时 ({settings.REQUEST_TIMEOUT}s)"
    if isinstance(e, requests.exceptions.ConnectionError):
        return f"连接失败: {e}"
    return f"未知错误: {type(e).__name__}: {e}"


def _fetch_feed_result(feed: Feed) -> tuple[int, int, str, list[int]]:
    """
    抓取单个 RSS 源的新文章

    Returns:
        (new_count, total_entries, error_message)

    抓取与入库解耦：网络调用完成后才开库写入，翻译不再在此阻塞——
    新文章 title_zh 留空，后续由 translate-titles 命令补齐。
    """
    error_msg = ""
    new_article_ids: list[int] = []
    total_entries = 0

    try:
        entries, source = _fetch_entries(feed)
        total_entries = len(entries)
        prepared = [_prepare_article_fields(feed.id, e) for e in entries]

        new_article_ids = _store_feed_entries_with_ids(feed, prepared, source)

    except Exception as e:
        error_msg = _classify_fetch_error(e)
        print(f"  [ERROR] {feed.title}: {error_msg}")

    # 记录错误
    if error_msg:
        try:
            with get_session() as session:
                db_feed = session.query(Feed).filter_by(id=feed.id).first()
                if db_feed:
                    db_feed.last_checked_at = now_local_naive()
                    db_feed.last_error = error_msg[:2000]
        except Exception:
            pass

    return len(new_article_ids), total_entries, error_msg, new_article_ids


def fetch_feed(feed: Feed) -> tuple[int, int, str]:
    """抓取单个 RSS 源，保留原有三元组返回契约。"""
    new_count, total_entries, error_msg, _article_ids = _fetch_feed_result(feed)
    return new_count, total_entries, error_msg


def _store_feed_entries_with_ids(feed: Feed, prepared: list[dict], source: str) -> list[int]:
    """把预处理好的文章字段写入数据库（纯 DB 操作，无网络调用）。

    Returns: 新增文章 ID
    """
    new_article_ids: list[int] = []
    with get_session() as session:
        for fields in prepared:
            link = fields["link"]
            guid = fields["guid"]

            existing = session.query(Article).filter(
                (Article.guid == guid) | (Article.link == link)
            ).first()
            if existing:
                continue

            authors = fields.get("authors") or {}
            article = Article(
                title=fields["title"],
                title_zh="",
                link=link,
                doi=fields["doi"],
                guid=guid,
                published_at=fields["published_at"],
                summary=fields["summary"],
                abstract_raw=fields.get("abstract_raw", ""),
                abstract_source=fields.get("abstract_source", ""),
                abstract_error=fields.get("abstract_error", ""),
                rss_summary=fields.get("rss_summary", ""),
                abstract_quality=fields.get("abstract_quality", "missing"),
                content_kind=fields.get("content_kind", "article"),
                summary_zh="",
                image_url=fields["image_url"],
                raw_json=fields["raw_json"],
                first_author=authors.get("first") or None,
                second_author=authors.get("second") or None,
                last_author=authors.get("last") or None,
                last_author_is_corresponding=authors.get("last_is_corresponding", False),
                authors_json=json.dumps(authors.get("all") or [], ensure_ascii=False) if authors.get("all") else None,
                status="unread",
                starred=False,
                relevance_score=0.0,
                preference_score=0.0,
                journal_priority_score=0.0,
                final_score=0.0,
                reason="",
                matched_keywords="",
                feed_id=feed.id,
                created_at=now_local_naive(),
                updated_at=now_local_naive(),
            )
            session.add(article)
            session.flush()
            new_article_ids.append(int(article.id))

        # 更新 feed 状态
        db_feed = session.query(Feed).filter_by(id=feed.id).first()
        if db_feed:
            checked_at = now_local_naive()
            db_feed.last_checked_at = checked_at
            db_feed.last_success_at = checked_at
            db_feed.last_error = ""
            if source == "crossref":
                print(f"  [OK] {feed.title}: 已使用 Crossref 回退")

    return new_article_ids


def _store_feed_entries(feed: Feed, prepared: list[dict], source: str) -> int:
    """兼容旧调用方：写入 feed 条目并返回新增数量。"""
    return len(_store_feed_entries_with_ids(feed, prepared, source))


def _postprocess_new_articles(article_ids: list[int]) -> dict:
    """Score and translate only articles inserted by the current refresh."""
    unique_ids = list(dict.fromkeys(int(article_id) for article_id in article_ids))
    if not unique_ids:
        return {
            "status": "skipped",
            "articles": 0,
            "scored": 0,
            "titles": {"selected": 0, "translated": 0, "failed": 0},
            "summaries": {"selected": 0, "translated": 0, "failed": 0},
        }

    from .db_backup import create_consistent_backup
    from .scorer import score_article
    from .translation import backfill_summary_translations, backfill_title_translations

    backup = create_consistent_backup("before-new-article-postprocess")
    scored = 0
    with get_session() as session:
        articles = session.query(Article).filter(Article.id.in_(unique_ids)).all()
        for article in articles:
            score_article(article, session)
            article.updated_at = now_local_naive()
            scored += 1

    title_report = backfill_title_translations(
        article_ids=unique_ids,
        workers=settings.TRANSLATE_TITLE_WORKERS,
        dry_run=False,
        create_backup=False,
    )
    summary_report = backfill_summary_translations(
        article_ids=unique_ids,
        workers=settings.TRANSLATE_SUMMARY_WORKERS,
        dry_run=False,
        create_backup=False,
    )

    def counts(report: dict) -> dict:
        return {
            "selected": int(report.get("selected") or 0),
            "translated": int(report.get("translated") or 0),
            "failed": int(report.get("failed") or 0),
        }

    return {
        "status": "ok",
        "articles": len(unique_ids),
        "scored": scored,
        "titles": counts(title_report),
        "summaries": counts(summary_report),
        "backup": backup.get("backup", ""),
    }


def backfill_article_images(limit: int | None = None) -> dict:
    """Recover TOC images from raw RSS payloads already stored in SQLite."""
    checked = 0
    updated = 0
    with get_session() as session:
        query = session.query(Article).filter(
            (Article.image_url == "") | Article.image_url.is_(None),
            Article.raw_json.isnot(None),
        ).order_by(Article.id.desc())
        if limit is not None:
            query = query.limit(limit)
        for article in query.all():
            checked += 1
            image_url = _extract_image(article.raw_json or {})
            if image_url:
                article.image_url = image_url
                article.updated_at = now_local_naive()
                updated += 1
    result = {"checked": checked, "updated": updated}
    print(f"[OK] TOC 回填: 检查 {checked}, 新增图片 {updated}")
    return result


def repair_stored_article_metadata(limit: int | None = None) -> dict:
    """Re-extract cached abstracts, TOC URLs and authors from stored RSS payloads."""
    checked = 0
    summaries_updated = 0
    summaries_cleared = 0
    images_updated = 0
    authors_updated = 0
    quality_updated = 0
    kinds_updated = 0

    with get_session() as session:
        query = session.query(Article).filter(
            Article.raw_json.isnot(None)
        ).order_by(Article.final_score.desc(), Article.id.desc())
        if limit is not None:
            query = query.limit(limit)

        for article in query.all():
            checked += 1
            changed = False
            raw_entry = article.raw_json or {}
            summary_data = _extract_summary(raw_entry)
            extracted_summary = summary_data["summary"]
            extracted_quality = summary_data["abstract_quality"]
            extracted_image = _extract_image(raw_entry)
            authors = _extract_authors(raw_entry)
            current_quality = classify_abstract_quality(article.summary or "")
            current_source = (article.abstract_source or "").split(":", 1)[0]

            # 更新摘要及新字段
            if (
                extracted_summary
                and extracted_summary != (article.summary or "")
                and (current_quality != "complete" or current_source in {"content", "summary", "description", "rss", "none", ""})
            ):
                article.summary = extracted_summary
                summaries_updated += 1
                changed = True
            elif (
                not extracted_summary
                and article.summary
                and (
                    current_quality != "complete"
                    or (
                        extracted_quality in {"truncated", "short", "metadata", "missing"}
                        and current_source in {"content", "summary", "description", "rss", "none", ""}
                    )
                )
            ):
                if not (article.rss_summary or "") and current_quality in {"short", "truncated"}:
                    article.rss_summary = article.summary
                article.summary = ""
                article.abstract_source = "none"
                summaries_cleared += 1
                changed = True

            # 填充新摘要字段（如果尚未填充）
            if summary_data["abstract_raw"] and not (article.abstract_raw or ""):
                article.abstract_raw = summary_data["abstract_raw"]
                changed = True
            if extracted_summary and summary_data["abstract_source"]:
                article.abstract_source = summary_data["abstract_source"]
                changed = True
            if summary_data["abstract_error"] and not (article.abstract_error or ""):
                article.abstract_error = summary_data["abstract_error"]
                changed = True
            if summary_data["rss_summary"] and summary_data["rss_summary"] != (article.rss_summary or ""):
                article.rss_summary = summary_data["rss_summary"]
                changed = True

            final_quality = classify_abstract_quality(article.summary or "")
            if final_quality == "missing" and article.rss_summary:
                final_quality = classify_abstract_quality(article.rss_summary)
            if final_quality != (article.abstract_quality or "missing"):
                article.abstract_quality = final_quality
                quality_updated += 1
                changed = True

            content_kind = classify_content_kind(article.title or "")
            if content_kind != (article.content_kind or "article"):
                article.content_kind = content_kind
                kinds_updated += 1
                changed = True

            if extracted_image and extracted_image != (article.image_url or ""):
                article.image_url = extracted_image
                images_updated += 1
                changed = True

            # 作者重提：若解析出作者且与现值不同则更新
            if authors.get("all"):
                new_first = authors.get("first") or None
                if new_first and new_first != (article.first_author or None):
                    article.first_author = authors.get("first") or None
                    article.second_author = authors.get("second") or None
                    article.last_author = authors.get("last") or None
                    article.last_author_is_corresponding = authors.get("last_is_corresponding", False)
                    article.authors_json = json.dumps(
                        authors.get("all") or [], ensure_ascii=False
                    )
                    authors_updated += 1
                    changed = True

            if changed:
                article.updated_at = now_local_naive()

    result = {
        "checked": checked,
        "summaries_updated": summaries_updated,
        "summaries_cleared": summaries_cleared,
        "images_updated": images_updated,
        "authors_updated": authors_updated,
        "quality_updated": quality_updated,
        "kinds_updated": kinds_updated,
    }
    print(
        "[OK] 元数据修复: "
        f"检查 {checked}, 摘要更新 {summaries_updated}, "
        f"错误摘要清空 {summaries_cleared}, TOC 更新 {images_updated}, "
        f"作者更新 {authors_updated}, 质量标记 {quality_updated}, 类型标记 {kinds_updated}"
    )
    return result


def backfill_article_authors(limit: int | None = None) -> dict:
    """从已存 raw_json 重新解析并补齐作者字段（优先高相关文章）。"""
    checked = 0
    updated = 0
    with get_session() as session:
        query = session.query(Article).filter(
            Article.raw_json.isnot(None),
            (Article.first_author.is_(None)) | (Article.first_author == ""),
        ).order_by(Article.final_score.desc(), Article.id.desc())
        if limit is not None:
            query = query.limit(limit)

        for article in query.all():
            checked += 1
            authors = _extract_authors(article.raw_json or {})
            if not authors.get("all"):
                continue
            article.first_author = authors.get("first") or None
            article.second_author = authors.get("second") or None
            article.last_author = authors.get("last") or None
            article.last_author_is_corresponding = authors.get("last_is_corresponding", False)
            article.authors_json = json.dumps(
                authors.get("all") or [], ensure_ascii=False
            )
            article.updated_at = now_local_naive()
            updated += 1

    result = {"checked": checked, "updated": updated}
    print(f"[OK] 作者回填: 检查 {checked}, 更新 {updated}")
    return result


def backfill_remote_toc_images(
    *,
    feed_id: int,
    limit: int = 10,
    workers: int = 4,
    dry_run: bool = True,
    batch_size: int = 5,
) -> dict:
    """Discover bounded ScienceDirect TOC images for one explicit feed."""
    read_session = SessionLocal()
    try:
        query = read_session.query(Article).filter(
            Article.feed_id == feed_id,
            Article.content_kind == "article",
            (Article.image_url == "") | Article.image_url.is_(None),
            Article.link.contains("sciencedirect.com/science/article/pii/"),
        ).order_by(Article.final_score.desc(), Article.id.desc())
        pending = [
            (article.id, article.title or "", article.link)
            for article in query.limit(max(0, limit)).all()
        ]
    finally:
        read_session.close()

    resolved: dict[int, str] = {}
    with ThreadPoolExecutor(max_workers=max(1, min(workers, 4))) as executor:
        futures = {
            executor.submit(discover_remote_toc_image, link): article_id
            for article_id, _title, link in pending
        }
        for future in as_completed(futures):
            article_id = futures[future]
            try:
                resolved[article_id] = future.result()
            except Exception:
                resolved[article_id] = ""

    stats: dict[str, int] = {}
    records = []
    step = max(1, min(batch_size, 25))
    for offset in range(0, len(pending), step):
        batch = pending[offset:offset + step]
        session = SessionLocal()
        try:
            by_id = {
                article.id: article
                for article in session.query(Article).filter(
                    Article.id.in_([article_id for article_id, _title, _link in batch])
                ).all()
            }
            for article_id, title, link in batch:
                image_url = resolved.get(article_id, "")
                action = "not_found"
                if image_url:
                    action = "would_fill" if dry_run else "filled"
                    if not dry_run:
                        by_id[article_id].image_url = image_url
                        by_id[article_id].updated_at = now_local_naive()
                stats[action] = stats.get(action, 0) + 1
                records.append({
                    "article_id": article_id,
                    "title": title,
                    "link": link,
                    "action": action,
                    "image_url": image_url,
                    "source": "publisher_cdn" if image_url else "",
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
        "mode": "dry-run-sciencedirect-toc" if dry_run else "apply-sciencedirect-toc",
        "feed_id": feed_id,
        "checked": len(pending),
        "stats": stats,
        "records": records,
    }

def _fetch_and_prepare(feed: Feed, max_workers: int = 8) -> tuple[Feed, list[dict], str, int, str]:
    """抓取并预处理单个 feed 的文章字段（IO 密集，可在工作线程中并发执行）。

    Returns:
        (feed, prepared_fields, source, total_entries, error_msg)
    """
    try:
        entries, source = _fetch_entries(feed)
        prepared = [_prepare_article_fields(feed.id, e) for e in entries]
        return feed, prepared, source, len(entries), ""
    except Exception as e:
        return feed, [], "", 0, _classify_fetch_error(e)


def refresh_all_feeds(max_workers: int = 8) -> dict:
    """
    刷新所有活跃的 RSS 源

    抓取（网络 IO + 预处理）并发执行，入库串行，避免并发写 SQLite 冲突。
    新文章入库后统一评分，并补齐标题和完整摘要的中文翻译。

    Returns:
        {
            "total_feeds": int,
            "success_feeds": int,
            "failed_feeds": int,
            "new_articles": int,
            "errors": list[dict],
        }
    """
    # 先获取 feed 列表，避免 session detached 问题
    with get_session() as session:
        feeds_data = session.query(Feed).filter_by(active=True).order_by(
            Feed.category, Feed.title
        ).all()
        feed_list = list(feeds_data)  # expire_on_commit=False 保留属性可跨线程读

    result = {
        "total_feeds": len(feed_list),
        "success_feeds": 0,
        "failed_feeds": 0,
        "new_articles": 0,
        "errors": [],
        "postprocess": {},
    }
    new_article_ids: list[int] = []

    # 并发抓取 + 预处理
    fetch_results: list[tuple[Feed, list[dict], str, int, str]] = []
    with ThreadPoolExecutor(max_workers=max(1, max_workers)) as executor:
        futures = [executor.submit(_fetch_and_prepare, feed) for feed in feed_list]
        for future in as_completed(futures):
            fetch_results.append(future.result())

    # 串行入库
    for feed, prepared, source, total, error in fetch_results:
        print(f"[FETCH] {feed.title} ...")

        if error:
            print(f"  [ERROR] {feed.title}: {error}")
            result["failed_feeds"] += 1
            result["errors"].append({
                "feed_id": feed.id,
                "feed_title": feed.title,
                "error": error,
            })
            # 记录错误到 feed
            try:
                with get_session() as session:
                    db_feed = session.query(Feed).filter_by(id=feed.id).first()
                    if db_feed:
                        db_feed.last_checked_at = now_local_naive()
                        db_feed.last_error = error[:2000]
            except Exception:
                pass
            continue

        stored_ids = _store_feed_entries_with_ids(feed, prepared, source)
        new_article_ids.extend(stored_ids)
        new_count = len(stored_ids)
        result["success_feeds"] += 1
        result["new_articles"] += new_count
        print(f"  -> 新增 {new_count} 篇 (共 {total} 条)")

    result["postprocess"] = _postprocess_new_articles(new_article_ids)

    print(f"\n[DONE] 刷新完成: {result['success_feeds']}/{result['total_feeds']} 成功, "
          f"新增 {result['new_articles']} 篇文章, {result['failed_feeds']} 个源失败")

    return result


def refresh_single_feed(feed_id: int) -> dict:
    """刷新单个 RSS 源"""
    with get_session() as session:
        feed = session.query(Feed).filter_by(id=feed_id).first()
        if not feed:
            return {"error": f"Feed {feed_id} not found"}

        feed_title = feed.title
        print(f"[FETCH] {feed_title} ...")
        new_count, total, error, new_article_ids = _fetch_feed_result(feed)

    postprocess = _postprocess_new_articles(new_article_ids)

    return {
        "feed_id": feed_id,
        "feed_title": feed_title,
        "new_articles": new_count,
        "total_entries": total,
        "error": error,
        "postprocess": postprocess,
    }


def enrich_abstracts(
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
    """Run bounded two-stage enrichment; dry-run is the safe default."""
    from .abstract_workflow import enrich_abstracts_bounded, print_json_report

    result = enrich_abstracts_bounded(
        limit=limit,
        force=force,
        feed_id=feed_id,
        article_id=article_id,
        article_ids=article_ids,
        category=category,
        dry_run=dry_run,
        workers=workers,
        per_domain=per_domain,
        batch_size=batch_size,
        retry_errors=retry_errors,
        resume_after_id=resume_after_id,
    )
    print_json_report(result)
    return result

def debug_abstract_single(article_id: int) -> None:
    """调试单篇文章的摘要抽取：逐层输出详情。"""
    from .abstract_resolver import resolve_abstract, _fetch_page, _detect_publisher

    with get_session() as session:
        article = session.query(Article).filter_by(id=article_id).first()
        if not article:
            print(f"[ERROR] 文章 {article_id} 不存在。")
            return

        print(f"\n{'='*70}")
        print(f"文章 #{article.id}: {article.title[:80]}")
        print(f"链接: {article.link}")
        print(f"当前摘要来源: {article.abstract_source or '(空)'}")
        print(f"当前摘要长度: {len(article.summary or '')} 字符")
        print()

        # 获取页面
        if article.link:
            page = _fetch_page(article.link)
            print(f"── 页面获取 ──")
            print(f"  状态码: {page['status_code']}")
            print(f"  最终 URL: {page['final_url']}")
            print(f"  错误: {page['error'] or '(无)'}")
            print(f"  HTML 长度: {len(page['html'])} 字符")
            print(f"  出版社: {_detect_publisher(article.link)}")
            print()

        # 调用完整解析器
        rss_data = article.raw_json or {}
        res = resolve_abstract(
            url=article.link or "",
            rss_data=rss_data,
            title=article.title or "",
            doi=article.doi or "",
        )

        print(f"── 解析结果 ──")
        print(f"  abstract_source : {res['abstract_source']}")
        print(f"  abstract_error  : {res['abstract_error'] or '(无)'}")
        print(f"  rss_summary     : {len(res['rss_summary'])} 字符")
        print(f"  abstract_raw    : {len(res['abstract_raw'])} 字符")
        print(f"  abstract(cleaned): {len(res['abstract'])} 字符")
        print(f"  status_code     : {res['status_code']}")
        if res.get("related_article_doi"):
            print(f"  ── Related DOI ──")
            print(f"  related_article_doi    : {res['related_article_doi']}")
            print(f"  related_article_url    : {res.get('related_article_url', '')}")
            print(f"  related_match_reason   : {res.get('related_match_reason', '')}")
        print()

        if res["abstract"]:
            preview = res['abstract'][:1000].encode('gbk', errors='replace').decode('gbk')
            print(f"  ── 提取到的摘要（前 1000 字） ──")
            print(f"  {preview}")
        else:
            print(f"  ── 未提取到有效摘要 ──")
        print()


def debug_abstracts(limit: int = 20) -> None:
    """调试摘要清洗：输出每篇文章的摘要字段详情。"""
    with get_session() as session:
        articles = session.query(Article).order_by(
            Article.final_score.desc(), Article.id.desc()
        ).limit(limit).all()

        if not articles:
            print("[INFO] 数据库中没有文章。")
            return

        for i, article in enumerate(articles, 1):
            raw_len = len(article.abstract_raw or "")
            cleaned_len = len(article.summary or "")
            rss_len = len(article.rss_summary or "")
            print(f"\n{'='*60}")
            print(f"[{i}] #{article.id} {article.title[:80]}")
            print(f"    link            : {article.link[:80] if article.link else '(无)'}")
            print(f"    abstract_source : {article.abstract_source or '(空)'}")
            print(f"    abstract_error  : {(article.abstract_error or '(无)')[:120]}")
            print(f"    abstract_raw    : {raw_len} 字符")
            print(f"    summary(cleaned): {cleaned_len} 字符")
            print(f"    rss_summary     : {rss_len} 字符")
            print(f"    summary_zh      : {'有' if article.summary_zh else '无'}")
            if article.abstract_raw:
                print(f"    ── raw 前 300 字 ──")
                print(f"    {article.abstract_raw[:300]}")
            if article.summary:
                print(f"    ── cleaned 前 300 字 ──")
                print(f"    {article.summary[:300]}")
            print()
