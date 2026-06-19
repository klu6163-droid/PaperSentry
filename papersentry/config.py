"""PaperSentry 配置管理"""

import os
from pathlib import Path
from dotenv import load_dotenv

# 项目根目录
PROJECT_ROOT = Path(__file__).parent.parent
load_dotenv(PROJECT_ROOT / ".env")


class Settings:
    """应用配置"""

    # 服务器配置
    HOST: str = os.getenv("PAPERSENTRY_HOST", "127.0.0.1")
    PORT: int = int(os.getenv("PAPERSENTRY_PORT", "8765"))

    # 数据库配置
    DB_PATH: Path = PROJECT_ROOT / os.getenv("PAPERSENTRY_DB_PATH", "data/papersentry.db")
    DATABASE_URL: str = f"sqlite:///{DB_PATH.as_posix()}"

    # 请求配置
    REQUEST_TIMEOUT: int = int(os.getenv("PAPERSENTRY_REQUEST_TIMEOUT", "30"))
    USER_AGENT: str = os.getenv(
        "PAPERSENTRY_USER_AGENT",
        "PaperSentry/1.0 (RSS Reader; +https://github.com/papersentry)"
    )

    # 标题翻译
    TRANSLATE_TITLES: bool = os.getenv(
        "PAPERSENTRY_TRANSLATE_TITLES", "true"
    ).strip().lower() in {"1", "true", "yes", "on"}
    TRANSLATION_URL: str = os.getenv(
        "PAPERSENTRY_TRANSLATION_URL",
        "https://translate.googleapis.com/translate_a/single",
    )
    TRANSLATION_TIMEOUT: int = int(
        os.getenv("PAPERSENTRY_TRANSLATION_TIMEOUT", "20")
    )

    # 大模型翻译端点（用于标题/摘要中文翻译）。
    # 配置 TRANSLATE_API_KEY 后优先走大模型；否则回退无密钥谷歌公开端点。
    # TRANSLATE_FORMAT: openai 兼容（/v1/chat/completions）或 anthropic（/v1/messages）
    TRANSLATE_BASE_URL: str = os.getenv("PAPERSENTRY_TRANSLATE_BASE_URL", "")
    TRANSLATE_API_KEY: str = os.getenv("PAPERSENTRY_TRANSLATE_API_KEY", "")
    TRANSLATE_MODEL: str = os.getenv("PAPERSENTRY_TRANSLATE_MODEL", "gpt-4o-mini")
    TRANSLATE_FORMAT: str = os.getenv("PAPERSENTRY_TRANSLATE_FORMAT", "openai").strip().lower()
    TRANSLATE_MAX_CHARS: int = int(os.getenv("PAPERSENTRY_TRANSLATE_MAX_CHARS", "8000"))
    TRANSLATE_TITLE_WORKERS: int = int(os.getenv("PAPERSENTRY_TRANSLATE_TITLE_WORKERS", "4"))
    TRANSLATE_SUMMARY_WORKERS: int = int(os.getenv("PAPERSENTRY_TRANSLATE_SUMMARY_WORKERS", "2"))

    # 受限 RSS 的 Crossref 回退
    CROSSREF_ROWS: int = int(os.getenv("PAPERSENTRY_CROSSREF_ROWS", "50"))
    CROSSREF_LOOKBACK_DAYS: int = int(
        os.getenv("PAPERSENTRY_CROSSREF_LOOKBACK_DAYS", "45")
    )

    # 路径配置
    FEEDS_YAML: Path = PROJECT_ROOT / "feeds.yml"
    SCORING_YAML: Path = PROJECT_ROOT / "scoring.yml"
    REPORTS_DIR: Path = PROJECT_ROOT / "reports"
    DAILY_REPORTS_DIR: Path = PROJECT_ROOT / "reports" / "daily"

    # Inoreader 配置 (预留)
    INOREADER_CLIENT_ID: str = os.getenv("INOREADER_CLIENT_ID", "")
    INOREADER_CLIENT_SECRET: str = os.getenv("INOREADER_CLIENT_SECRET", "")
    INOREADER_ACCESS_TOKEN: str = os.getenv("INOREADER_ACCESS_TOKEN", "")
    INOREADER_REFRESH_TOKEN: str = os.getenv("INOREADER_REFRESH_TOKEN", "")


settings = Settings()
