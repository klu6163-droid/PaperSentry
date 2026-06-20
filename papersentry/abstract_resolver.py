"""PaperSentry 多层摘要抽取器。

模仿 Inoreader Full Content View 的思路：不只依赖 RSS description，
而是实现 RSS → meta → JSON-LD → 出版社特异性选择器 → full-content extraction
→ 从正文中定位 Abstract/Summary 区块的多层摘要抽取策略。

设计原则：
- 不下载 PDF，不绕过付费墙，不使用非法来源
- 某个源失败不能导致整个流程失败
- 每层独立 try/except，失败记录到 abstract_error，继续下一层
- 宁可保留冗余，不误删科学内容
"""

import hashlib
import json
from pathlib import Path
import re
import threading
import time
from typing import Optional
from urllib.parse import quote, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .abstract_candidates import (
    AbstractCandidate,
    choose_best_candidate,
    detect_source_conflicts,
    evaluate_candidate,
    source_profile,
    source_rank,
    title_similarity,
)
from .abstract_metadata import collect_external_abstract_candidates
from .config import settings

# Optional imports with graceful fallback
try:
    import trafilatura
    HAS_TRAFILATURA = True
except ImportError:
    HAS_TRAFILATURA = False

try:
    from readability import Document as ReadabilityDocument
    HAS_READABILITY = True
except ImportError:
    HAS_READABILITY = False

from bs4 import BeautifulSoup


# ======== HTTP 请求 ========

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)


_thread_local = threading.local()
_CROSSREF_CACHE_DIR = settings.DB_PATH.parent / "cache" / "crossref"
_CROSSREF_CACHE_TTL = 30 * 24 * 60 * 60
_CROSSREF_GATE = threading.Lock()
_CROSSREF_LAST_REQUEST = 0.0


def _make_http_session() -> requests.Session:
    session = requests.Session()
    session.trust_env = not settings.IGNORE_SYSTEM_PROXY
    retry = Retry(
        total=2,
        connect=1,
        read=1,
        status=1,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
        respect_retry_after_header=True,
    )
    session.mount("https://", HTTPAdapter(max_retries=retry, pool_connections=8, pool_maxsize=8))
    session.mount("http://", HTTPAdapter(max_retries=retry, pool_connections=8, pool_maxsize=8))
    session.headers.update({"User-Agent": settings.USER_AGENT})
    return session


def get_http_session() -> requests.Session:
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = _make_http_session()
        _thread_local.session = session
    return session


def _fetch_page(
    url: str,
    timeout: int = 20,
    session: requests.Session | None = None,
    include_external: bool = True,
    include_browser: bool = False,
) -> dict:
    """Fetch a public article HTML page without bypassing access controls."""
    result = {"status_code": None, "final_url": url, "html": "", "error": ""}
    client = session or get_http_session()
    try:
        resp = client.get(
            url,
            headers={
                "User-Agent": _BROWSER_UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
            timeout=timeout,
            allow_redirects=True,
        )
        result["status_code"] = resp.status_code
        result["final_url"] = resp.url
        if resp.status_code == 200:
            encoding = (resp.encoding or "").lower()
            if not encoding or encoding in {"iso-8859-1", "ascii"}:
                encoding = "utf-8"
            try:
                result["html"] = resp.content.decode(encoding)
            except (LookupError, UnicodeDecodeError):
                result["html"] = resp.content.decode(
                    resp.apparent_encoding or "utf-8",
                    errors="replace",
                )
        elif resp.status_code in (401, 403):
            result["error"] = f"access_restricted: HTTP {resp.status_code}"
        elif resp.status_code == 429:
            result["error"] = "rate_limited: HTTP 429"
        else:
            result["error"] = f"http_error: HTTP {resp.status_code}"
    except requests.exceptions.Timeout:
        result["error"] = f"timeout: {timeout}s"
    except requests.exceptions.ConnectionError as exc:
        result["error"] = f"connection_error: {exc}"
    except requests.exceptions.TooManyRedirects:
        result["error"] = "redirect_error: too many redirects"
    except Exception as exc:
        result["error"] = f"request_error: {type(exc).__name__}: {exc}"
    return result


def _cache_path(kind: str, value: str) -> Path:
    digest = hashlib.sha256(f"{kind}:{value.lower().strip()}".encode("utf-8")).hexdigest()
    return _CROSSREF_CACHE_DIR / f"{digest}.json"


def _crossref_wait() -> None:
    global _CROSSREF_LAST_REQUEST
    min_interval = max(0.0, settings.CROSSREF_MIN_INTERVAL)
    if min_interval <= 0:
        return
    with _CROSSREF_GATE:
        elapsed = time.time() - _CROSSREF_LAST_REQUEST
        if elapsed < min_interval:
            time.sleep(min_interval - elapsed)
        _CROSSREF_LAST_REQUEST = time.time()


def _crossref_json(
    kind: str,
    value: str,
    url: str,
    *,
    params: dict | None = None,
    session: requests.Session | None = None,
) -> tuple[dict | None, int | None, str]:
    """Return cached Crossref JSON or fetch it with bounded retries."""
    path = _cache_path(kind, value)
    try:
        if path.exists() and (time.time() - path.stat().st_mtime) <= _CROSSREF_CACHE_TTL:
            return json.loads(path.read_text(encoding="utf-8")), 200, ""
    except (OSError, json.JSONDecodeError):
        pass

    client = session or get_http_session()
    query_params = dict(params or {})
    if settings.CROSSREF_MAILTO and "mailto" not in query_params:
        query_params["mailto"] = settings.CROSSREF_MAILTO
    _crossref_wait()
    try:
        response = client.get(url, params=query_params or None, timeout=15)
    except requests.exceptions.Timeout:
        return None, None, "timeout: Crossref 15s"
    except requests.exceptions.ConnectionError as exc:
        return None, None, f"connection_error: Crossref {exc}"
    except Exception as exc:
        return None, None, f"request_error: Crossref {type(exc).__name__}: {exc}"

    if response.status_code == 429:
        return None, 429, "rate_limited: Crossref HTTP 429"
    if response.status_code != 200:
        return None, response.status_code, f"http_error: Crossref HTTP {response.status_code}"

    try:
        payload = response.json()
    except ValueError as exc:
        return None, response.status_code, f"parse_error: Crossref JSON {exc}"

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_suffix(".tmp")
        temp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        temp_path.replace(path)
    except OSError:
        pass
    return payload, response.status_code, ""

# ======== 摘要清洗（从 parser.py 导入） ========

def _get_cleaner():
    """延迟导入避免循环依赖。"""
    from .parser import clean_abstract_text, is_valid_abstract, classify_abstract_quality
    return clean_abstract_text, is_valid_abstract


# ======== Layer 2: HTML meta 标签 ========

# 按优先级排列的 meta 标签选择器
_META_SELECTORS = [
    # 高优先级：学术期刊专用
    {"name": "citation_abstract"},
    {"name": "dc.description"},
    {"name": "DC.Description"},
    {"name": "dc.description.abstract"},
    {"name": "DC.Description.Abstract"},
    {"name": "dcterms.abstract"},
    # 中优先级：通用 description
    {"name": "description"},
    {"property": "og:description"},
    {"name": "twitter:description"},
]


def _extract_from_meta(soup: BeautifulSoup) -> tuple[str, str, str]:
    """从 HTML meta 标签提取摘要。

    Returns: (raw_text, source_tag, error)
    """
    clean_abstract_text, is_valid_abstract = _get_cleaner()

    best_raw = ""
    best_source = ""

    for selector in _META_SELECTORS:
        tag = soup.find("meta", attrs=selector)
        if not tag:
            continue
        content = tag.get("content", "").strip()
        if not content:
            continue
        # 取最长的有效候选
        if len(content) > len(best_raw):
            cleaned = clean_abstract_text(content)
            if cleaned and is_valid_abstract(cleaned):
                best_raw = content
                best_source = selector.get("name") or selector.get("property", "")

    if best_raw:
        return best_raw, best_source, ""
    return "", "", ""


# ======== Layer 3: JSON-LD / Structured Data ========

def _extract_from_jsonld(soup: BeautifulSoup) -> tuple[str, str, str]:
    """从 JSON-LD structured data 提取摘要。

    Returns: (raw_text, source_field, error)
    """
    clean_abstract_text, is_valid_abstract = _get_cleaner()

    best_raw = ""
    best_source = ""
    errors = []

    scripts = soup.find_all("script", type="application/ld+json")
    for script in scripts:
        try:
            data = json.loads(script.string or "")
        except (json.JSONDecodeError, TypeError):
            continue

        # 兼容 dict 和 list
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            # 按优先级检查字段
            for field in ("abstract", "description", "articleBody", "about"):
                val = item.get(field, "")
                if not val or not isinstance(val, str):
                    continue
                if field == "headline":
                    continue  # 标题不能当摘要
                if len(val) > len(best_raw):
                    cleaned = clean_abstract_text(val)
                    if cleaned and is_valid_abstract(cleaned):
                        best_raw = val
                        best_source = f"json_ld.{field}"

    if best_raw:
        return best_raw, best_source, "; ".join(errors) if errors else ""
    return "", "", "; ".join(errors) if errors else ""


# ======== Layer 4: 出版社特异性选择器 ========

def _detect_publisher(url: str) -> str:
    """根据 URL 域名识别出版社。"""
    host = urlparse(url).netloc.lower()
    if "science.org" in host:
        return "aaas"
    if "nature.com" in host:
        return "nature"
    if "wiley.com" in host or "onlinelibrary.wiley.com" in host:
        return "wiley"
    if "sciencedirect.com" in host or "elsevier.com" in host:
        return "elsevier"
    if "acs.org" in host:
        return "acs"
    if "pnas.org" in host:
        return "pnas"
    if "rsc.org" in host:
        return "rsc"
    if "springer.com" in host or "springerlink.com" in host:
        return "springer"
    if "oup.com" in host or "academic.oup.com" in host:
        return "oup"
    return "unknown"


# 出版社特异性 CSS 选择器列表（按优先级）
_PUBLISHER_SELECTORS = {
    "aaas": [
        # Science / Science Advances / Science Robotics etc.
        'section[id*="abstract"]',
        'div[id*="abstract"]',
        'section[class*="abstract"]',
        'div[class*="abstract"]',
        '.article-abstract',
        '#abstract',
    ],
    "nature": [
        '#Abs1',
        '#Abs1-content',
        'section[data-title="Abstract"]',
        'section[aria-labelledby*="Abs"]',
        'section[id^="Abs"]',
        '#abstract',
        'div[id*="abstract"]',
    ],
    "wiley": [
        '.article-section__abstract',
        '.abstract-group',
        'section[id*="abstract"]',
        'div[class*="abstract"]',
        '#abstract',
    ],
    "elsevier": [
        '#abstracts',
        '.abstract',
        '.abstract.author',
        'div.Abstracts',
        'section[id*="abstract"]',
        '#abstract',
    ],
    "acs": [
        '.article_abstract',
        'div[class*="abstract"]',
        'section[id*="abstract"]',
        '#abstract',
        'meta[name="citation_abstract"]',  # ACS 也常在 meta 里
    ],
    "pnas": [
        '.article__abstract',
        'section[id*="abstract"]',
        'div[class*="abstract"]',
        '#abstract',
    ],
    "rsc": [
        '.abstract',
        'div[class*="abstract"]',
        'section[id*="abstract"]',
        '#abstract',
    ],
    "springer": [
        '#Abs1-content',
        'section[class*="Abstract"]',
        'div[class*="abstract"]',
        '#abstract',
    ],
    "oup": [
        '.abstract',
        'section[class*="abstract"]',
        '#abstract',
    ],
}


def _extract_from_publisher_selector(soup: BeautifulSoup, url: str) -> tuple[str, str, str]:
    """使用出版社特异性 CSS 选择器提取摘要。

    Returns: (raw_text, source_info, error)
    """
    clean_abstract_text, is_valid_abstract = _get_cleaner()
    publisher = _detect_publisher(url)
    selectors = _PUBLISHER_SELECTORS.get(publisher, [])

    for selector in selectors:
        try:
            elements = soup.select(selector)
        except Exception:
            continue
        for el in elements:
            # 如果是 meta 标签，取 content 属性
            if el.name == "meta":
                content = el.get("content", "").strip()
                if content:
                    cleaned = clean_abstract_text(content)
                    if cleaned and is_valid_abstract(cleaned):
                        return content, f"publisher_selector:{publisher}:{selector}", ""
                continue
            # 否则取文本内容
            text = el.get_text(separator=" ", strip=True)
            if text:
                cleaned = clean_abstract_text(text)
                if cleaned and is_valid_abstract(cleaned):
                    return text, f"publisher_selector:{publisher}:{selector}", ""

    # Fallback: 尝试 h2/h3/h4 文本为 Abstract 后的段落
    fallback_text, fallback_source = _extract_after_heading(soup, publisher)
    if fallback_text:
        cleaned = clean_abstract_text(fallback_text)
        if cleaned and is_valid_abstract(cleaned):
            return fallback_text, fallback_source, ""

    return "", "", ""


def _extract_after_heading(soup: BeautifulSoup, publisher: str) -> tuple[str, str]:
    """在 h2/h3/h4 中找 Abstract/Summary 标题，收集后续段落直到下一个标题。"""
    heading_keywords = {"abstract", "summary", "摘要", "significance"}
    stop_headings = {
        "introduction", "results", "discussion", "conclusion",
        "materials and methods", "methods", "experimental",
        "references", "acknowledgments", "acknowledgements",
        "supplementary", "supporting information",
        "figures", "tables", "data availability",
    }

    for heading_tag in ("h1", "h2", "h3", "h4"):
        for heading in soup.find_all(heading_tag):
            heading_text = heading.get_text(strip=True).lower().rstrip(":")
            if heading_text not in heading_keywords:
                continue

            # 收集后续兄弟元素中的段落
            paragraphs = []
            sibling = heading.find_next_sibling()
            while sibling:
                # 遇到下一个标题则停止
                if sibling.name in ("h1", "h2", "h3", "h4"):
                    sibling_text = sibling.get_text(strip=True).lower().rstrip(":")
                    if sibling_text in stop_headings or sibling_text in heading_keywords:
                        break
                # 收集段落
                if sibling.name == "p":
                    p_text = sibling.get_text(separator=" ", strip=True)
                    if p_text:
                        paragraphs.append(p_text)
                elif sibling.name in ("div", "section"):
                    # 容器内可能嵌套 p
                    for p in sibling.find_all("p"):
                        p_text = p.get_text(separator=" ", strip=True)
                        if p_text:
                            paragraphs.append(p_text)
                sibling = sibling.find_next_sibling()

            if paragraphs:
                combined = " ".join(paragraphs)
                source = f"after_heading:{publisher}:{heading_tag}"
                return combined, source

    return "", ""


# ======== Layer 5a: trafilatura ========

def _extract_from_trafilatura(html: str) -> tuple[str, str, str]:
    """使用 trafilatura 提取全文，然后定位 Abstract 区块。

    Returns: (raw_text, source_info, error)
    """
    if not HAS_TRAFILATURA:
        return "", "", "trafilatura 未安装"

    clean_abstract_text, is_valid_abstract = _get_cleaner()

    try:
        # 优先精确模式
        full_text = trafilatura.extract(
            html,
            include_comments=False,
            include_tables=False,
            no_fallback=False,
            favor_precision=True,
        )
        if not full_text:
            # 回退到召回模式
            full_text = trafilatura.extract(
                html,
                include_comments=False,
                include_tables=False,
                no_fallback=False,
                favor_recall=True,
            )
    except Exception as e:
        return "", "", f"trafilatura 提取失败: {e}"

    if not full_text:
        return "", "", "trafilatura 返回空"

    # 从全文中定位 Abstract 区块
    abstract_text = extract_abstract_section_from_text(full_text)
    if abstract_text:
        cleaned = clean_abstract_text(abstract_text)
        if cleaned and is_valid_abstract(cleaned):
            return abstract_text, "trafilatura", ""

    return "", "", ""


# ======== Layer 5b: readability-lxml ========

def _extract_from_readability(html: str) -> tuple[str, str, str]:
    """使用 readability-lxml 提取正文 HTML，然后定位 Abstract 区块。

    Returns: (raw_text, source_info, error)
    """
    if not HAS_READABILITY:
        return "", "", "readability-lxml 未安装"

    clean_abstract_text, is_valid_abstract = _get_cleaner()

    try:
        doc = ReadabilityDocument(html)
        content_html = doc.summary()
    except Exception as e:
        return "", "", f"readability 提取失败: {e}"

    if not content_html:
        return "", "", "readability 返回空"

    # 从提取的 HTML 中定位 Abstract 区块
    soup = BeautifulSoup(content_html, "html.parser")
    abstract_text = extract_abstract_section_from_soup(soup)
    if abstract_text:
        cleaned = clean_abstract_text(abstract_text)
        if cleaned and is_valid_abstract(cleaned):
            return abstract_text, "readability", ""

    return "", "", ""


# ======== Layer 6: 通用正文 Abstract 区块定位 ========

_SECTION_STOP_HEADINGS = {
    "introduction", "results", "result and discussion",
    "results and discussion", "discussion", "conclusion",
    "conclusions", "materials and methods", "methods",
    "experimental", "experimental section", "experimental procedures",
    "references", "acknowledgments", "acknowledgements",
    "supplementary materials", "supplementary information",
    "supporting information", "data availability",
    "conflict of interest", "competing interests",
    "author contributions", "figures", "tables",
    "notes and references",
}


def extract_abstract_section_from_text(text: str) -> str:
    """从纯文本中定位 Abstract/Summary 区块。

    逻辑：
    1. 找到 Abstract / ABSTRACT / Summary / 摘要 标题
    2. 从标题后开始收集文本
    3. 遇到 Introduction / Results / Discussion / Methods / References 等停止
    4. 返回中间文本
    5. 如果没有标题，不把整篇正文当 abstract
    6. 如果提取内容少于 120 字，返回空
    """
    if not text:
        return ""

    lines = text.split("\n")
    abstract_start = None
    abstract_lines = []

    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue

        lower = stripped.lower().rstrip(":")

        # 检测 Abstract 标题行
        if abstract_start is None:
            if lower in ("abstract", "summary", "摘要", "graphical abstract"):
                abstract_start = i
                continue
            # 也接受 "Abstract: xxx" 形式（标题和内容在同一行）
            if re.match(r"^abstract\s*[:\n]", stripped, re.IGNORECASE):
                abstract_start = i
                rest = re.sub(r"^abstract\s*:\s*", "", stripped, flags=re.IGNORECASE).strip()
                if rest:
                    abstract_lines.append(rest)
                continue
            continue

        # 已经在 Abstract 区块内，检测停止标题
        if lower in _SECTION_STOP_HEADINGS:
            break
        # 也检测带编号的标题如 "1. Introduction"
        if re.match(r"^\d+\.?\s+", stripped):
            clean_heading = re.sub(r"^\d+\.?\s+", "", stripped).lower()
            if clean_heading in _SECTION_STOP_HEADINGS:
                break

        abstract_lines.append(stripped)

    if abstract_start is None or not abstract_lines:
        return ""

    result = " ".join(abstract_lines).strip()
    # 至少 120 字才算有效
    if len(result) < 120:
        return ""
    return result


def extract_abstract_section_from_soup(soup: BeautifulSoup) -> str:
    """从 BeautifulSoup 对象中定位 Abstract/Summary 区块。

    逻辑：
    1. 找 h1/h2/h3/h4/div/span 中文本为 Abstract / Summary / 摘要 的元素
    2. 从该元素后面的 sibling 或父级容器中收集 p 标签
    3. 遇到 Introduction / Results / Discussion / Methods / References 等标题停止
    4. 避免收集导航栏、推荐文章、图注、参考文献
    5. 返回拼接后的多段文本
    """
    heading_keywords = {"abstract", "summary", "摘要", "significance"}

    for heading_tag in ("h1", "h2", "h3", "h4", "div", "span"):
        for heading in soup.find_all(heading_tag):
            heading_text = heading.get_text(strip=True).lower().rstrip(":")
            if heading_text not in heading_keywords:
                continue

            # 收集后续兄弟元素中的段落
            paragraphs = []
            sibling = heading.find_next_sibling()
            while sibling:
                if sibling.name in ("h1", "h2", "h3", "h4"):
                    sib_text = sibling.get_text(strip=True).lower().rstrip(":")
                    if sib_text in _SECTION_STOP_HEADINGS or sib_text in heading_keywords:
                        break
                if sibling.name == "p":
                    p_text = sibling.get_text(separator=" ", strip=True)
                    if p_text:
                        paragraphs.append(p_text)
                elif sibling.name in ("div", "section"):
                    for p in sibling.find_all("p"):
                        p_text = p.get_text(separator=" ", strip=True)
                        if p_text:
                            paragraphs.append(p_text)
                sibling = sibling.find_next_sibling()

            combined = " ".join(paragraphs).strip()
            if combined and len(combined) >= 120:
                return combined

    return ""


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


def _collect_rss_candidates(
    rss_data: dict,
    title: str,
    final_url: str,
) -> list[AbstractCandidate]:
    from .parser import (
        _extract_rsc_structured_abstract,
        _html_to_plain_text,
    )

    candidates = []
    values = []
    content = rss_data.get("content", [])
    if isinstance(content, list):
        values.extend(
            ("content", item.get("value", ""))
            for item in content
            if isinstance(item, dict)
        )
    for field in ("summary", "abstract", "dc_description", "description"):
        value = rss_data.get(field, "")
        if value:
            values.append((field, value))

    link = str(rss_data.get("link", "") or final_url or "")
    is_rsc = "rsc.org" in link.lower()
    if is_rsc:
        for _field, raw in values:
            text = _extract_rsc_structured_abstract(str(raw))
            if text:
                candidates.append(evaluate_candidate(
                    text,
                    "rss:rsc_structured",
                    title=title,
                    final_url=final_url,
                    confidence=0.92,
                    boundary="explicit",
                ))
                break
        return candidates

    for field, raw in values:
        if not raw:
            continue
        plain = _html_to_plain_text(str(raw))
        explicit = (
            field in {"abstract", "dc_description"}
            or bool(re.search(r"(?:^|\n)\s*abstract\s*:?(?:\n|$)", str(raw), re.I))
            or rss_data.get("_papersentry_source") == "crossref"
        )
        if rss_data.get("_papersentry_source") == "crossref":
            source = "crossref"
        elif explicit and "wiley.com" in link.lower():
            source = "rss:wiley_abstract"
        elif explicit:
            source = "rss:structured"
        else:
            source = f"rss:{field}"
        candidates.append(evaluate_candidate(
            str(raw) if str(raw).strip() else plain,
            source,
            title=title,
            final_url=final_url,
            confidence=0.88 if explicit else 0.62,
            boundary="explicit" if explicit else "generic",
        ))
    return _dedupe_candidates(candidates)


def _normalize_doi(value: str) -> str:
    normalized = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", value or "", flags=re.I)
    return normalized.strip().lower()


def _page_identity_matches(
    soup: BeautifulSoup,
    title: str,
    doi: str,
) -> tuple[bool, str]:
    title_tag = (
        soup.find("meta", attrs={"name": "citation_title"})
        or soup.find("meta", attrs={"name": "dc.title"})
        or soup.find("meta", attrs={"property": "og:title"})
    )
    page_title = title_tag.get("content", "").strip() if title_tag else ""
    doi_tag = (
        soup.find("meta", attrs={"name": "citation_doi"})
        or soup.find("meta", attrs={"name": "dc.identifier"})
    )
    page_doi = doi_tag.get("content", "").strip() if doi_tag else ""

    if doi and page_doi and _normalize_doi(doi) != _normalize_doi(page_doi):
        return False, f"page DOI mismatch: expected {doi}, got {page_doi}"
    if title and page_title:
        similarity = title_similarity(title, page_title)
        if similarity < 0.65:
            return False, f"page title similarity {similarity:.3f} below 0.650"
    return True, ""

def _collect_meta_candidates(
    soup: BeautifulSoup,
    title: str,
    final_url: str,
    status_code: int | None,
) -> list[AbstractCandidate]:
    candidates = []
    for selector in _META_SELECTORS:
        for tag in soup.find_all("meta", attrs=selector):
            raw = tag.get("content", "").strip()
            if not raw:
                continue
            label = selector.get("name") or selector.get("property", "")
            normalized = label.lower()
            explicit = normalized in {
                "citation_abstract",
                "dc.description.abstract",
                "dcterms.abstract",
            }
            source = f"article_meta:{normalized}"
            candidates.append(evaluate_candidate(
                raw,
                source,
                title=title,
                final_url=final_url,
                status_code=status_code,
                confidence=0.96 if explicit else 0.65,
                boundary="explicit" if explicit else "generic",
            ))
    return _dedupe_candidates(candidates)


def _iter_jsonld_nodes(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            if isinstance(child, (dict, list)):
                yield from _iter_jsonld_nodes(child)
    elif isinstance(value, list):
        for child in value:
            yield from _iter_jsonld_nodes(child)


def _collect_jsonld_candidates(
    soup: BeautifulSoup,
    title: str,
    final_url: str,
    status_code: int | None,
) -> list[AbstractCandidate]:
    candidates = []
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            payload = json.loads(script.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        for item in _iter_jsonld_nodes(payload):
            item_type = item.get("@type", "")
            types = item_type if isinstance(item_type, list) else [item_type]
            normalized_types = {str(value).lower() for value in types}
            if not normalized_types.intersection({"article", "scholarlyarticle"}):
                continue
            for field in ("abstract", "description"):
                raw = item.get(field, "")
                if not isinstance(raw, str) or not raw.strip():
                    continue
                explicit = field == "abstract"
                candidates.append(evaluate_candidate(
                    raw,
                    f"json_ld:{field}",
                    title=title,
                    final_url=final_url,
                    status_code=status_code,
                    confidence=0.9 if explicit else 0.62,
                    boundary="explicit" if explicit else "generic",
                ))
    return _dedupe_candidates(candidates)


def _collect_publisher_candidates(
    soup: BeautifulSoup,
    url: str,
    title: str,
    status_code: int | None,
) -> list[AbstractCandidate]:
    publisher = _detect_publisher(url)
    candidates = []
    for selector in _PUBLISHER_SELECTORS.get(publisher, []):
        try:
            elements = soup.select(selector)
        except Exception:
            continue
        for element in elements:
            raw = (
                element.get("content", "").strip()
                if element.name == "meta"
                else element.get_text(" ", strip=True)
            )
            if not raw:
                continue
            raw = re.sub(r"^\s*abstract\s*:?\s+", "", raw, flags=re.IGNORECASE)
            candidates.append(evaluate_candidate(
                raw,
                f"publisher_selector:{publisher}:{selector}",
                title=title,
                final_url=url,
                status_code=status_code,
                confidence=0.98,
                boundary="explicit",
            ))
    heading_text, heading_source = _extract_after_heading(soup, publisher)
    if heading_text:
        candidates.append(evaluate_candidate(
            heading_text,
            heading_source,
            title=title,
            final_url=url,
            status_code=status_code,
            confidence=0.94,
            boundary="explicit",
        ))
    return _dedupe_candidates(candidates)


def _jats_to_text(value: str) -> str:
    if not value:
        return ""
    try:
        soup = BeautifulSoup(value, "xml")
    except Exception:
        soup = BeautifulSoup(value, "html.parser")
    return re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()


def _crossref_doi_candidate(
    doi: str,
    title: str,
    session: requests.Session | None,
) -> AbstractCandidate:
    payload, status, error = _crossref_json(
        "doi",
        doi,
        f"https://api.crossref.org/works/{doi}",
        session=session,
    )
    if not payload:
        return evaluate_candidate(
            "",
            "crossref",
            title=title,
            status_code=status,
            error=error,
            confidence=0.0,
            boundary="explicit",
        )
    item = payload.get("message", {})
    returned_doi = str(item.get("DOI", "") or "")
    doi_match = returned_doi.lower().strip() == doi.lower().strip()
    item_titles = item.get("title", [])
    matched_title = str(item_titles[0] if item_titles else "")
    raw = _jats_to_text(str(item.get("abstract", "") or ""))
    if not raw:
        error = "Crossref has no abstract field"
    return evaluate_candidate(
        raw,
        "crossref",
        title=title,
        status_code=status,
        error=error,
        confidence=0.95,
        boundary="explicit",
        matched_title=matched_title,
        doi_match=doi_match,
    )


def _crossref_title_candidate(
    title: str,
    session: requests.Session | None,
) -> tuple[AbstractCandidate, str]:
    payload, status, error = _crossref_json(
        "title",
        title,
        "https://api.crossref.org/works",
        params={"query.title": title, "rows": 5, "select": "DOI,title,abstract"},
        session=session,
    )
    if not payload:
        return evaluate_candidate(
            "",
            "crossref_title_search",
            title=title,
            status_code=status,
            error=error,
            confidence=0.0,
            boundary="explicit",
            matched_title="",
        ), ""

    items = payload.get("message", {}).get("items", [])
    ranked = []
    for item in items:
        titles = item.get("title", [])
        matched_title = titles[0] if titles else ""
        ranked.append((title_similarity(title, matched_title), item, matched_title))
    if not ranked:
        return evaluate_candidate(
            "",
            "crossref_title_search",
            title=title,
            status_code=status,
            error="Crossref title search returned no results",
            confidence=0.0,
            boundary="explicit",
            matched_title="",
        ), ""

    similarity, item, matched_title = max(ranked, key=lambda row: row[0])
    raw = _jats_to_text(str(item.get("abstract", "") or ""))
    if not raw:
        error = f"Crossref title match {similarity:.3f} has no abstract"
    candidate = evaluate_candidate(
        raw,
        "crossref_title_search",
        title=title,
        status_code=status,
        error=error,
        confidence=0.88,
        boundary="explicit",
        matched_title=matched_title,
    )
    return candidate, str(item.get("DOI", "") or "") if similarity >= 0.86 else ""

# ======== 主入口 ========

def _extract_from_crossref(doi: str) -> tuple[str, str, str]:
    """从 Crossref API 获取摘要（JATS XML 格式）。

    Returns: (raw_text, source_info, error)
    """
    if not doi:
        return "", "", "无 DOI"

    clean_abstract_text, is_valid_abstract = _get_cleaner()

    try:
        resp = get_http_session().get(
            f"https://api.crossref.org/works/{doi}",
            timeout=15,
        )
        if resp.status_code != 200:
            return "", "", f"Crossref HTTP {resp.status_code}"

        data = resp.json().get("message", {})
        abstract = data.get("abstract", "")
        if not abstract:
            return "", "", "Crossref 无 abstract 字段"

        # JATS XML → 纯文本
        soup = BeautifulSoup(abstract, "html.parser")
        text = soup.get_text(separator=" ", strip=True)
        if not text:
            return "", "", "Crossref abstract 解析为空"

        cleaned = clean_abstract_text(text)
        if cleaned and is_valid_abstract(cleaned):
            return text, "crossref", ""
        return "", "", "Crossref abstract 未通过有效性验证"

    except Exception as e:
        return "", "", f"Crossref 请求失败: {e}"


def _extract_from_crossref_by_title(title: str) -> tuple[str, str, str, str]:
    """通过标题在 Crossref 中搜索 DOI 和摘要。

    Returns: (doi, raw_text, source_info, error)
    """
    if not title:
        return "", "", "", "无标题"

    clean_abstract_text, is_valid_abstract = _get_cleaner()

    try:
        resp = get_http_session().get(
            "https://api.crossref.org/works",
            params={"query.title": title, "rows": 1},
            timeout=15,
        )
        if resp.status_code != 200:
            return "", "", "", f"Crossref search HTTP {resp.status_code}"

        items = resp.json().get("message", {}).get("items", [])
        if not items:
            return "", "", "", "Crossref search 无结果"

        item = items[0]
        doi = item.get("DOI", "")
        abstract = item.get("abstract", "")

        if abstract:
            soup = BeautifulSoup(abstract, "html.parser")
            text = soup.get_text(separator=" ", strip=True)
            if text:
                cleaned = clean_abstract_text(text)
                if cleaned and is_valid_abstract(cleaned):
                    return doi, text, "crossref_title_search", ""

        # 有 DOI 但没有 abstract
        return doi, "", "", "Crossref search 无 abstract" if doi else "Crossref search 无结果"

    except Exception as e:
        return "", "", "", f"Crossref search 失败: {e}"


def _resolve_related_doi_fallback(
    related_doi: str,
    title: str,
    session: requests.Session | None = None,
) -> list[AbstractCandidate]:
    """Fetch abstracts for a related Wiley research DOI (OpenAlex → Crossref)."""
    from .abstract_metadata import (
        _get_json,
        openalex_candidate,
    )

    if not related_doi:
        return []

    client = session or get_http_session()
    candidates: list[AbstractCandidate] = []

    # 1. OpenAlex by DOI
    openalex_payload, status, error = _get_json(
        "openalex",
        related_doi,
        f"https://api.openalex.org/works/{quote(f'https://doi.org/{related_doi}', safe='')}",
        session=client,
    )
    candidate = openalex_candidate(
        openalex_payload, related_doi, title, status=status, error=error,
    )
    # Override source to indicate related DOI origin
    if candidate.text_clean:
        candidate.source = "related_doi:openalex"
        candidate.source_rank = source_rank("related_doi:openalex")
        candidates.append(candidate)

    # 2. Crossref by DOI (only if OpenAlex failed)
    if not candidates or not any(c.quality == "complete" for c in candidates):
        crossref_payload, status, error = _crossref_json(
            "doi",
            related_doi,
            f"https://api.crossref.org/works/{related_doi}",
            session=client,
        )
        if crossref_payload:
            item = crossref_payload.get("message", {})
            returned_doi = str(item.get("DOI", "") or "")
            raw = _jats_to_text(str(item.get("abstract", "") or ""))
            matched_title = str((item.get("title") or [""])[0])
            if raw:
                candidate = evaluate_candidate(
                    raw,
                    "related_doi:crossref",
                    title=title,
                    status_code=status,
                    error=error,
                    confidence=0.92,
                    boundary="explicit",
                    matched_title=matched_title,
                    doi_match=(
                        returned_doi.lower().strip()
                        == related_doi.lower().strip()
                    ),
                )
                candidates.append(candidate)

    return [c for c in candidates if c.text_clean]


def resolve_abstract(
    url: str,
    rss_data: dict = None,
    title: str = "",
    doi: str = "",
    session: requests.Session | None = None,
    include_external: bool = True,
    include_browser: bool = False,
) -> dict:
    """Collect every available candidate, then make one auditable decision."""
    candidates: list[AbstractCandidate] = []
    errors = []
    status_code = None
    final_url = url
    doi_found = ""

    if rss_data:
        candidates.extend(_collect_rss_candidates(rss_data, title, url))

    if url:
        page = _fetch_page(url, session=session)
        status_code = page["status_code"]
        final_url = page["final_url"]
        if page["error"]:
            errors.append(f"page_fetch: {page['error']}")
        elif page["html"]:
            soup = BeautifulSoup(page["html"], "html.parser")
            identity_ok, identity_error = _page_identity_matches(soup, title, doi)
            if identity_ok:
                candidates.extend(_collect_meta_candidates(soup, title, final_url, status_code))
                candidates.extend(_collect_jsonld_candidates(soup, title, final_url, status_code))
                candidates.extend(_collect_publisher_candidates(soup, final_url, title, status_code))
            else:
                errors.append(f"page_identity: {identity_error}")

            for extractor, source_name, confidence in (
                (_extract_from_trafilatura, "trafilatura", 0.82),
                (_extract_from_readability, "readability", 0.80),
            ):
                if not identity_ok:
                    continue
                raw, _source, error = extractor(page["html"])
                if raw:
                    candidates.append(evaluate_candidate(
                        raw,
                        source_name,
                        title=title,
                        final_url=final_url,
                        status_code=status_code,
                        confidence=confidence,
                        boundary="explicit",
                    ))
                elif error and "未安装" not in error:
                    errors.append(f"{source_name}: {error}")

            body_text = extract_abstract_section_from_soup(soup) if identity_ok else ""
            if body_text:
                candidates.append(evaluate_candidate(
                    body_text,
                    "body_abstract_section",
                    title=title,
                    final_url=final_url,
                    status_code=status_code,
                    confidence=0.88,
                    boundary="explicit",
                ))
        else:
            errors.append("page_fetch: empty HTML")
    elif not doi:
        errors.append("page_fetch: no article URL")

    # Crossref is collected even if a page/RSS candidate exists. This prevents
    # an early, low-quality candidate from hiding a stronger DOI-bound abstract.
    if doi:
        candidates.append(_crossref_doi_candidate(doi, title, session))
    elif title:
        title_candidate, doi_found = _crossref_title_candidate(title, session)
        candidates.append(title_candidate)

    candidates = _dedupe_candidates(candidates)
    best_before_external, _preview_before_external = choose_best_candidate(candidates)

    # Related DOI fallback for Wiley TOC / cover wrapper entries
    if include_external and best_before_external is None:
        from .abstract_candidates import (
            extract_related_doi_from_errors,
            is_wiley_toc_cover_wrapper,
        )

        all_errors = [c.error for c in candidates if c.error]
        related_doi = extract_related_doi_from_errors(all_errors)


        if is_wiley_toc_cover_wrapper(title, doi):
            if related_doi:
                related = _resolve_related_doi_fallback(
                    related_doi, title, session,
                )
                if related:
                    candidates.extend(related)
                    candidates = _dedupe_candidates(candidates)
                    best_before_external, _preview_before_external = choose_best_candidate(candidates)

    lookup_doi = doi or doi_found
    if include_external and best_before_external is None and lookup_doi:
        candidates.extend(collect_external_abstract_candidates(
            lookup_doi,
            title,
            session=session or get_http_session(),
        ))

    browser_result = {}
    best_before_browser, _preview_before_browser = choose_best_candidate(_dedupe_candidates(candidates))
    if include_browser and best_before_browser is None and url and lookup_doi:
        from .camoufox_resolver import resolve_with_camoufox

        browser_result = resolve_with_camoufox(url, title, lookup_doi)
        if browser_result.get("status") == "ok":
            for item in browser_result.get("candidates", []):
                try:
                    candidates.append(AbstractCandidate(**item))
                except TypeError as exc:
                    errors.append(f"browser_candidate: invalid schema: {exc}")
        elif browser_result.get("error"):
            errors.append(f"browser_fetch: {browser_result.get('error')}")

    candidates = _dedupe_candidates(candidates)
    best, preview = choose_best_candidate(candidates)
    profile = source_profile(best.source if best else "none")
    conflicts = detect_source_conflicts(best, candidates)

    for candidate in candidates:
        if candidate.error:
            errors.append(f"{candidate.source}: {candidate.error}")

    # Propagate related DOI info from the selected candidate
    from .abstract_candidates import extract_related_doi_from_errors as _extract_related

    related_doi_value = ""
    related_url_value = ""
    related_reason_value = ""
    if best and best.source.startswith("related_doi:"):
        # The related DOI is embedded in the error strings
        all_errors_for_related = [c.error for c in candidates if c.error]
        related_doi_value = _extract_related(all_errors_for_related)
        related_url_value = f"https://doi.org/{related_doi_value}" if related_doi_value else ""
        related_reason_value = (
            f"Wiley TOC/cover wrapper DOI; 摘要来自关联研究论文 {related_doi_value}"
            if related_doi_value else ""
        )

    result = {
        "abstract": best.text_clean if best else "",
        "abstract_raw": best.text_raw if best else "",
        "abstract_source": best.source if best else "none",
        "abstract_source_label": profile["label"],
        "abstract_reliability": profile["reliability"],
        "abstract_source_warning": profile["warning"],
        "abstract_source_conflicts": conflicts,
        "abstract_error": "; ".join(dict.fromkeys(errors))[:4000],
        "rss_summary": preview.text_clean if preview else "",
        "status_code": status_code,
        "final_url": final_url,
        "doi_found": doi_found,
        "related_article_doi": related_doi_value,
        "related_article_url": related_url_value,
        "related_match_reason": related_reason_value,
        "browser_toc_candidates": browser_result.get("toc_candidates", []) if browser_result else [],
        "decision_reason": (
            f"selected {best.source} rank={best.source_rank} "
            f"confidence={best.confidence:.2f} boundary={best.boundary}"
            if best else "no candidate passed complete-abstract checks"
        ),
        "candidates": [candidate.to_dict() for candidate in candidates],
    }
    return result

def _extract_from_rss_data(rss_data: dict) -> dict:
    """Use the canonical parser path so ingestion and enrichment agree."""
    from .parser import _extract_summary

    return _extract_summary(rss_data)
