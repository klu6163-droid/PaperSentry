"""Cached English-to-Chinese translation helpers (titles + abstracts).

翻译后端可配置：
- 配置了 TRANSLATE_API_KEY 时走大模型（OpenAI 兼容或 Anthropic 格式），标题与摘要都支持。
- 未配置时，标题翻译回退无密钥谷歌公开端点（不稳定），摘要不翻译。
翻译失败一律返回空串，不影响抓取入库与原文展示。
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
import re
from typing import Iterable

import requests
from sqlalchemy import or_

from .config import settings
from .db import SessionLocal
from .models import Article


_CJK_RE = re.compile(r"[㐀-鿿]")

_TITLE_SYSTEM_PROMPT = "将英文学术论文标题翻译为简体中文，只输出译文，不要解释、不要引号。"
_SUMMARY_SYSTEM_PROMPT = (
    "将英文学术论文摘要翻译为简体中文，保留专业术语，只输出译文，"
    "不要解释、不要原文、不要前后缀。"
)


# ======== 大模型翻译后端 ========


class LLMTranslator:
    """支持 OpenAI 兼容与 Anthropic 两种格式的轻量翻译客户端。"""

    def __init__(self):
        self.base_url = settings.TRANSLATE_BASE_URL.rstrip("/")
        self.api_key = settings.TRANSLATE_API_KEY
        self.model = settings.TRANSLATE_MODEL
        self.format = settings.TRANSLATE_FORMAT
        self.timeout = settings.TRANSLATION_TIMEOUT
        self.user_agent = settings.USER_AGENT

    @property
    def available(self) -> bool:
        return bool(self.base_url and self.api_key)

    def translate_text(self, text: str, system_prompt: str) -> str:
        """单条文本翻译。失败返回空串。"""
        if not text or not self.available:
            return ""
        try:
            if self.format == "anthropic":
                return self._translate_anthropic(text, system_prompt)
            return self._translate_openai(text, system_prompt)
        except (requests.RequestException, ValueError, KeyError, IndexError, TypeError):
            return ""

    def _translate_openai(self, text: str, system_prompt: str) -> str:
        url = f"{self.base_url}/chat/completions"
        response = requests.post(
            url,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "User-Agent": self.user_agent,
            },
            json={
                "model": self.model,
                "temperature": 0,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": text},
                ],
            },
            timeout=self.timeout,
        )
        response.raise_for_status()
        return response.json()["choices"][0]["message"]["content"].strip()

    def _translate_anthropic(self, text: str, system_prompt: str) -> str:
        url = f"{self.base_url}/messages"
        response = requests.post(
            url,
            headers={
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
                "User-Agent": self.user_agent,
            },
            json={
                "model": self.model,
                "max_tokens": 4096,
                "temperature": 0,
                "system": system_prompt,
                "messages": [{"role": "user", "content": text}],
            },
            timeout=self.timeout,
        )
        response.raise_for_status()
        data = response.json()
        # content 是 list[{type:text, text:...}]
        parts = [block.get("text", "") for block in data.get("content", []) if isinstance(block, dict)]
        return "".join(parts).strip()


# ======== 通用工具 ========


def _needs_translation(title: str) -> bool:
    if not title:
        return False
    return len(_CJK_RE.findall(title)) < max(2, len(title) // 8)


def _llm() -> LLMTranslator:
    return LLMTranslator()


def translate_text(text: str, system_prompt: str) -> str:
    """大模型翻译单条文本（无 key 时返回空串）。"""
    return _llm().translate_text(text or "", system_prompt)


# ======== 标题翻译（保留谷歌兜底） ========


def _iter_batches(
    items: list[tuple[int, str]],
    max_items: int = 24,
    max_chars: int = 4200,
) -> Iterable[list[tuple[int, str]]]:
    batch: list[tuple[int, str]] = []
    chars = 0
    for item in items:
        item_chars = len(item[1]) + 1
        if batch and (len(batch) >= max_items or chars + item_chars > max_chars):
            yield batch
            batch = []
            chars = 0
        batch.append(item)
        chars += item_chars
    if batch:
        yield batch


def _translate_titles_google(titles: list[str]) -> list[str]:
    """无密钥谷歌公开端点批量翻译（兜底，仅标题用）。"""
    if not titles or not settings.TRANSLATE_TITLES:
        return ["" for _ in titles]

    result = [""] * len(titles)
    indexes = [idx for idx, title in enumerate(titles) if _needs_translation(title)]
    if not indexes:
        return list(titles)

    source_titles = [titles[idx].replace("\r", " ").replace("\n", " ") for idx in indexes]
    try:
        response = requests.get(
            settings.TRANSLATION_URL,
            params={
                "client": "gtx",
                "sl": "en",
                "tl": "zh-CN",
                "dt": "t",
                "q": "\n".join(source_titles),
            },
            headers={"User-Agent": settings.USER_AGENT},
            timeout=settings.TRANSLATION_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
        translated_text = "".join(
            segment[0] for segment in payload[0] if segment and segment[0]
        )
        translated_titles = [line.strip() for line in translated_text.splitlines()]

        if len(translated_titles) != len(source_titles):
            if len(source_titles) == 1:
                return result
            translated_titles = [
                _translate_titles_google([title])[0] for title in source_titles
            ]

        for idx, translated in zip(indexes, translated_titles):
            result[idx] = translated
    except (requests.RequestException, ValueError, TypeError, KeyError, IndexError):
        return result

    return result


def _translate_titles_llm(titles: list[str], workers: int) -> list[str]:
    """大模型批量翻译标题（并发单条）。"""
    if not titles:
        return []
    translator = _llm()
    result = [""] * len(titles)
    indexes = [i for i, t in enumerate(titles) if _needs_translation(t)]
    if not indexes:
        return list(titles)

    workers = max(1, workers)
    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_to_idx = {
            executor.submit(translator.translate_text, titles[i], _TITLE_SYSTEM_PROMPT): i
            for i in indexes
        }
        for future in as_completed(future_to_idx):
            i = future_to_idx[future]
            try:
                result[i] = future.result() or ""
            except Exception:
                result[i] = ""
    return result


def translate_titles(titles: list[str]) -> list[str]:
    """Translate titles in one request while preserving title order.

    有大模型 key 优先用之；否则回退谷歌公开端点。
    """
    if not titles:
        return []
    if _llm().available:
        return _translate_titles_llm(
            titles, settings.TRANSLATE_TITLE_WORKERS
        )
    return _translate_titles_google(titles)


def backfill_title_translations(
    limit: int | None = None,
    feed_id: int | None = None,
    workers: int = 4,
) -> dict:
    """Translate and cache existing article titles in bounded parallel batches."""
    session = SessionLocal()
    try:
        query = session.query(Article).filter(
            or_(Article.title_zh.is_(None), Article.title_zh == "")
        ).order_by(Article.final_score.desc(), Article.id.desc())
        if feed_id is not None:
            query = query.filter(Article.feed_id == feed_id)
        if limit is not None:
            query = query.limit(limit)
        articles = query.all()
        pending = [(article.id, article.title) for article in articles]
    finally:
        session.close()

    translator = _llm()
    translated_by_id: dict[int, str] = {}

    if translator.available:
        workers = max(1, workers or settings.TRANSLATE_TITLE_WORKERS)
        with ThreadPoolExecutor(max_workers=workers) as executor:
            future_to_id = {
                executor.submit(translator.translate_text, title, _TITLE_SYSTEM_PROMPT): aid
                for aid, title in pending
                if title and _needs_translation(title)
            }
            for future in as_completed(future_to_id):
                aid = future_to_id[future]
                try:
                    out = future.result()
                except Exception:
                    out = ""
                if out:
                    translated_by_id[aid] = out
    else:
        # 谷歌批量兜底
        batches = list(_iter_batches(pending))
        with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
            future_batches = {
                executor.submit(_translate_titles_google, [title for _id, title in batch]): batch
                for batch in batches
            }
            for future in as_completed(future_batches):
                batch = future_batches[future]
                try:
                    translations = future.result()
                except Exception:
                    continue
                for (article_id, _title), translated in zip(batch, translations):
                    if translated:
                        translated_by_id[article_id] = translated

    session = SessionLocal()
    try:
        if translated_by_id:
            rows = session.query(Article).filter(
                Article.id.in_(translated_by_id.keys())
            ).all()
            for article in rows:
                article.title_zh = translated_by_id.get(article.id, "")
            session.commit()
    finally:
        session.close()

    result = {
        "selected": len(pending),
        "translated": len(translated_by_id),
        "failed": len(pending) - len(translated_by_id),
    }
    print(
        "[OK] 标题翻译: "
        f"选中 {result['selected']}, 成功 {result['translated']}, 失败 {result['failed']}"
    )
    return result


# ======== 摘要翻译 ========


def translate_summary(text: str) -> str:
    """大模型翻译单条摘要。无 key / 失败返回空串。超长截断。"""
    if not text:
        return ""
    translator = _llm()
    if not translator.available:
        return ""
    truncated = text[: settings.TRANSLATE_MAX_CHARS]
    return translator.translate_text(truncated, _SUMMARY_SYSTEM_PROMPT)


def backfill_summary_translations(
    limit: int | None = None,
    feed_id: int | None = None,
    workers: int | None = None,
) -> dict:
    """翻译并缓存已有文章摘要（优先高相关）。无 key 时为空操作并提示。"""
    translator = _llm()
    if not translator.available:
        print("[WARN] 未配置翻译大模型 (PAPERSENTRY_TRANSLATE_API_KEY)，跳过摘要翻译")
        return {"selected": 0, "translated": 0, "failed": 0}

    session = SessionLocal()
    try:
        query = session.query(Article).filter(
            or_(Article.summary_zh.is_(None), Article.summary_zh == ""),
            Article.summary != "",
            Article.summary.isnot(None),
        ).order_by(Article.final_score.desc(), Article.id.desc())
        if feed_id is not None:
            query = query.filter(Article.feed_id == feed_id)
        if limit is not None:
            query = query.limit(limit)
        articles = query.all()
        pending = [(article.id, article.summary) for article in articles]
    finally:
        session.close()

    workers = max(1, workers or settings.TRANSLATE_SUMMARY_WORKERS)

    # 每线程独立 session 写库，避免并发写冲突（SQLite WAL）
    def _translate_one(item: tuple[int, str]) -> tuple[int, str]:
        aid, summary = item
        return aid, translator.translate_text(
            summary[: settings.TRANSLATE_MAX_CHARS], _SUMMARY_SYSTEM_PROMPT
        )

    results: list[tuple[int, str]] = []
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(_translate_one, item) for item in pending]
        for future in as_completed(futures):
            try:
                results.append(future.result())
            except Exception:
                continue

    translated = 0
    session = SessionLocal()
    try:
        for aid, zh in results:
            if not zh:
                continue
            article = session.query(Article).filter_by(id=aid).first()
            if article:
                article.summary_zh = zh
                translated += 1
        session.commit()
    finally:
        session.close()

    result = {
        "selected": len(pending),
        "translated": translated,
        "failed": len(pending) - translated,
    }
    print(
        "[OK] 摘要翻译: "
        f"选中 {result['selected']}, 成功 {result['translated']}, 失败 {result['failed']}"
    )
    return result
