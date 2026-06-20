"""PaperSentry 数据库模型"""

from sqlalchemy import (
    Column, Integer, String, Text, Boolean, Float, DateTime, ForeignKey, JSON
)
from sqlalchemy.orm import DeclarativeBase, relationship

from .time_utils import now_local_naive


class Base(DeclarativeBase):
    pass


class Feed(Base):
    """RSS 源"""
    __tablename__ = "feeds"

    id = Column(Integer, primary_key=True, autoincrement=True)
    title = Column(String(500), nullable=False)
    category = Column(String(200), default="")
    url = Column(String(1000), nullable=False, unique=True)
    html_url = Column(String(1000), default="")
    active = Column(Boolean, default=True)
    last_checked_at = Column(DateTime, nullable=True)
    last_success_at = Column(DateTime, nullable=True)
    last_error = Column(Text, default="")
    created_at = Column(DateTime, default=now_local_naive)
    updated_at = Column(DateTime, default=now_local_naive, onupdate=now_local_naive)

    articles = relationship("Article", back_populates="feed", lazy="dynamic")


class Article(Base):
    """文章"""
    __tablename__ = "articles"

    id = Column(Integer, primary_key=True, autoincrement=True)
    feed_id = Column(Integer, ForeignKey("feeds.id"), nullable=False)
    title = Column(String(1000), nullable=False)
    title_zh = Column(String(1000), default="")
    link = Column(String(2000), default="")
    doi = Column(String(500), default="")
    guid = Column(String(2000), default="")
    published_at = Column(DateTime, nullable=True)
    summary = Column(Text, default="")
    abstract_raw = Column(Text, default="")          # 原始摘要文本（清洗前）
    abstract_source = Column(String(50), default="")  # article_meta / page_description / rss / crossref / none
    abstract_error = Column(Text, default="")          # 摘要抓取错误
    rss_summary = Column(Text, default="")             # RSS description 清洗后（当 abstract 来源非 RSS 时保留）
    abstract_quality = Column(String(20), default="missing")  # complete / truncated / short / metadata / missing
    content_kind = Column(String(20), default="article")      # article / issue / notice
    image_url = Column(String(2000), default="")
    raw_json = Column(JSON, nullable=True)
    status = Column(String(20), default="unread")  # unread, read, ignored
    starred = Column(Boolean, default=False)
    relevance_score = Column(Float, default=0.0)
    preference_score = Column(Float, default=0.0)
    journal_priority_score = Column(Float, default=0.0)
    final_score = Column(Float, default=0.0)
    reason = Column(Text, default="")
    matched_keywords = Column(Text, default="")
    # 作者结构化（一作/二作/末作 + 全量），RSS 不可靠识别通讯，末作仅在 ≥2 作者时标「疑通讯」
    first_author = Column(String(500), nullable=True)
    second_author = Column(String(500), nullable=True)
    last_author = Column(String(500), nullable=True)
    last_author_is_corresponding = Column(Boolean, default=False)
    authors_json = Column(Text, nullable=True)  # 全量作者 JSON，便于审计/展开
    # Wiley TOC/cover wrapper 关联研究论文
    related_article_doi = Column(String(500), default="")       # 关联研究论文 DOI
    related_article_url = Column(String(2000), default="")      # 关联研究论文 URL
    related_match_reason = Column(Text, default="")              # 匹配原因说明
    # 摘要中文翻译（英文原文仍在 summary 列）
    summary_zh = Column(Text, default="")
    read_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=now_local_naive)
    updated_at = Column(DateTime, default=now_local_naive, onupdate=now_local_naive)

    feed = relationship("Feed", back_populates="articles")
    actions = relationship("UserAction", back_populates="article", lazy="dynamic")


class UserAction(Base):
    """用户行为记录"""
    __tablename__ = "user_actions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    article_id = Column(Integer, ForeignKey("articles.id"), nullable=False)
    feed_id = Column(Integer, ForeignKey("feeds.id"), nullable=False)
    action_type = Column(String(50), nullable=False)
    action_value = Column(String(200), default="")
    created_at = Column(DateTime, default=now_local_naive)

    article = relationship("Article", back_populates="actions")


class PreferenceProfile(Base):
    """偏好权重"""
    __tablename__ = "preference_profile"

    id = Column(Integer, primary_key=True, autoincrement=True)
    feature = Column(String(200), nullable=False, unique=True)
    weight = Column(Float, default=0.0)
    positive_count = Column(Integer, default=0)
    negative_count = Column(Integer, default=0)
    updated_at = Column(DateTime, default=now_local_naive, onupdate=now_local_naive)
