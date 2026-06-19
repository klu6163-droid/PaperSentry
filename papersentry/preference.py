"""PaperSentry 偏好学习模块"""

import re

from .db import get_session
from .models import Article, Feed, UserAction, PreferenceProfile
from .time_utils import now_local_naive


# 行为权重映射
ACTION_WEIGHTS = {
    "star": 5.0,
    "unstar": -5.0,
    "read": 2.0,
    "unread": -2.0,
    "open_link": 1.0,
    "mark_relevant": 5.0,
    "mark_irrelevant": -5.0,
    "ignore": -4.0,
    "unignore": 4.0,
}


def _extract_features(title: str, summary: str, feed_title: str,
                       feed_category: str) -> list[str]:
    """从文章中提取特征"""
    features = []

    text = f"{title} {summary}".lower()

    # 提取关键词特征
    keyword_patterns = [
        r"\bpolyurethane\b", r"\bTPU\b", r"\belastomer\b",
        r"\bhydrogel\b", r"\bionogel\b", r"\bPEDOT\b",
        r"\bPVDF\b", r"\bpiezoelectric\b", r"\bbiomaterial\b",
        r"\bimplant\b", r"\bstent\b", r"\bdrug delivery\b",
        r"\bphase separation\b", r"\bSAXS\b", r"\bWAXS\b",
        r"\bpolymer\b", r"\bnanomaterial\b", r"\btissue engineering\b",
        r"\bself-healing\b", r"\btoughness\b", r"\bconductivity\b",
        r"\bcrystallization\b", r"\bsimulation\b", r"\bMonte Carlo\b",
    ]

    for pattern in keyword_patterns:
        matches = re.findall(pattern, text, re.IGNORECASE)
        for m in matches:
            features.append(f"keyword:{m.lower()}")

    # 提取 feed 和 category 特征
    if feed_title:
        features.append(f"feed:{feed_title}")
    if feed_category:
        features.append(f"category:{feed_category}")

    return features


def record_action_with_session(
    session,
    article: Article,
    action_type: str,
    action_value: str = "",
    learn_as: str | None = None,
) -> None:
    """记录用户行为并在当前 session 内更新偏好。"""
    feed = session.query(Feed).filter_by(id=article.feed_id).first()
    feed_title = feed.title if feed else ""
    feed_category = feed.category if feed else ""

    action = UserAction(
        article_id=article.id,
        feed_id=article.feed_id,
        action_type=action_type,
        action_value=action_value,
        created_at=now_local_naive(),
    )
    session.add(action)

    weight_key = learn_as or action_type
    weight = ACTION_WEIGHTS.get(weight_key, 0.0)
    if weight == 0.0:
        session.flush()
        return

    features = _extract_features(
        article.title or "",
        article.summary or "",
        feed_title,
        feed_category,
    )

    for feature in sorted(set(features)):
        profile = session.query(PreferenceProfile).filter_by(
            feature=feature
        ).first()

        if not profile:
            profile = PreferenceProfile(
                feature=feature,
                weight=0.0,
                positive_count=0,
                negative_count=0,
                updated_at=now_local_naive(),
            )
            session.add(profile)

        profile.weight += weight
        if weight > 0:
            profile.positive_count += 1
        else:
            profile.negative_count += 1
        profile.updated_at = now_local_naive()

    # SessionLocal has autoflush disabled; flush so scoring sees new profiles.
    session.flush()

    from .scorer import score_article
    score_article(article, session)


def record_action(article_id: int, action_type: str, action_value: str = ""):
    """记录用户行为并更新偏好。"""
    with get_session() as session:
        article = session.query(Article).filter_by(id=article_id).first()
        if not article:
            print(f"[WARN] 文章 {article_id} 不存在")
            return
        record_action_with_session(session, article, action_type, action_value)


def get_preference_profiles(limit: int = 200) -> list[PreferenceProfile]:
    """获取偏好权重列表，按权重绝对值排序"""
    with get_session() as session:
        profiles = session.query(PreferenceProfile).order_by(
            PreferenceProfile.weight.desc()
        ).limit(limit).all()
        return profiles


def adjust_feature_weight(feature: str, delta: float):
    """手动调整特征权重"""
    with get_session() as session:
        profile = session.query(PreferenceProfile).filter_by(
            feature=feature
        ).first()
        if profile:
            profile.weight += delta
            profile.updated_at = now_local_naive()
            session.commit()


def reset_feature(feature: str):
    """重置某个特征"""
    with get_session() as session:
        profile = session.query(PreferenceProfile).filter_by(
            feature=feature
        ).first()
        if profile:
            profile.weight = 0.0
            profile.positive_count = 0
            profile.negative_count = 0
            profile.updated_at = now_local_naive()
            session.commit()


def export_preferences() -> list[dict]:
    """导出偏好为 JSON"""
    with get_session() as session:
        profiles = session.query(PreferenceProfile).order_by(
            PreferenceProfile.weight.desc()
        ).all()
        return [
            {
                "feature": p.feature,
                "weight": p.weight,
                "positive_count": p.positive_count,
                "negative_count": p.negative_count,
                "updated_at": p.updated_at.isoformat() if p.updated_at else None,
            }
            for p in profiles
        ]
