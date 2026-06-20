"""PaperSentry Web UI"""

from pathlib import Path
import threading

from fastapi import BackgroundTasks, FastAPI, Request, Depends, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import or_
from sqlalchemy.orm import Session

from .config import settings
from .db import get_db
from .feed_errors import classify_feed_error
from .feeds import get_feed_fallback
from .markdown_utils import render_report_markdown
from .models import Feed, Article, UserAction
from .preference import (
    record_action_with_session, get_preference_profiles,
    adjust_feature_weight, reset_feature, export_preferences,
)
from .scorer import compute_relevance_score, score_all_articles, score_feed_articles
from .time_utils import day_bounds_local_naive, now_local_naive


# 路径
BASE_DIR = Path(__file__).parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"
TOC_IMAGES_DIR = settings.DB_PATH.parent / "toc_images"
TOC_IMAGES_DIR.mkdir(parents=True, exist_ok=True)

# FastAPI app
app = FastAPI(title="PaperSentry", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.mount("/toc-images", StaticFiles(directory=str(TOC_IMAGES_DIR)), name="toc-images")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
WEB_SESSION_STARTED_AT = now_local_naive()
WEB_SESSION_ID = WEB_SESSION_STARTED_AT.strftime("%Y%m%d%H%M%S%f")
_STARTUP_BACKFILL_LOCK = threading.Lock()
_STARTUP_BACKFILL_STATE = {
    "session_id": WEB_SESSION_ID,
    "status": "idle" if settings.STARTUP_BACKFILL_ENABLED else "disabled",
    "stage": "",
    "processed": 0,
    "total": 0,
    "stats": {},
    "error": "",
    "backup": None,
}


# ======== 辅助函数 ========

def _startup_backfill_state() -> dict:
    with _STARTUP_BACKFILL_LOCK:
        return dict(_STARTUP_BACKFILL_STATE)


def _startup_backfill_progress(event: dict) -> None:
    with _STARTUP_BACKFILL_LOCK:
        _STARTUP_BACKFILL_STATE.update({
            "status": "running",
            "stage": event.get("stage", ""),
            "processed": int(event.get("processed") or 0),
            "total": int(event.get("total") or 0),
            "stats": dict(event.get("stats") or {}),
        })


def _run_startup_backfill_task() -> None:
    from .startup_backfill import run_startup_backfill

    with _STARTUP_BACKFILL_LOCK:
        _STARTUP_BACKFILL_STATE["status"] = "running"
    try:
        report = run_startup_backfill(
            dry_run=False,
            max_articles=settings.STARTUP_BACKFILL_MAX_ARTICLES,
            batch_size=settings.STARTUP_BACKFILL_BATCH_SIZE,
            workers=settings.STARTUP_BACKFILL_WORKERS,
            progress=_startup_backfill_progress,
        )
        sections = ("abstracts", "toc", "browser", "titles", "summary_translations")
        with _STARTUP_BACKFILL_LOCK:
            _STARTUP_BACKFILL_STATE.update({
                "status": "complete",
                "stage": "complete",
                "processed": sum(int((report.get(section) or {}).get("processed") or 0) for section in sections),
                "total": sum(int((report.get(section) or {}).get("total") or 0) for section in sections),
                "stats": {
                    section: (report.get(section) or {}).get("stats", {})
                    for section in sections
                },
                "backup": report.get("backup"),
                "error": "",
            })
    except Exception as exc:
        with _STARTUP_BACKFILL_LOCK:
            _STARTUP_BACKFILL_STATE.update({
                "status": "error",
                "error": type(exc).__name__,
            })


def _schedule_startup_backfill(background_tasks: BackgroundTasks) -> None:
    if not settings.STARTUP_BACKFILL_ENABLED:
        return
    with _STARTUP_BACKFILL_LOCK:
        if _STARTUP_BACKFILL_STATE["status"] != "idle":
            return
        _STARTUP_BACKFILL_STATE["status"] = "queued"
    background_tasks.add_task(_run_startup_backfill_task)


def _previous_unread_query(db: Session):
    return db.query(Article).filter(
        Article.status == "unread",
        Article.starred.is_(False),
        Article.created_at < WEB_SESSION_STARTED_AT,
    )


def _get_feed_stats(db: Session, feed_id: int) -> dict:
    """获取 feed 的文章统计"""
    total = db.query(Article).filter_by(feed_id=feed_id).count()
    unread = db.query(Article).filter_by(feed_id=feed_id, status="unread").count()
    read = db.query(Article).filter_by(feed_id=feed_id, status="read").count()
    ignored = db.query(Article).filter_by(feed_id=feed_id, status="ignored").count()
    starred = db.query(Article).filter_by(feed_id=feed_id, starred=True).count()
    with_toc = db.query(Article).filter(
        Article.feed_id == feed_id,
        Article.image_url.isnot(None),
        Article.image_url != "",
    ).count()
    return {
        "total": total, "unread": unread, "read": read,
        "ignored": ignored, "starred": starred, "with_toc": with_toc,
    }


def _problem_feeds(db: Session) -> list[Feed]:
    feeds_with_errors = db.query(Feed).filter(
        Feed.last_error != "", Feed.last_error.isnot(None)
    ).all()
    return [
        feed for feed in feeds_with_errors
        if (info := classify_feed_error(feed)) and (info.is_error or info.is_limited)
    ]

def _get_dashboard_stats(db: Session) -> dict:
    """获取 Dashboard 统计数据"""
    today_start, today_end = day_bounds_local_naive()

    total_feeds = db.query(Feed).filter_by(active=True).count()
    feeds_with_errors = _problem_feeds(db)
    limited_feeds = [
        feed for feed in feeds_with_errors
        if (info := classify_feed_error(feed)) and info.is_limited
    ]
    error_feeds = [
        feed for feed in feeds_with_errors
        if (info := classify_feed_error(feed)) and info.is_error
    ]

    total_articles = db.query(Article).count()
    today_articles = db.query(Article).filter(
        Article.created_at >= today_start,
        Article.created_at < today_end,
    ).count()
    today_published = db.query(Article).filter(
        Article.published_at >= today_start,
        Article.published_at < today_end,
    ).count()
    unread = db.query(Article).filter_by(status="unread").count()
    read = db.query(Article).filter_by(status="read").count()
    ignored = db.query(Article).filter_by(status="ignored").count()
    starred = db.query(Article).filter_by(starred=True).count()
    high_related = db.query(Article).filter(Article.relevance_score >= 10).count()

    # 最近刷新时间
    last_feed = db.query(Feed).filter(
        Feed.last_checked_at.isnot(None)
    ).order_by(Feed.last_checked_at.desc()).first()
    last_refresh = last_feed.last_checked_at if last_feed else None

    today_unread = db.query(Article).filter(
        Article.status == "unread",
        Article.content_kind == "article",
        Article.created_at >= today_start,
        Article.created_at < today_end,
    ).all()
    for article in today_unread:
        relevance = float(article.relevance_score or 0.0)
        if relevance == 0.0:
            relevance, _reason, _matched = compute_relevance_score(
                article.title or "",
                article.summary or "",
            )
        article.dashboard_relevance_score = relevance
    today_unread.sort(
        key=lambda article: (
            article.dashboard_relevance_score,
            float(article.final_score or 0.0),
            int(article.id or 0),
        ),
        reverse=True,
    )

    return {
        "total_feeds": total_feeds,
        "failed_feeds": len(error_feeds),
        "limited_feeds_count": len(limited_feeds),
        "total_articles": total_articles,
        "today_articles": today_articles,
        "today_published": today_published,
        "unread": unread,
        "read": read,
        "ignored": ignored,
        "starred": starred,
        "high_related": high_related,
        "last_refresh": last_refresh,
        "today_unread": today_unread,
        "error_feeds": error_feeds,
        "limited_feeds": limited_feeds,
    }


# ======== 页面路由 ========

@app.get("/", response_class=HTMLResponse)
async def dashboard(
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """Dashboard 首页"""
    _schedule_startup_backfill(background_tasks)
    stats = _get_dashboard_stats(db)
    return templates.TemplateResponse("dashboard.html", {
        "request": request,
        "stats": stats,
        "now": now_local_naive(),
        "unread_rollover": {
            "session_id": WEB_SESSION_ID,
            "count": _previous_unread_query(db).count(),
        },
        "startup_backfill_state": _startup_backfill_state(),
    })


@app.get("/feeds", response_class=HTMLResponse)
async def feeds_page(request: Request, db: Session = Depends(get_db)):
    """RSS 源列表页"""
    feeds = db.query(Feed).filter_by(active=True).order_by(
        Feed.category, Feed.title
    ).all()

    feed_stats = []
    for feed in feeds:
        stats = _get_feed_stats(db, feed.id)
        feed_stats.append({
            "feed": feed,
            "stats": stats,
            "error_info": classify_feed_error(feed),
            "fallback": get_feed_fallback(feed.url),
        })

    return templates.TemplateResponse("feeds.html", {
        "request": request,
        "feed_stats": feed_stats,
    })


@app.get("/feed/{feed_id}", response_class=HTMLResponse)
async def feed_detail(
    request: Request,
    feed_id: int,
    filter: str = "all",
    sort: str = "newest",
    db: Session = Depends(get_db),
):
    """单个 RSS 源详情页"""
    feed = db.query(Feed).filter_by(id=feed_id).first()
    if not feed:
        raise HTTPException(status_code=404, detail="Feed not found")

    stats = _get_feed_stats(db, feed_id)

    # 查询文章
    query = db.query(Article).filter_by(feed_id=feed_id)

    # 筛选
    if filter == "unread":
        query = query.filter_by(status="unread")
    elif filter == "read":
        query = query.filter_by(status="read")
    elif filter == "ignored":
        query = query.filter_by(status="ignored")
    elif filter == "starred":
        query = query.filter_by(starred=True)
    elif filter == "high":
        query = query.filter(Article.relevance_score >= 10)
    elif filter == "medium":
        query = query.filter(
            Article.relevance_score >= 3,
            Article.relevance_score < 10,
        )
    elif filter == "low":
        query = query.filter(Article.relevance_score < 3)
    elif filter == "with_toc":
        query = query.filter(
            Article.image_url.isnot(None),
            Article.image_url != "",
        )

    # 排序
    if sort == "score":
        query = query.order_by(Article.final_score.desc())
    elif sort == "relevance":
        query = query.order_by(Article.relevance_score.desc())
    else:
        query = query.order_by(Article.published_at.desc().nullslast())

    articles = query.all()

    return templates.TemplateResponse("feed_detail.html", {
        "request": request,
        "feed": feed,
        "stats": stats,
        "error_info": classify_feed_error(feed),
        "fallback": get_feed_fallback(feed.url),
        "articles": articles,
        "filter": filter,
        "sort": sort,
    })


@app.get("/article/{article_id}", response_class=HTMLResponse)
async def article_detail(
    request: Request,
    article_id: int,
    db: Session = Depends(get_db),
):
    """文章详情页"""
    article = db.query(Article).filter_by(id=article_id).first()
    if not article:
        raise HTTPException(status_code=404, detail="Article not found")

    feed = db.query(Feed).filter_by(id=article.feed_id).first()
    actions = db.query(UserAction).filter_by(
        article_id=article_id
    ).order_by(UserAction.created_at.desc()).all()

    return templates.TemplateResponse("article_detail.html", {
        "request": request,
        "article": article,
        "feed": feed,
        "actions": actions,
    })


@app.get("/starred", response_class=HTMLResponse)
async def starred_page(
    request: Request,
    sort: str = "time",
    db: Session = Depends(get_db),
):
    """星标文章页"""
    query = db.query(Article).filter_by(starred=True)
    if sort == "score":
        query = query.order_by(Article.final_score.desc())
    else:
        query = query.order_by(Article.updated_at.desc())

    articles = query.all()
    return templates.TemplateResponse("starred.html", {
        "request": request,
        "articles": articles,
        "sort": sort,
    })


@app.get("/ignored", response_class=HTMLResponse)
async def ignored_page(request: Request, db: Session = Depends(get_db)):
    """忽略文章页"""
    articles = db.query(Article).filter_by(
        status="ignored"
    ).order_by(Article.updated_at.desc()).all()

    return templates.TemplateResponse("ignored.html", {
        "request": request,
        "articles": articles,
    })


@app.get("/preferences", response_class=HTMLResponse)
async def preferences_page(request: Request):
    """偏好管理页"""
    profiles = get_preference_profiles()
    return templates.TemplateResponse("preferences.html", {
        "request": request,
        "profiles": profiles,
    })


@app.get("/daily", response_class=HTMLResponse)
async def daily_report_page(request: Request):
    """每日报告页"""
    # 查找最新的报告
    reports_dir = settings.DAILY_REPORTS_DIR
    reports = sorted(reports_dir.glob("*.md"), reverse=True)
    latest_report = None
    report_content = ""
    report_html = ""

    if reports:
        latest_report = reports[0].stem
        report_content = reports[0].read_text(encoding="utf-8")
        report_html = render_report_markdown(report_content)

    return templates.TemplateResponse("daily.html", {
        "request": request,
        "latest_report": latest_report,
        "report_content": report_content,
        "report_html": report_html,
        "reports": [r.stem for r in reports[:30]],
    })


# ======== 操作路由 ========

@app.get("/api/startup-backfill/status")
async def startup_backfill_status():
    return JSONResponse(_startup_backfill_state())


@app.post("/api/articles/ignore-previous-unread")
async def ignore_previous_unread(
    session_id: str = Form(...),
    db: Session = Depends(get_db),
):
    """Ignore unread, unstarred articles that predate this Web session."""
    if session_id != WEB_SESSION_ID:
        raise HTTPException(status_code=409, detail="页面会话已过期，请刷新后重试。")

    articles = _previous_unread_query(db).order_by(Article.id).all()
    if not articles:
        return JSONResponse({"status": "ok", "count": 0})

    from .db_backup import create_consistent_backup

    try:
        backup = create_consistent_backup("before-ignore-previous-unread")
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"创建数据库备份失败：{type(exc).__name__}",
        ) from exc

    action_at = now_local_naive()
    for article in articles:
        article.status = "ignored"
        article.read_at = None
        article.updated_at = action_at
        db.add(UserAction(
            article_id=article.id,
            feed_id=article.feed_id,
            action_type="ignore_previous_unread",
            action_value=WEB_SESSION_ID,
            created_at=action_at,
        ))
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise

    return JSONResponse({
        "status": "ok",
        "count": len(articles),
        "backup": backup["backup"],
    })


@app.post("/api/article/{article_id}/action")
async def article_action(
    article_id: int,
    action: str = Form(...),
    db: Session = Depends(get_db),
):
    """处理文章操作"""
    article = db.query(Article).filter_by(id=article_id).first()
    if not article:
        raise HTTPException(status_code=404, detail="Article not found")

    action_at = now_local_naive()
    if action == "read":
        article.status = "read"
        article.read_at = action_at
        record_action_with_session(db, article, "read")
    elif action == "unread":
        article.status = "unread"
        article.read_at = None
        record_action_with_session(db, article, "unread")
    elif action == "ignore":
        article.status = "ignored"
        article.read_at = None
        record_action_with_session(db, article, "ignore")
    elif action == "unignore":
        article.status = "unread"
        article.read_at = None
        record_action_with_session(db, article, "unignore")
    elif action == "star":
        article.starred = True
        record_action_with_session(db, article, "star")
    elif action == "unstar":
        article.starred = False
        record_action_with_session(db, article, "unstar")
    elif action == "relevant":
        record_action_with_session(db, article, "mark_relevant")
    elif action == "irrelevant":
        record_action_with_session(db, article, "mark_irrelevant")
    elif action == "open":
        record_action_with_session(db, article, "open_link")
        db.commit()
        return JSONResponse({"status": "ok", "link": article.link})

    article.updated_at = action_at
    db.commit()

    # 获取来源页面的 referer
    return JSONResponse({"status": "ok", "article_id": article_id})

@app.post("/api/article/{article_id}/translate-summary")
async def translate_article_summary(
    article_id: int,
    db: Session = Depends(get_db),
):
    """Translate one stored complete English summary into Chinese."""
    article = db.query(Article).filter_by(id=article_id).first()
    if not article:
        raise HTTPException(status_code=404, detail="Article not found")
    if not (article.summary or "").strip():
        return JSONResponse({"status": "error", "message": "该文章没有可翻译的英文摘要。"}, status_code=400)
    if article.abstract_quality != "complete":
        return JSONResponse({"status": "error", "message": "仅支持翻译 complete 质量的摘要。"}, status_code=400)

    from .translation import translate_summary_with_audit

    result = translate_summary_with_audit(article.summary)
    if not result.ok:
        messages = {
            "not_configured": "摘要翻译后端未配置。",
            "timeout": "摘要翻译请求超时，请稍后重试。",
            "http_status": "摘要翻译服务返回错误状态。",
            "empty_translation": "摘要翻译服务返回空译文。",
            "parse_error": "摘要翻译响应解析失败。",
        }
        return JSONResponse({
            "status": "error",
            "message": messages.get(result.error_type, "摘要翻译失败。"),
            "error_type": result.error_type,
        }, status_code=400)

    article.summary_zh = result.text
    article.updated_at = now_local_naive()
    db.commit()
    return JSONResponse({
        "status": "ok",
        "message": "摘要翻译已保存。",
        "summary_zh": result.text,
    })

@app.post("/api/article/{article_id}/enrich")
async def enrich_article_abstract(
    article_id: int,
    db: Session = Depends(get_db),
):
    """Fetch the best public abstract for one article on demand."""
    if not db.query(Article.id).filter(Article.id == article_id).first():
        raise HTTPException(status_code=404, detail="Article not found")

    from .parser import enrich_abstracts

    result = enrich_abstracts(article_id=article_id, force=True, limit=1, dry_run=False)
    return JSONResponse({"status": "ok", **result})


@app.post("/api/feed/{feed_id}/bulk-action")
async def feed_bulk_action(
    feed_id: int,
    action: str = Form(...),
    db: Session = Depends(get_db),
):
    """Feed 批量操作"""
    feed = db.query(Feed).filter_by(id=feed_id).first()
    if not feed:
        raise HTTPException(status_code=404, detail="Feed not found")

    if action == "bulk_ignore_unread":
        # 只忽略未读且未星标的文章
        articles = db.query(Article).filter_by(
            feed_id=feed_id, status="unread", starred=False
        ).all()

        count = 0
        for article in articles:
            article.status = "ignored"
            article.read_at = None
            article.updated_at = now_local_naive()
            record_action_with_session(
                db,
                article,
                "bulk_ignore_unread_in_feed",
                learn_as="ignore",
            )
            count += 1

        db.commit()
        return JSONResponse({"status": "ok", "count": count})

    elif action == "bulk_mark_read":
        # 只标记未读且未星标的文章
        articles = db.query(Article).filter_by(
            feed_id=feed_id, status="unread", starred=False
        ).all()

        count = 0
        for article in articles:
            action_at = now_local_naive()
            article.status = "read"
            article.read_at = action_at
            article.updated_at = action_at
            record_action_with_session(
                db,
                article,
                "bulk_mark_read_in_feed",
                learn_as="read",
            )
            count += 1

        db.commit()
        return JSONResponse({"status": "ok", "count": count})

    raise HTTPException(status_code=400, detail="Invalid action")


@app.post("/api/refresh")
async def refresh_all():
    """刷新所有 RSS 源"""
    from .parser import refresh_all_feeds
    result = refresh_all_feeds()
    result["status"] = "ok"
    return JSONResponse(result)


@app.post("/api/feeds/retry-problem")
async def retry_problem_feeds(db: Session = Depends(get_db)):
    """Retry feeds currently shown in the dashboard problem list."""
    targets = _problem_feeds(db)
    feed_ids = [int(feed.id) for feed in targets]
    if not feed_ids:
        return JSONResponse({"status": "ok", "count": 0, "retried": [], "backup": None})

    from .db_backup import create_consistent_backup
    from .parser import refresh_single_feed

    backup = create_consistent_backup("before-retry-problem-feeds")
    retried = []
    success = 0
    failed = 0
    new_articles = 0
    for feed_id in feed_ids:
        result = refresh_single_feed(feed_id)
        error = result.get("error") or ""
        if error:
            failed += 1
        else:
            success += 1
        new_articles += int(result.get("new_articles") or 0)
        retried.append(result)

    return JSONResponse({
        "status": "ok",
        "count": len(feed_ids),
        "success": success,
        "failed": failed,
        "new_articles": new_articles,
        "backup": backup,
        "retried": retried,
    })


@app.post("/api/refresh/{feed_id}")
async def refresh_feed(feed_id: int):
    """刷新单个 RSS 源"""
    from .parser import refresh_single_feed
    result = refresh_single_feed(feed_id)
    result["status"] = "ok"
    return JSONResponse(result)


@app.post("/api/score")
async def rescore_all():
    """重新计算所有文章分数"""
    count = score_all_articles()
    return JSONResponse({"status": "ok", "count": count})


@app.post("/api/score/{feed_id}")
async def rescore_feed(feed_id: int):
    """重新计算某个 feed 的文章分数"""
    count = score_feed_articles(feed_id)
    return JSONResponse({"status": "ok", "count": count})


@app.post("/api/daily-report")
async def generate_report(date: str = Form(None)):
    """生成每日报告"""
    from .report import generate_daily_report
    path = generate_daily_report(date)
    return JSONResponse({"status": "ok", "path": str(path)})


@app.post("/api/preference/{feature}/adjust")
async def adjust_preference(feature: str, delta: float = Form(...)):
    """调整偏好权重"""
    adjust_feature_weight(feature, delta)
    return JSONResponse({"status": "ok"})


@app.post("/api/preference/{feature}/reset")
async def reset_preference(feature: str):
    """重置偏好"""
    reset_feature(feature)
    return JSONResponse({"status": "ok"})


@app.get("/api/export/preferences")
async def export_prefs():
    """导出偏好 JSON"""
    prefs = export_preferences()
    return JSONResponse(prefs)


@app.get("/api/daily-report/{date}")
async def get_report(date: str):
    """获取某天的报告"""
    report_path = settings.DAILY_REPORTS_DIR / f"{date}.md"
    if not report_path.exists():
        raise HTTPException(status_code=404, detail="Report not found")
    content = report_path.read_text(encoding="utf-8")
    return JSONResponse({
        "date": date,
        "content": content,
        "html": render_report_markdown(content),
    })
