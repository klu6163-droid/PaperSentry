"""PaperSentry 每日报告生成"""

from pathlib import Path

from .config import settings
from .db import get_session
from .feed_errors import classify_feed_error
from .models import Article, Feed, PreferenceProfile, UserAction
from .time_utils import day_bounds_local_naive, now_local_naive, parse_report_date


def _sort_by_score(articles: list[Article]) -> list[Article]:
    """Sort articles by final score from high to low."""
    return sorted(articles, key=lambda a: a.final_score or 0.0, reverse=True)


def _feed_name(feed_by_id: dict[int, Feed], article: Article) -> str:
    feed = feed_by_id.get(article.feed_id)
    return feed.title if feed else "Unknown"


def _display_title(article: Article) -> str:
    return article.title_zh or article.title


def _author_line(article: Article) -> str:
    """作者行：一作 · 二作 · 末作(疑通讯)。无作者返回空串。"""
    if not article.first_author:
        return ""
    parts = [article.first_author]
    if article.second_author:
        parts.append(article.second_author)
    if article.last_author:
        last = article.last_author
        if article.last_author_is_corresponding:
            last += "(疑通讯)"
        parts.append(last)
    return " · ".join(parts)


def _summary_block(article: Article) -> list[str]:
    """摘要块：中文翻译主显，英文原文附后。两者皆无则空。"""
    lines: list[str] = []
    if article.summary_zh:
        lines.append(f"- 摘要：{article.summary_zh}")
    if article.summary:
        lines.append(f"- 原文摘要：{article.summary}")
    return lines


def generate_daily_report(date_str: str = None) -> Path:
    """
    生成每日 Markdown 报告。

    Args:
        date_str: 日期字符串 YYYY-MM-DD，默认今天

    Returns:
        报告文件路径
    """
    target_date = parse_report_date(date_str)
    date_str = target_date.isoformat()
    target_start, target_end = day_bounds_local_naive(date_str)

    report_path = settings.DAILY_REPORTS_DIR / f"{date_str}.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)

    with get_session() as session:
        fetched_articles = session.query(Article).filter(
            Article.created_at >= target_start,
            Article.created_at < target_end,
        ).all()

        published_articles = session.query(Article).filter(
            Article.published_at >= target_start,
            Article.published_at < target_end,
        ).all()

        feeds = session.query(Feed).all()
        feed_by_id = {feed.id: feed for feed in feeds}

        feeds_with_errors = [
            feed for feed in feeds
            if feed.last_error not in ("", None)
        ]
        limited_feeds = [
            feed for feed in feeds_with_errors
            if (info := classify_feed_error(feed)) and info.is_limited
        ]
        error_feeds = [
            feed for feed in feeds_with_errors
            if (info := classify_feed_error(feed)) and info.is_error
        ]

        today_actions = session.query(UserAction).filter(
            UserAction.created_at >= target_start,
            UserAction.created_at < target_end,
        ).all()

        active_prefs = session.query(PreferenceProfile).filter(
            PreferenceProfile.updated_at >= target_start,
            PreferenceProfile.updated_at < target_end,
        ).order_by(PreferenceProfile.weight.desc()).all()

    report_articles = fetched_articles if fetched_articles else published_articles
    report_basis = "今日抓取新增" if fetched_articles else "今日发表/上线"

    high_related = [a for a in report_articles if (a.relevance_score or 0.0) >= 10]
    medium_related = [
        a for a in report_articles
        if 3 <= (a.relevance_score or 0.0) < 10
    ]
    low_related = [a for a in report_articles if (a.relevance_score or 0.0) < 3]

    unread_count = sum(1 for a in report_articles if a.status == "unread")
    read_count = sum(1 for a in report_articles if a.status == "read")
    ignored_count = sum(1 for a in report_articles if a.status == "ignored")
    starred_count = sum(1 for a in report_articles if a.starred)
    top5 = _sort_by_score(report_articles)[:5]

    lines = []
    lines.append(f"# PaperSentry 每日文献简报 - {date_str}\n")

    lines.append("## 1. 今日总览\n")
    lines.append(f"- 今日抓取新增：{len(fetched_articles)}")
    lines.append(f"- 今日发表/上线：{len(published_articles)}")
    lines.append(f"- 当前推荐基准：{report_basis}")
    lines.append(f"- 高相关：{len(high_related)}")
    lines.append(f"- 中相关：{len(medium_related)}")
    lines.append(f"- 低相关：{len(low_related)}")
    lines.append(f"- 未读：{unread_count}")
    lines.append(f"- 已读：{read_count}")
    lines.append(f"- 已忽略：{ignored_count}")
    lines.append(f"- 已星标：{starred_count}")
    lines.append(f"- 抓取失败源：{len(error_feeds)}")
    lines.append(f"- 访问受限源：{len(limited_feeds)}")
    lines.append("")

    if top5:
        lines.append(f"### 今日最值得读的 5 篇（{report_basis}）\n")
        for i, article in enumerate(top5, 1):
            feed_name = _feed_name(feed_by_id, article)
            lines.append(
                f"{i}. **{_display_title(article)}** ({feed_name}) - "
                f"Score: {(article.final_score or 0.0):.1f}"
            )
        lines.append("")

    lines.append("## 2. 高相关文献\n")
    if high_related:
        for i, article in enumerate(_sort_by_score(high_related), 1):
            feed_name = _feed_name(feed_by_id, article)
            lines.append(f"### H{i}. {_display_title(article)}\n")
            if article.title_zh:
                lines.append(f"- 原题：{article.title}")
            lines.append(f"- 来源：{feed_name}")
            author_line = _author_line(article)
            if author_line:
                lines.append(f"- 作者：{author_line}")
            lines.append(
                "- 日期："
                f"{article.published_at.strftime('%Y-%m-%d') if article.published_at else 'N/A'}"
            )
            lines.append(f"- DOI：{article.doi or 'N/A'}")
            lines.append(f"- 链接：{article.link}")
            lines.extend(_summary_block(article))
            lines.append(f"- 相关性评分：{(article.relevance_score or 0.0):.1f}")
            lines.append(f"- 最终评分：{(article.final_score or 0.0):.1f}")
            lines.append(f"- 匹配关键词：{article.matched_keywords or 'N/A'}")
            lines.append(f"- 推荐理由：{article.reason or 'N/A'}")

            if (article.relevance_score or 0.0) >= 20:
                usage = "论文背景 / 基金立项 / 实验设计"
                action = "精读"
            elif (article.relevance_score or 0.0) >= 10:
                usage = "机制解释 / 图示灵感"
                action = "扫读"
            else:
                usage = "暂不建议深入"
                action = "暂存"

            lines.append(f"- 可能用途：{usage}")
            lines.append(f"- 建议动作：{action}")
            lines.append("")
    else:
        lines.append("今日无高相关文献。\n")

    lines.append("## 3. 中相关文献\n")
    if medium_related:
        for i, article in enumerate(_sort_by_score(medium_related)[:20], 1):
            feed_name = _feed_name(feed_by_id, article)
            lines.append(f"### M{i}. {_display_title(article)}\n")
            if article.title_zh:
                lines.append(f"- 原题：{article.title}")
            lines.append(f"- 来源：{feed_name}")
            lines.append(f"- 评分：{(article.final_score or 0.0):.1f}")
            lines.append(f"- 关键词：{article.matched_keywords or 'N/A'}")
            lines.append(f"- 链接：{article.link}")
            lines.append("")
    else:
        lines.append("今日无中相关文献。\n")

    lines.append("## 4. 低相关但可扫一眼\n")
    if low_related:
        for article in low_related[:10]:
            feed_name = _feed_name(feed_by_id, article)
            lines.append(f"- **{_display_title(article)}** ({feed_name}) - {article.link}")
        lines.append("")
    else:
        lines.append("无。\n")

    lines.append("## 5. 建议忽略\n")
    ignore_candidates = [
        article for article in low_related
        if (article.relevance_score or 0.0) < -2
    ]
    if ignore_candidates:
        for article in ignore_candidates[:10]:
            lines.append(f"- **{_display_title(article)}** - 原因: {article.reason}")
        lines.append("")
    else:
        lines.append("无明显不相关文章。\n")

    lines.append("## 6. 今日偏好学习\n")
    if today_actions:
        lines.append(f"- 今日用户行为：{len(today_actions)} 条")
    else:
        lines.append("- 今日用户行为：0 条")

    if active_prefs:
        pos_prefs = [p for p in active_prefs if p.weight > 0][:10]
        neg_prefs = [p for p in active_prefs if p.weight < 0][:10]

        if pos_prefs:
            lines.append("\n### 提高权重的特征\n")
            for pref in pos_prefs:
                lines.append(
                    f"- {pref.feature}: {pref.weight:+.1f} "
                    f"(正:{pref.positive_count} 负:{pref.negative_count})"
                )

        if neg_prefs:
            lines.append("\n### 降低权重的特征\n")
            for pref in neg_prefs:
                lines.append(
                    f"- {pref.feature}: {pref.weight:+.1f} "
                    f"(正:{pref.positive_count} 负:{pref.negative_count})"
                )
        lines.append("")
    else:
        lines.append("今日无偏好变化。\n")

    lines.append("## 7. RSS 源状态\n")
    if error_feeds:
        lines.append("### 需要处理的抓取失败\n")
        for feed in error_feeds:
            info = classify_feed_error(feed)
            lines.append(f"- **{feed.title}**：{info.message if info else feed.last_error}")
        lines.append("")
    else:
        lines.append("无需要处理的抓取失败。\n")

    if limited_feeds:
        lines.append("### 已知访问受限\n")
        for feed in limited_feeds:
            info = classify_feed_error(feed)
            lines.append(f"- **{feed.title}**：{info.message if info else feed.last_error}")
        lines.append("")

    lines.append("---\n")
    lines.append(f"*报告生成时间: {now_local_naive().strftime('%Y-%m-%d %H:%M:%S')}*\n")

    report_content = "\n".join(lines)
    report_path.write_text(report_content, encoding="utf-8")

    print(f"[OK] 每日报告已生成: {report_path}")
    return report_path
