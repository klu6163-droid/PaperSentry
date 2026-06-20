"""PaperSentry CLI 入口"""

import sys
import uvicorn

from .config import settings


def main():
    """CLI 主入口"""
    if len(sys.argv) < 2:
        print("PaperSentry - 本地交互式文献追踪 Agent")
        print("")
        print("用法: python -m papersentry <command>")
        print("")
        print("命令:")
        print("  init-db        初始化数据库")
        print("  import-feeds   从 feeds.yml 导入 RSS 源")
        print("  check-feeds    检查 feeds.yml 重复 URL/标题")
        print("  refresh        刷新所有 RSS 源")
        print("  refresh-feed   刷新单个 RSS 源 (--feed-id)")
        print("  score          重新计算所有文章分数")
        print("  daily          生成每日 Markdown 报告")
        print("  translate-titles  preview/fill missing title_zh (default dry-run; --apply writes)")
        print("  enrich-images  从已存 RSS 数据补齐 TOC 图片")
        print("  repair-metadata  从已存 RSS 数据修复摘要、TOC 和作者")
        print("  repair-authors   从已存 RSS 数据补齐作者（一作/二作/末作）")
        print("  audit-abstracts   只读摘要质量审计（支持 --limit/--feed-id/--article-id/--category）")
        print("  repair-abstracts  小批修复已缓存 RSS 摘要（默认 dry-run；--apply 写库）")
        print("  enrich-abstracts  候选收集与补全（默认 --dry-run；写库必须显式 --apply）")
        print("  backup-db        创建包含 WAL 状态的 SQLite 一致性备份")
        print("  retention-cleanup  清理过期已读/忽略文章、旧备份和孤儿缓存（默认 dry-run）")
        print("  startup-backfill  fill missing abstracts, TOC, title_zh and summary_zh (default dry-run; --with-camoufox is explicit)")
        print("  debug-abstracts   调试摘要抽取（--limit N 或 --article-id N 单篇深度调试）")
        print("  translate-summaries  批量补齐摘要中文翻译（默认 dry-run；--apply 写库）")
        print("  discover-toc  从公开图片 CDN 验证并补齐缺失 TOC")
        print("  discover-aaas-toc  从 Europe PMC 补齐单个 AAAS RSS 的首图（默认 dry-run）")
        print("  discover-page-toc  从身份校验后的官方文章页补齐单个 RSS 的 TOC（默认 dry-run）")
        print("  discover-browser-metadata  受控浏览器回退补齐 ACS 摘要/TOC（默认 dry-run）")
        print("  serve          启动本地 Web UI")
        print("  export         导出文章、用户行为和偏好数据")
        print("  reset-db       重置数据库")
        return

    command = sys.argv[1]

    if command == "init-db":
        from .db import init_db
        init_db()

    elif command == "import-feeds":
        from .feeds import import_feeds
        import_feeds()

    elif command == "check-feeds":
        from .feeds import load_feeds_yaml, report_duplicate_feeds
        report_duplicate_feeds(load_feeds_yaml())

    elif command == "refresh":
        from .parser import refresh_all_feeds
        refresh_all_feeds()

    elif command == "refresh-feed":
        feed_id = None
        for i, arg in enumerate(sys.argv):
            if arg == "--feed-id" and i + 1 < len(sys.argv):
                feed_id = int(sys.argv[i + 1])
        if feed_id is None:
            print("[ERROR] 请指定 --feed-id")
            return
        from .parser import refresh_single_feed
        result = refresh_single_feed(feed_id)
        print(result)

    elif command == "score":
        from .scorer import score_all_articles
        score_all_articles()

    elif command == "daily":
        from .report import generate_daily_report
        generate_daily_report()

    elif command == "translate-titles":
        limit = None
        feed_id = None
        workers = 4
        dry_run = True
        for i, arg in enumerate(sys.argv):
            if arg == "--limit" and i + 1 < len(sys.argv):
                limit = int(sys.argv[i + 1])
            elif arg == "--feed-id" and i + 1 < len(sys.argv):
                feed_id = int(sys.argv[i + 1])
            elif arg == "--workers" and i + 1 < len(sys.argv):
                workers = int(sys.argv[i + 1])
            elif arg == "--camoufox-limit" and i + 1 < len(sys.argv):
                camoufox_limit = int(sys.argv[i + 1])
            elif arg == "--with-camoufox":
                camoufox_fallback = True
            elif arg == "--no-camoufox":
                camoufox_fallback = False
            elif arg == "--apply":
                dry_run = False
            elif arg == "--dry-run":
                dry_run = True
        from .abstract_workflow import print_json_report
        from .translation import backfill_title_translations
        print_json_report(backfill_title_translations(
            limit=limit,
            feed_id=feed_id,
            workers=workers,
            dry_run=dry_run,
        ))

    elif command == "enrich-images":
        limit = None
        for i, arg in enumerate(sys.argv):
            if arg == "--limit" and i + 1 < len(sys.argv):
                limit = int(sys.argv[i + 1])
        from .parser import backfill_article_images
        backfill_article_images(limit=limit)

    elif command == "repair-metadata":
        limit = None
        for i, arg in enumerate(sys.argv):
            if arg == "--limit" and i + 1 < len(sys.argv):
                limit = int(sys.argv[i + 1])
        from .parser import repair_stored_article_metadata
        repair_stored_article_metadata(limit=limit)

    elif command == "repair-authors":
        limit = None
        for i, arg in enumerate(sys.argv):
            if arg == "--limit" and i + 1 < len(sys.argv):
                limit = int(sys.argv[i + 1])
        from .parser import backfill_article_authors
        backfill_article_authors(limit=limit)

    elif command == "audit-abstracts":
        limit = None
        feed_id = None
        article_id = None
        category = None
        for i, arg in enumerate(sys.argv):
            if arg == "--limit" and i + 1 < len(sys.argv):
                limit = int(sys.argv[i + 1])
            elif arg == "--feed-id" and i + 1 < len(sys.argv):
                feed_id = int(sys.argv[i + 1])
            elif arg == "--article-id" and i + 1 < len(sys.argv):
                article_id = int(sys.argv[i + 1])
            elif arg == "--category" and i + 1 < len(sys.argv):
                category = sys.argv[i + 1]
        from .abstract_workflow import audit_abstracts, print_json_report
        print_json_report(audit_abstracts(
            limit=limit,
            feed_id=feed_id,
            article_id=article_id,
            category=category,
        ))

    elif command == "repair-abstracts":
        limit = None
        feed_id = None
        article_id = None
        category = None
        dry_run = True
        batch_size = 25
        for i, arg in enumerate(sys.argv):
            if arg == "--limit" and i + 1 < len(sys.argv):
                limit = int(sys.argv[i + 1])
            elif arg == "--feed-id" and i + 1 < len(sys.argv):
                feed_id = int(sys.argv[i + 1])
            elif arg == "--article-id" and i + 1 < len(sys.argv):
                article_id = int(sys.argv[i + 1])
            elif arg == "--category" and i + 1 < len(sys.argv):
                category = sys.argv[i + 1]
            elif arg == "--apply":
                dry_run = False
            elif arg == "--dry-run":
                dry_run = True
            elif arg == "--batch-size" and i + 1 < len(sys.argv):
                batch_size = int(sys.argv[i + 1])
        from .abstract_workflow import (
            print_json_report,
            repair_offline_abstracts,
        )
        print_json_report(repair_offline_abstracts(
            limit=limit,
            feed_id=feed_id,
            article_id=article_id,
            category=category,
            dry_run=dry_run,
            batch_size=batch_size,
        ))
    elif command == "enrich-abstracts":
        limit = None
        force = False
        feed_id = None
        article_id = None
        article_ids = None
        category = None
        dry_run = True
        workers = 4
        per_domain = 2
        batch_size = 10
        retry_errors = False
        resume_after_id = None
        for i, arg in enumerate(sys.argv):
            if arg == "--limit" and i + 1 < len(sys.argv):
                limit = int(sys.argv[i + 1])
            elif arg == "--force":
                force = True
            elif arg == "--feed-id" and i + 1 < len(sys.argv):
                feed_id = int(sys.argv[i + 1])
            elif arg == "--article-id" and i + 1 < len(sys.argv):
                article_id = int(sys.argv[i + 1])
            elif arg == "--article-ids" and i + 1 < len(sys.argv):
                article_ids = [
                    int(value) for value in sys.argv[i + 1].split(",") if value.strip()
                ]
            elif arg == "--category" and i + 1 < len(sys.argv):
                category = sys.argv[i + 1]
            elif arg == "--apply":
                dry_run = False
            elif arg == "--dry-run":
                dry_run = True
            elif arg == "--workers" and i + 1 < len(sys.argv):
                workers = int(sys.argv[i + 1])
            elif arg == "--per-domain" and i + 1 < len(sys.argv):
                per_domain = int(sys.argv[i + 1])
            elif arg == "--batch-size" and i + 1 < len(sys.argv):
                batch_size = int(sys.argv[i + 1])
            elif arg == "--retry-errors":
                retry_errors = True
            elif arg == "--resume-after-id" and i + 1 < len(sys.argv):
                resume_after_id = int(sys.argv[i + 1])
        from .parser import enrich_abstracts
        enrich_abstracts(
            limit=limit,
            force=force,
            feed_id=feed_id,
            article_id=article_id,
            article_ids=article_ids,
            category=category,
            dry_run=dry_run,
            workers=workers,
            per_domain=per_domain,
            batch_size=batch_size,
            retry_errors=retry_errors,
            resume_after_id=resume_after_id,
        )

    elif command == "backup-db":
        label = "manual"
        for i, arg in enumerate(sys.argv):
            if arg == "--label" and i + 1 < len(sys.argv):
                label = sys.argv[i + 1]
        import json
        from .db_backup import create_consistent_backup
        print(json.dumps(create_consistent_backup(label), ensure_ascii=False, indent=2))

    elif command == "retention-cleanup":
        days = settings.RETENTION_DAYS
        backup_days = settings.RETENTION_BACKUP_DAYS
        min_backups = settings.RETENTION_MIN_BACKUPS
        max_articles = settings.RETENTION_MAX_ARTICLES
        dry_run = True
        for i, arg in enumerate(sys.argv):
            if arg == "--days" and i + 1 < len(sys.argv):
                days = int(sys.argv[i + 1])
            elif arg == "--backup-days" and i + 1 < len(sys.argv):
                backup_days = int(sys.argv[i + 1])
            elif arg == "--min-backups" and i + 1 < len(sys.argv):
                min_backups = int(sys.argv[i + 1])
            elif arg == "--max-articles" and i + 1 < len(sys.argv):
                max_articles = int(sys.argv[i + 1])
            elif arg == "--apply":
                dry_run = False
            elif arg == "--dry-run":
                dry_run = True
        import json
        from .retention import run_retention_cleanup
        print(json.dumps(run_retention_cleanup(
            days=days,
            backup_days=backup_days,
            min_backups=min_backups,
            max_articles=max_articles,
            dry_run=dry_run,
        ), ensure_ascii=False, indent=2))
    elif command == "startup-backfill":
        max_articles = settings.STARTUP_BACKFILL_MAX_ARTICLES
        batch_size = settings.STARTUP_BACKFILL_BATCH_SIZE
        workers = settings.STARTUP_BACKFILL_WORKERS
        camoufox_fallback = settings.STARTUP_BACKFILL_CAMOUFOX_ENABLED
        camoufox_limit = settings.STARTUP_BACKFILL_CAMOUFOX_LIMIT
        dry_run = True
        for i, arg in enumerate(sys.argv):
            if arg in {"--limit", "--max-articles"} and i + 1 < len(sys.argv):
                max_articles = int(sys.argv[i + 1])
            elif arg == "--batch-size" and i + 1 < len(sys.argv):
                batch_size = int(sys.argv[i + 1])
            elif arg == "--workers" and i + 1 < len(sys.argv):
                workers = int(sys.argv[i + 1])
            elif arg == "--camoufox-limit" and i + 1 < len(sys.argv):
                camoufox_limit = int(sys.argv[i + 1])
            elif arg == "--with-camoufox":
                camoufox_fallback = True
            elif arg == "--no-camoufox":
                camoufox_fallback = False
            elif arg == "--apply":
                dry_run = False
            elif arg == "--dry-run":
                dry_run = True
        import json
        from .startup_backfill import run_startup_backfill
        print(json.dumps(run_startup_backfill(
            dry_run=dry_run,
            max_articles=max_articles,
            batch_size=batch_size,
            workers=workers,
            camoufox_fallback=camoufox_fallback,
            camoufox_limit=camoufox_limit,
        ), ensure_ascii=False, indent=2))
    elif command == "debug-abstracts":
        limit = 20
        article_id = None
        for i, arg in enumerate(sys.argv):
            if arg == "--limit" and i + 1 < len(sys.argv):
                limit = int(sys.argv[i + 1])
            elif arg == "--article-id" and i + 1 < len(sys.argv):
                article_id = int(sys.argv[i + 1])
        from .parser import debug_abstracts, debug_abstract_single
        if article_id is not None:
            debug_abstract_single(article_id)
        else:
            debug_abstracts(limit=limit)

    elif command == "translate-summaries":
        limit = None
        feed_id = None
        article_id = None
        workers = None
        dry_run = True
        force = False
        for i, arg in enumerate(sys.argv):
            if arg == "--limit" and i + 1 < len(sys.argv):
                limit = int(sys.argv[i + 1])
            elif arg == "--feed-id" and i + 1 < len(sys.argv):
                feed_id = int(sys.argv[i + 1])
            elif arg == "--article-id" and i + 1 < len(sys.argv):
                article_id = int(sys.argv[i + 1])
            elif arg == "--workers" and i + 1 < len(sys.argv):
                workers = int(sys.argv[i + 1])
            elif arg == "--apply":
                dry_run = False
            elif arg == "--dry-run":
                dry_run = True
            elif arg == "--force":
                force = True
        from .abstract_workflow import print_json_report
        from .translation import backfill_summary_translations
        print_json_report(backfill_summary_translations(
            limit=limit,
            feed_id=feed_id,
            article_id=article_id,
            workers=workers,
            dry_run=dry_run,
            force=force,
        ))

    elif command == "discover-toc":
        limit = 10
        feed_id = None
        workers = 4
        batch_size = 5
        dry_run = True
        for i, arg in enumerate(sys.argv):
            if arg == "--limit" and i + 1 < len(sys.argv):
                limit = int(sys.argv[i + 1])
            elif arg == "--feed-id" and i + 1 < len(sys.argv):
                feed_id = int(sys.argv[i + 1])
            elif arg == "--workers" and i + 1 < len(sys.argv):
                workers = int(sys.argv[i + 1])
            elif arg == "--batch-size" and i + 1 < len(sys.argv):
                batch_size = int(sys.argv[i + 1])
            elif arg == "--apply":
                dry_run = False
            elif arg == "--dry-run":
                dry_run = True
        if feed_id is None:
            print("[ERROR] 请指定 --feed-id")
            return
        from .abstract_workflow import print_json_report
        from .parser import backfill_remote_toc_images
        print_json_report(backfill_remote_toc_images(
            feed_id=feed_id,
            limit=limit,
            workers=workers,
            dry_run=dry_run,
            batch_size=batch_size,
        ))
    elif command == "discover-aaas-toc":
        limit = 10
        feed_id = None
        workers = 2
        batch_size = 10
        dry_run = True
        for i, arg in enumerate(sys.argv):
            if arg == "--limit" and i + 1 < len(sys.argv):
                limit = int(sys.argv[i + 1])
            elif arg == "--feed-id" and i + 1 < len(sys.argv):
                feed_id = int(sys.argv[i + 1])
            elif arg == "--workers" and i + 1 < len(sys.argv):
                workers = int(sys.argv[i + 1])
            elif arg == "--batch-size" and i + 1 < len(sys.argv):
                batch_size = int(sys.argv[i + 1])
            elif arg == "--apply":
                dry_run = False
            elif arg == "--dry-run":
                dry_run = True
        if feed_id is None:
            print("[ERROR] 请指定 --feed-id")
            return
        from .abstract_workflow import print_json_report
        from .toc_workflow import backfill_aaas_toc_images
        print_json_report(backfill_aaas_toc_images(
            feed_id=feed_id,
            limit=limit,
            dry_run=dry_run,
            workers=workers,
            batch_size=batch_size,
        ))
    elif command == "discover-page-toc":
        limit = 10
        feed_id = None
        workers = 2
        batch_size = 5
        dry_run = True
        for i, arg in enumerate(sys.argv):
            if arg == "--limit" and i + 1 < len(sys.argv):
                limit = int(sys.argv[i + 1])
            elif arg == "--feed-id" and i + 1 < len(sys.argv):
                feed_id = int(sys.argv[i + 1])
            elif arg == "--workers" and i + 1 < len(sys.argv):
                workers = int(sys.argv[i + 1])
            elif arg == "--batch-size" and i + 1 < len(sys.argv):
                batch_size = int(sys.argv[i + 1])
            elif arg == "--apply":
                dry_run = False
            elif arg == "--dry-run":
                dry_run = True
        if feed_id is None:
            print("[ERROR] 请指定 --feed-id")
            return
        from .abstract_workflow import print_json_report
        from .page_toc_workflow import backfill_official_page_toc_images
        print_json_report(backfill_official_page_toc_images(
            feed_id=feed_id,
            limit=limit,
            dry_run=dry_run,
            workers=workers,
            batch_size=batch_size,
        ))
    elif command == "discover-browser-metadata":
        limit = 5
        feed_id = None
        article_id = None
        workers = None
        batch_size = 5
        dry_run = True
        force = False
        for i, arg in enumerate(sys.argv):
            if arg == "--limit" and i + 1 < len(sys.argv):
                limit = int(sys.argv[i + 1])
            elif arg == "--feed-id" and i + 1 < len(sys.argv):
                feed_id = int(sys.argv[i + 1])
            elif arg == "--article-id" and i + 1 < len(sys.argv):
                article_id = int(sys.argv[i + 1])
            elif arg == "--workers" and i + 1 < len(sys.argv):
                workers = int(sys.argv[i + 1])
            elif arg == "--batch-size" and i + 1 < len(sys.argv):
                batch_size = int(sys.argv[i + 1])
            elif arg == "--apply":
                dry_run = False
            elif arg == "--dry-run":
                dry_run = True
            elif arg == "--force":
                force = True
        from .abstract_workflow import discover_browser_metadata, print_json_report
        print_json_report(discover_browser_metadata(
            feed_id=feed_id,
            article_id=article_id,
            limit=limit,
            dry_run=dry_run,
            workers=workers,
            batch_size=batch_size,
            force=force,
        ))
    elif command == "serve":
        from .db import init_db
        init_db()
        print(f"[OK] 启动 Web UI: http://{settings.HOST}:{settings.PORT}")
        uvicorn.run(
            "papersentry.web:app",
            host=settings.HOST,
            port=settings.PORT,
            reload=False,
        )

    elif command == "export":
        import json
        from .db import get_session
        from .models import Article, UserAction
        from .preference import export_preferences

        with get_session() as session:
            articles = session.query(Article).all()
            articles_data = [
                {
                    "id": a.id, "title": a.title, "title_zh": a.title_zh,
                    "link": a.link, "image_url": a.image_url,
                    "doi": a.doi, "status": a.status, "starred": a.starred,
                    "read_at": a.read_at.isoformat() if a.read_at else None,
                    "final_score": a.final_score, "feed_id": a.feed_id,
                }
                for a in articles
            ]

            actions = session.query(UserAction).all()
            actions_data = [
                {
                    "id": a.id, "article_id": a.article_id,
                    "feed_id": a.feed_id, "action_type": a.action_type,
                    "created_at": a.created_at.isoformat() if a.created_at else None,
                }
                for a in actions
            ]

        prefs = export_preferences()

        export = {
            "articles": articles_data,
            "actions": actions_data,
            "preferences": prefs,
        }

        output_path = settings.PROJECT_ROOT / "data" / "export.json"
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(export, f, ensure_ascii=False, indent=2)
        print(f"[OK] 数据已导出: {output_path}")

    elif command == "reset-db":
        confirm = input("⚠️  确定要重置数据库吗？所有数据将丢失！(输入 yes 确认): ")
        if confirm.strip().lower() == "yes":
            from .db import reset_db
            reset_db()
        else:
            print("[CANCEL] 已取消重置")

    else:
        print(f"[ERROR] 未知命令: {command}")
        print("运行 python -m papersentry 查看帮助")


if __name__ == "__main__":
    main()
