"""PaperSentry 数据库管理"""

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker, Session
from contextlib import contextmanager

from .config import settings
from .models import Base


engine = create_engine(
    settings.DATABASE_URL,
    connect_args={"check_same_thread": False},
    echo=False,
)


@event.listens_for(engine, "connect")
def _set_sqlite_pragma(dbapi_connection, _connection_record):
    """开启 WAL：并发抓取与 Web UI 同时读写时减少锁冲突。"""
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.close()

SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine,
    expire_on_commit=False,
)


def _migrate_add_columns():
    """为旧数据库添加缺失的列（SQLite ALTER TABLE）。"""
    column_defs = [
        ("abstract_raw", "TEXT DEFAULT ''"),
        ("abstract_source", "VARCHAR(50) DEFAULT ''"),
        ("abstract_error", "TEXT DEFAULT ''"),
        ("rss_summary", "TEXT DEFAULT ''"),
        ("abstract_quality", "VARCHAR(20) DEFAULT 'missing'"),
        ("content_kind", "VARCHAR(20) DEFAULT 'article'"),
    ]
    with engine.connect() as conn:
        # 获取已有列名
        result = conn.execute(text("PRAGMA table_info(articles)"))
        existing = {row[1] for row in result}
        for col_name, col_type in column_defs:
            if col_name not in existing:
                conn.execute(text(f"ALTER TABLE articles ADD COLUMN {col_name} {col_type}"))
                print(f"  [MIGRATE] 添加列 articles.{col_name}")
        conn.commit()


def init_db():
    """初始化数据库，创建所有表"""
    settings.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    Base.metadata.create_all(bind=engine)
    _migrate_add_columns()
    print(f"[OK] 数据库已初始化: {settings.DB_PATH}")


def reset_db():
    """重置数据库，删除所有表并重新创建"""
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    print(f"[OK] 数据库已重置: {settings.DB_PATH}")


@contextmanager
def get_session() -> Session:
    """获取数据库会话"""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_db():
    """FastAPI 依赖注入用"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
