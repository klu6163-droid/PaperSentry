"""PaperSentry RSS 源管理"""

import yaml
from collections import defaultdict

from .config import settings
from .db import get_session
from .models import Feed
from .time_utils import now_local_naive


def load_feeds_yaml() -> list[dict]:
    """从 feeds.yml 加载 RSS 源配置"""
    if not settings.FEEDS_YAML.exists():
        print(f"[WARN] feeds.yml 不存在: {settings.FEEDS_YAML}")
        return []

    with open(settings.FEEDS_YAML, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)

    return data.get("feeds", [])


def get_feed_config(url: str) -> dict:
    """Return the feeds.yml entry for a database feed URL."""
    for feed_info in load_feeds_yaml():
        if feed_info.get("url", "").strip() == url.strip():
            return feed_info
    return {}


def get_feed_fallback(url: str) -> dict:
    """Return optional fallback metadata for a configured feed."""
    fallback = get_feed_config(url).get("fallback", {})
    return fallback if isinstance(fallback, dict) else {}


def find_duplicate_feeds(feeds_data: list[dict]) -> dict[str, list[tuple[str, list[int]]]]:
    """Find duplicate URLs and titles in feeds.yml data."""
    by_url = defaultdict(list)
    by_title = defaultdict(list)

    for idx, feed_info in enumerate(feeds_data, 1):
        url = feed_info.get("url", "").strip()
        title = feed_info.get("title", "").strip()
        if url:
            by_url[url].append(idx)
        if title:
            by_title[title.casefold()].append((idx, title))

    duplicate_urls = [
        (url, indexes) for url, indexes in by_url.items() if len(indexes) > 1
    ]
    duplicate_titles = [
        (items[0][1], [idx for idx, _title in items])
        for items in by_title.values()
        if len(items) > 1
    ]

    return {"urls": duplicate_urls, "titles": duplicate_titles}


def report_duplicate_feeds(feeds_data: list[dict]) -> dict[str, list[tuple[str, list[int]]]]:
    """Print duplicate feed warnings and return duplicate data."""
    duplicates = find_duplicate_feeds(feeds_data)

    for url, indexes in duplicates["urls"]:
        print(f"[WARN] feeds.yml 重复 URL: 第 {indexes} 项 -> {url}")
    for title, indexes in duplicates["titles"]:
        print(f"[WARN] feeds.yml 重复标题: 第 {indexes} 项 -> {title}")

    if not duplicates["urls"] and not duplicates["titles"]:
        print("[OK] feeds.yml 未发现重复 URL 或标题")

    return duplicates


def import_feeds():
    """从 feeds.yml 导入 RSS 源到数据库"""
    feeds_data = load_feeds_yaml()
    if not feeds_data:
        print("[WARN] 没有找到 RSS 源配置")
        return

    report_duplicate_feeds(feeds_data)

    imported = 0
    skipped = 0

    with get_session() as session:
        for feed_info in feeds_data:
            url = feed_info.get("url", "").strip()
            if not url:
                continue

            # 检查是否已存在
            existing = session.query(Feed).filter_by(url=url).first()
            if existing:
                skipped += 1
                continue

            feed = Feed(
                title=feed_info.get("title", ""),
                category=feed_info.get("category", ""),
                url=url,
                html_url=feed_info.get("html_url", ""),
                active=True,
                created_at=now_local_naive(),
                updated_at=now_local_naive(),
            )
            session.add(feed)
            imported += 1

    print(f"[OK] 导入完成: 新增 {imported}, 跳过 {skipped}")


def get_all_feeds(active_only: bool = True) -> list[Feed]:
    """获取所有 RSS 源"""
    with get_session() as session:
        query = session.query(Feed)
        if active_only:
            query = query.filter_by(active=True)
        return query.order_by(Feed.category, Feed.title).all()


def get_feed_by_id(feed_id: int) -> Feed | None:
    """根据 ID 获取 RSS 源"""
    with get_session() as session:
        return session.query(Feed).filter_by(id=feed_id).first()
