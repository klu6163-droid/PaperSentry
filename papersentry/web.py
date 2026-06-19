"""PaperSentry Web UI"""

from pathlib import Path

from fastapi import FastAPI, Request, Depends, Form, HTTPException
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
from .scorer import score_all_articles, score_feed_articles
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


# ======== 辅助函数 ========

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


def _get_dashboard_stats(db: Session) -> dict:
    """获取 Dashboard 统计数据"""
    today_start, today_end = day_bounds_local_naive()

    total_feeds = db.query(Feed).filter_by(active=True).count()
    feeds_with_errors = db.query(Feed).filter(
        Feed.last_error != "", Feed.last_error.isnot(None)
    ).all()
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

    # Dashboard recommendations require both a real abstract and a TOC host
    # verified to allow direct image loading from the local UI.
    top5 = db.query(Article).filter(
        Article.status == "unread",
        Article.content_kind == "article",
        Article.summary.isnot(None),
        Article.summary != "",
        Article.image_url.isnot(None),
        Article.image_url != "",
        or_(
            Article.image_url.contains("ars.els-cdn.com"),
            Article.image_url.contains("pubs.rsc.org"),
            Article.image_url.contains("cdn.journals.aps.org"),
        ),
    ).order_by(Article.final_score.desc()).limit(5).all()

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
        "top5": top5,
        "error_feeds": error_feeds,
        "limited_feeds": limited_feeds,
    }


# ======== 页面路由 ========

@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request, db: Session = Depends(get_db)):
    """Dashboard 首页"""
    stats = _get_dashboard_stats(db)
    return templates.TemplateResponse("dashboard.html", {
        "request": request,
        "stats": stats,
        "now": now_local_naive(),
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

    if action == "read":
        article.status = "read"
        record_action_with_session(db, article, "read")
    elif action == "unread":
        article.status = "unread"
        record_action_with_session(db, article, "unread")
    elif action == "ignore":
        article.status = "ignored"
        record_action_with_session(db, article, "ignore")
    elif action == "unignore":
        article.status = "unread"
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

    article.updated_at = now_local_naive()
    db.commit()

    # 获取来源页面的 referer
    return JSONResponse({"status": "ok", "article_id": article_id})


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
            article.status = "read"
            article.updated_at = now_local_naive()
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
