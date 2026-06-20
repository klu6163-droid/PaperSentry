"""Cached English-to-Chinese translation helpers (titles + abstracts).

Translation backends:
- With PAPERSENTRY_TRANSLATE_API_KEY, titles and abstracts use an LLM endpoint
  in OpenAI-compatible or Anthropic message format.
- Without a key, title translation can fall back to the no-key Google endpoint;
  abstracts are not translated.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import re
from typing import Iterable

import requests
from sqlalchemy import or_

from .config import settings
from .db import SessionLocal
from .models import Article
from .time_utils import now_local_naive


_CJK_RE = re.compile(r"[㐀-鿿]")

_TITLE_SYSTEM_PROMPT = "将英文学术论文标题翻译为简体中文，只输出译文，不要解释、不要引号。"
_SUMMARY_SYSTEM_PROMPT = (
    "将英文学术论文摘要翻译为简体中文，保留专业术语、化学式、单位、希腊字母和科学符号，"
    "只输出译文，不要解释、不要原文、不要前后缀。"
)


@dataclass(slots=True)
class TranslationResult:
    ok: bool
    text: str = ""
    error_type: str = ""
    message: str = ""

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "text": self.text,
            "error_type": self.error_type,
            "message": self.message,
        }


# ======== 大模型翻译后端 ========


class LLMTranslator:
    """Lightweight OpenAI-compatible / Anthropic translation client."""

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
        result = self.translate_text_result(text, system_prompt)
        return result.text if result.ok else ""

    def translate_text_result(self, text: str, system_prompt: str) -> TranslationResult:
        if not text:
            return TranslationResult(False, error_type="empty_input", message="empty text")
        if not self.available:
            return TranslationResult(False, error_type="not_configured", message="translation backend is not configured")
        try:
            if self.format == "anthropic":
                output = self._translate_anthropic(text, system_prompt)
            else:
                output = self._translate_openai(text, system_prompt)
        except requests.exceptions.Timeout:
            return TranslationResult(False, error_type="timeout", message="translation request timed out")
        except requests.exceptions.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else "unknown"
            return TranslationResult(False, error_type="http_status", message=f"translation HTTP {status}")
        except requests.RequestException as exc:
            return TranslationResult(False, error_type="request_error", message=f"translation request failed: {type(exc).__name__}")
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            return TranslationResult(False, error_type="parse_error", message=f"translation response parse failed: {type(exc).__name__}")
        output = (output or "").strip()
        if not output:
            return TranslationResult(False, error_type="empty_translation", message="translation backend returned empty text")
        return TranslationResult(True, text=output)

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
        parts = [block.get("text", "") for block in data.get("content", []) if isinstance(block, dict)]
        return "".join(parts).strip()


# ======== 通用工具 ========


def _needs_translation(title: str) -> bool:
    if not title:
        return False
    return len(_CJK_RE.findall(title)) < max(2, len(title) // 8)


def _llm() -> LLMTranslator:
    return LLMTranslator()


def summary_translation_available() -> bool:
    return _llm().available


def translate_text(text: str, system_prompt: str) -> str:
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
    """No-key Google public endpoint fallback, used only for titles."""
    if not titles or not settings.TRANSLATE_TITLES:
        return ["" for _ in titles]

    result = [""] * len(titles)
    indexes = [idx for idx, title in enumerate(titles) if _needs_translation(title)]
    if not indexes:
        return list(titles)

    source_titles = [titles[idx].replace("\r", " ").replace("\n", " ") for idx in indexes]
    try:
        with requests.Session() as session:
            session.trust_env = not settings.IGNORE_SYSTEM_PROXY
            session.headers.update({"User-Agent": settings.USER_AGENT})
            response = session.get(
                settings.TRANSLATION_URL,
                params={
                    "client": "gtx",
                    "sl": "en",
                    "tl": "zh-CN",
                    "dt": "t",
                    "q": "\n".join(source_titles),
                },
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
    if not titles:
        return []
    if _llm().available:
        return _translate_titles_llm(titles, settings.TRANSLATE_TITLE_WORKERS)
    return _translate_titles_google(titles)


def backfill_title_translations(
    limit: int | None = None,
    feed_id: int | None = None,
    workers: int = 4,
    dry_run: bool = True,
    article_ids: list[int] | None = None,
    create_backup: bool = True,
) -> dict:
    """Translate and cache existing article titles in bounded parallel batches."""
    session = SessionLocal()
    try:
        query = session.query(Article).filter(
            or_(Article.title_zh.is_(None), Article.title_zh == "")
        ).order_by(Article.final_score.desc(), Article.id.desc())
        if article_ids is not None:
            query = query.filter(Article.id.in_([int(article_id) for article_id in article_ids]))
        if feed_id is not None:
            query = query.filter(Article.feed_id == feed_id)
        if limit is not None:
            query = query.limit(limit)
        articles = query.all()
        pending = [(article.id, article.title) for article in articles]
    finally:
        session.close()

    records = [
        {
            "article_id": aid,
            "title": title or "",
            "action": (
                "would_translate"
                if title and _needs_translation(title)
                else "would_copy"
                if title
                else "skip"
            )
            if dry_run
            else "pending",
            "status": "dry_run" if dry_run else "pending",
            "message": "",
        }
        for aid, title in pending
    ]
    if dry_run:
        return {
            "mode": "dry-run-translate-titles",
            "selected": len(pending),
            "translated": 0,
            "failed": 0,
            "backup": None,
            "records": records,
        }

    backup = None
    if pending and create_backup:
        from .db_backup import create_consistent_backup

        backup = create_consistent_backup("before-title-translation")

    translator = _llm()
    translated_by_id: dict[int, str] = {
        aid: title
        for aid, title in pending
        if title and not _needs_translation(title)
    }
    to_translate = [
        (aid, title)
        for aid, title in pending
        if title and _needs_translation(title)
    ]

    if translator.available:
        workers = max(1, workers or settings.TRANSLATE_TITLE_WORKERS)
        with ThreadPoolExecutor(max_workers=workers) as executor:
            future_to_id = {
                executor.submit(translator.translate_text, title, _TITLE_SYSTEM_PROMPT): aid
                for aid, title in to_translate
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
        batches = list(_iter_batches(to_translate))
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

    record_by_id = {record["article_id"]: record for record in records}
    session = SessionLocal()
    try:
        if translated_by_id:
            rows = session.query(Article).filter(Article.id.in_(translated_by_id.keys())).all()
            for article in rows:
                article.title_zh = translated_by_id.get(article.id, "")
                article.updated_at = now_local_naive()
                record = record_by_id.get(article.id)
                if record is not None:
                    record.update({
                        "action": "translated",
                        "status": "ok",
                    })
        for aid, title in pending:
            record = record_by_id.get(aid)
            if record and record["status"] == "pending":
                record.update({
                    "action": "error" if title else "skip",
                    "status": "error" if title else "skipped",
                    "message": "translation failed" if title else "empty title",
                })
        session.commit()
    finally:
        session.close()

    result = {
        "mode": "apply-translate-titles",
        "selected": len(pending),
        "translated": len(translated_by_id),
        "failed": len(pending) - len(translated_by_id),
        "backup": backup,
        "records": records,
    }
    print(
        "[OK] title translations: "
        f"selected {result['selected']}, translated {result['translated']}, failed {result['failed']}"
    )
    return result


# ======== 摘要翻译 ========


def translate_summary_with_audit(text: str) -> TranslationResult:
    """Translate one existing English summary with structured failure details."""
    if not text:
        return TranslationResult(False, error_type="empty_input", message="empty summary")
    translator = _llm()
    if not translator.available:
        return TranslationResult(False, error_type="not_configured", message="translation backend is not configured")
    truncated = text[: settings.TRANSLATE_MAX_CHARS]
    return translator.translate_text_result(truncated, _SUMMARY_SYSTEM_PROMPT)


def translate_summary(text: str) -> str:
    result = translate_summary_with_audit(text)
    return result.text if result.ok else ""


def _summary_translation_query(
    session,
    *,
    article_id: int | None,
    feed_id: int | None,
    force: bool,
    article_ids: list[int] | None = None,
):
    query = session.query(Article).filter(
        Article.summary != "",
        Article.summary.isnot(None),
        Article.abstract_quality == "complete",
        Article.content_kind == "article",
    )
    if article_ids is not None:
        query = query.filter(Article.id.in_([int(article_id) for article_id in article_ids]))
    if not force:
        query = query.filter(or_(Article.summary_zh.is_(None), Article.summary_zh == ""))
    if article_id is not None:
        query = query.filter(Article.id == article_id)
    if feed_id is not None:
        query = query.filter(Article.feed_id == feed_id)
    return query.order_by(Article.starred.desc(), Article.final_score.desc(), Article.id.desc())


def backfill_summary_translations(
    limit: int | None = None,
    feed_id: int | None = None,
    article_id: int | None = None,
    article_ids: list[int] | None = None,
    workers: int | None = None,
    dry_run: bool = True,
    force: bool = False,
    create_backup: bool = True,
) -> dict:
    """Safely translate complete abstracts. Dry-run only previews selection."""
    session = SessionLocal()
    try:
        query = _summary_translation_query(
            session,
            article_id=article_id,
            feed_id=feed_id,
            force=force,
            article_ids=article_ids,
        )
        if limit is not None:
            query = query.limit(max(0, limit))
        articles = query.all()
        pending = [(article.id, article.title or "", article.summary or "") for article in articles]
    finally:
        session.close()

    records = [
        {
            "article_id": aid,
            "title": title,
            "summary_chars": len(summary),
            "action": "would_translate" if dry_run else "pending",
            "status": "dry_run" if dry_run else "pending",
            "error_type": "",
            "message": "",
        }
        for aid, title, summary in pending
    ]
    if dry_run:
        return {
            "mode": "dry-run-translate-summaries",
            "selected": len(pending),
            "translated": 0,
            "failed": 0,
            "skipped": 0,
            "backup": None,
            "records": records,
        }

    translator = _llm()
    if not translator.available:
        for record in records:
            record.update({
                "action": "error",
                "status": "error",
                "error_type": "not_configured",
                "message": "translation backend is not configured",
            })
        return {
            "mode": "apply-translate-summaries",
            "selected": len(pending),
            "translated": 0,
            "failed": len(pending),
            "skipped": 0,
            "backup": None,
            "records": records,
        }

    backup = None
    if pending and create_backup:
        from .db_backup import create_consistent_backup

        backup = create_consistent_backup("before-summary-translation")

    worker_count = max(1, min(workers or settings.TRANSLATE_SUMMARY_WORKERS, 2))
    results: dict[int, TranslationResult] = {}
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        future_to_id = {
            executor.submit(translator.translate_text_result, summary[: settings.TRANSLATE_MAX_CHARS], _SUMMARY_SYSTEM_PROMPT): aid
            for aid, _title, summary in pending
        }
        for future in as_completed(future_to_id):
            aid = future_to_id[future]
            try:
                results[aid] = future.result()
            except Exception as exc:
                results[aid] = TranslationResult(False, error_type="worker_error", message=f"translation worker failed: {type(exc).__name__}")

    translated = 0
    failed = 0
    session = SessionLocal()
    try:
        rows = {article.id: article for article in session.query(Article).filter(Article.id.in_(results.keys())).all()}
        for record in records:
            aid = record["article_id"]
            result = results.get(aid) or TranslationResult(False, error_type="missing_result", message="translation result missing")
            if result.ok:
                article = rows.get(aid)
                if article:
                    article.summary_zh = result.text
                    article.updated_at = now_local_naive()
                    translated += 1
                    record.update({"action": "translated", "status": "ok"})
                else:
                    failed += 1
                    record.update({"action": "error", "status": "error", "error_type": "missing_article", "message": "article disappeared before write"})
            else:
                failed += 1
                record.update({
                    "action": "error",
                    "status": "error",
                    "error_type": result.error_type,
                    "message": result.message,
                })
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

    return {
        "mode": "apply-translate-summaries",
        "selected": len(pending),
        "translated": translated,
        "failed": failed,
        "skipped": 0,
        "backup": backup,
        "records": records,
    }
