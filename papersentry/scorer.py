"""PaperSentry 文章打分系统。

打分规则从 scoring.yml 读取（见项目根目录），换研究方向改配置即可，
无需改动本文件。改完运行 `python -m papersentry score` 重算全部分数。
"""

import re
from functools import lru_cache
from typing import Optional

import yaml

from .config import settings
from .db import get_session
from .models import Article, Feed, PreferenceProfile


# ======== 配置加载 ========


class ScoringConfig:
    """从 scoring.yml 解析出的打分配置，供打分热路径直接使用。"""

    def __init__(self, raw: dict):
        weights = raw.get("weights", {})
        self.relevance_weight = float(weights.get("relevance", 1.0))
        self.preference_weight = float(weights.get("preference", 2.0))
        self.journal_priority_weight = float(weights.get("journal_priority", 4.0))
        self.recommend_threshold = float(raw.get("recommend_threshold", 5.0))

        high = raw.get("high_keywords", {})
        self.high_score = float(high.get("score_each", 5))
        self.high_title_bonus = float(high.get("title_bonus", 2))
        # 预先小写，避免每篇文章重复 lower
        self.high_keywords = [kw.lower() for kw in high.get("items", [])]

        phrases = raw.get("high_phrases", {})
        self.phrase_bonus = float(phrases.get("bonus", 3))
        self.high_phrases = {p.lower() for p in phrases.get("items", [])}

        medium = raw.get("medium_keywords", {})
        self.medium_score = float(medium.get("score_each", 2))
        self.medium_title_bonus = float(medium.get("title_bonus", 1))
        self.medium_keywords = [kw.lower() for kw in medium.get("items", [])]

        self.low_patterns = [
            (re.compile(item["pattern"], re.IGNORECASE), float(item["penalty"]))
            for item in raw.get("low_patterns", [])
        ]

        # 期刊名按长度降序，长名优先匹配，避免 "JACS" 抢先于 "JACS Au" 之类
        journals = raw.get("high_priority_journals", {})
        self.high_priority_journals = sorted(
            journals.items(), key=lambda kv: len(kv[0]), reverse=True
        )

        self.category_scores = {
            k: float(v) for k, v in raw.get("category_scores", {}).items()
            if k != "default_category_score"
        }
        self.default_category_score = float(
            raw.get("category_scores", {}).get("default_category_score", 0.5)
        )


@lru_cache(maxsize=1)
def _load_scoring_config() -> ScoringConfig:
    """加载并缓存打分配置。配置文件变更后调用 clear_scoring_cache() 重载。"""
    path = settings.SCORING_YAML
    if not path.exists():
        raise FileNotFoundError(
            f"打分配置不存在: {path}。请确认 scoring.yml 在项目根目录。"
        )
    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    return ScoringConfig(raw)


def clear_scoring_cache() -> None:
    """配置文件变更后使缓存的打分配置失效。"""
    _load_scoring_config.cache_clear()


def get_scoring_config() -> ScoringConfig:
    return _load_scoring_config()


# ======== 期刊优先级 ========


def _get_journal_priority(feed_title: str, feed_category: str) -> float:
    """获取期刊优先级分数"""
    cfg = get_scoring_config()
    feed_lower = (feed_title or "").lower()
    for journal, score in cfg.high_priority_journals:
        if journal.lower() in feed_lower:
            return score
    return cfg.category_scores.get(feed_category, cfg.default_category_score)


# ======== 相关性打分 ========


def compute_relevance_score(title: str, summary: str) -> tuple[float, str, str]:
    """
    计算相关性分数

    Returns:
        (score, reason, matched_keywords)
    """
    cfg = get_scoring_config()
    text = f"{title} {summary}".lower()
    title_lower = (title or "").lower()
    score = 0.0
    reasons = []
    matched = []

    # 高相关关键词
    for kw in cfg.high_keywords:
        if kw in text:
            bonus = cfg.high_score
            reason_parts = [f"+{cfg.high_score:g} [{kw}]"]

            if kw in cfg.high_phrases:
                bonus += cfg.phrase_bonus
                reason_parts.append(f"phrase+{cfg.phrase_bonus:g}")

            if kw in title_lower:
                bonus += cfg.high_title_bonus
                reason_parts.append(f"title+{cfg.high_title_bonus:g}")

            score += bonus
            # matched 用原始大小写更可读，这里保留配置里的写法
            matched.append(kw)
            reasons.append(" ".join(reason_parts))

    # 中相关关键词
    for kw in cfg.medium_keywords:
        if kw in text:
            bonus = cfg.medium_score
            reason_parts = [f"+{cfg.medium_score:g} [{kw}]"]

            if kw in title_lower:
                bonus += cfg.medium_title_bonus
                reason_parts.append(f"title+{cfg.medium_title_bonus:g}")

            score += bonus
            matched.append(kw)
            reasons.append(" ".join(reason_parts))

    # 低优先级主题惩罚：仅当无任何高相关命中时才生效（提前算一次，避免每个模式重复扫）
    if score <= 0 and not any(kw in text for kw in cfg.high_keywords):
        for pattern, penalty in cfg.low_patterns:
            if pattern.search(text):
                score += penalty
                reasons.append(f"{penalty:g} [low-priority pattern]")

    reason = "; ".join(reasons[:10]) if reasons else "无明显匹配"
    matched_str = ", ".join(matched[:20]) if matched else ""

    return score, reason, matched_str


# ======== 偏好打分 ========


def compute_preference_score(title: str, summary: str, feed_id: int,
                              session) -> float:
    """
    根据用户偏好计算偏好分数

    Args:
        title: 文章标题
        summary: 文章摘要
        feed_id: RSS 源 ID
        session: 数据库会话
    """
    cfg = get_scoring_config()
    text = f"{title} {summary}".lower()
    score = 0.0

    profiles = session.query(PreferenceProfile).all()
    if not profiles:
        return 0.0

    # 一次性查询出当前 feed 的特征权重，避免在循环里逐条字符串匹配 + 重复遍历
    feed = session.query(Feed).filter_by(id=feed_id).first()
    feed_feature = f"feed:{feed.title}" if feed else None
    cat_feature = f"category:{feed.category}" if feed else None

    for profile in profiles:
        feature = profile.feature
        weight = profile.weight

        # keyword: / phrase: 都做子串匹配（phrase: 保留以向前兼容历史数据）
        if feature.startswith("keyword:") or feature.startswith("phrase:"):
            term = feature.split(":", 1)[1].lower()
            if term and term in text:
                score += weight
        elif feature == feed_feature or feature == cat_feature:
            score += weight
        # 其它前缀（如早期未规范化的 feed:/category: 残留）忽略，
        # 真正的 feed/category 命中已由上面的等值匹配覆盖。

    return score


# ======== 综合打分 ========


def score_article(article: Article, session) -> None:
    """计算单篇文章的分数"""
    cfg = get_scoring_config()
    title = article.title or ""
    summary = article.summary or ""

    # 1. 相关性分数
    rel_score, reason, matched = compute_relevance_score(title, summary)
    article.relevance_score = rel_score
    article.reason = reason
    article.matched_keywords = matched

    # 2. 偏好分数
    article.preference_score = compute_preference_score(
        title, summary, article.feed_id, session
    )

    # 3. 期刊优先级分数
    feed = session.query(Feed).filter_by(id=article.feed_id).first()
    if feed:
        article.journal_priority_score = _get_journal_priority(
            feed.title, feed.category
        )
    else:
        article.journal_priority_score = 0.0

    # 4. 最终分数：三维度加权，量纲可比、期刊与偏好不被相关性淹没
    article.final_score = (
        cfg.relevance_weight * article.relevance_score
        + cfg.preference_weight * article.preference_score
        + cfg.journal_priority_weight * article.journal_priority_score
    )


def score_all_articles() -> int:
    """重新计算所有文章分数，返回处理数量"""
    count = 0
    with get_session() as session:
        articles = session.query(Article).all()
        for article in articles:
            score_article(article, session)
            count += 1

        session.commit()

    print(f"[OK] 已重新计算 {count} 篇文章的分数")
    return count


def score_feed_articles(feed_id: int) -> int:
    """重新计算某个 feed 的文章分数"""
    count = 0
    with get_session() as session:
        articles = session.query(Article).filter_by(feed_id=feed_id).all()
        for article in articles:
            score_article(article, session)
            count += 1
        session.commit()

    print(f"[OK] 已重新计算 Feed {feed_id} 的 {count} 篇文章分数")
    return count
