# 📚 PaperSentry - 文献哨兵

本地交互式文献追踪 Agent，用于每天追踪 RSS 科研文献源，支持阅读、忽略、星标、偏好学习和每日文献简报。

## ✨ 功能特性

- 📡 自动抓取 35+ 个主流期刊 RSS 源
- 🔍 智能相关性打分（关键词匹配 + 偏好学习 + 期刊权重）
- ⭐ 星标 / 忽略 / 已读 / 标记相关 等交互操作
- 🧠 基于用户行为的偏好学习系统
- 📋 每日 Markdown 文献简报
- 🌐 本地 Web UI (http://localhost:8765)
- 🧹 摘要质量标记（完整、RSS 截断、短描述、仅元数据）
- 💾 SQLite 本地数据库，无需外部服务

## 🚀 快速开始

### 1. 环境准备

```powershell
cd PaperSentry
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

### 2. 初始化

```powershell
# 初始化数据库
python -m papersentry init-db

# 导入 RSS 源
python -m papersentry import-feeds

# 刷新所有 RSS 源（首次可能需要几分钟）
python -m papersentry refresh

# 计算文章分数
python -m papersentry score

# 生成每日报告
python -m papersentry daily

# 为历史文章补齐中文标题与 TOC 图片
python -m papersentry translate-titles --workers 4
python -m papersentry enrich-images
```

对于返回 403、超时或连接失败的 ACS RSS，PaperSentry 会根据 `feeds.yml`
中的期刊 ISSN 自动查询 Crossref。

抓取与翻译已解耦：`refresh` 只负责抓取与入库，不会因翻译端点慢而阻塞。
新文章的中文标题留空，再由 `python -m papersentry translate-titles --workers 4`
单独补齐（默认用无密钥谷歌翻译端点，缓存到 `articles.title_zh`）。

> **分享 / 新环境提示**：默认翻译端点 `translate.googleapis.com` 无需 API key，
> 但在某些网络环境下可能不可用。若翻译失败，文章仍正常入库与打分，仅缺中文标题；
> 可在 `.env` 中设 `PAPERSENTRY_TRANSLATE_TITLES=false` 关闭翻译。

### 3. 启动 Web UI

```powershell
python -m papersentry serve
```

打开浏览器访问: **http://localhost:8765**

## 🧪 自定义研究方向

PaperSentry 默认面向高分子 / 弹性体 / 生物材料方向。换方向时只需改两个文件:

- **`feeds.yml`** — 增删 RSS 源，改完 `python -m papersentry import-feeds && python -m papersentry refresh`
- **`scoring.yml`** — 调整 `high_keywords` / `medium_keywords` / `low_patterns` / `high_priority_journals`，改完 `python -m papersentry score` 重算

无需改动任何 Python 代码。

## 📖 日常使用

1. **每天打开 Dashboard** - 查看今日新增文献和推荐
2. **先看高相关文献** - 系统会根据关键词和偏好自动排序
3. **对不相关文章点 Ignore** - 系统会学习你的偏好
4. **对重要文章点 Star** - 星标文章不会被批量忽略
5. **对已读但重要的文章也可以点 Star** - 用于后续精读
6. **在某个 RSS 源页面里** - 可以点击"一键忽略本 RSS 中未读文章"
7. **系统会根据这些行为逐步学习偏好** - 后续推荐会越来越准

期刊目录页、封面、勘误和撤稿通知会从默认推荐中排除。带省略号的 RSS 简讯不会再被
当作完整摘要，后续可通过摘要补全命令继续查询公开页面和 Crossref。

## 🎯 Web UI 页面

| 页面 | 说明 |
|------|------|
| `/` | Dashboard - 今日总览、推荐、统计 |
| `/feeds` | RSS 源列表 - 查看所有源状态 |
| `/feed/{id}` | 单个源详情 - 筛选、排序、批量操作 |
| `/article/{id}` | 文章详情 - 完整信息、操作历史 |
| `/starred` | 星标文章 - 待精读列表 |
| `/ignored` | 忽略文章 - 可恢复 |
| `/daily` | 每日报告 - Markdown 格式 |
| `/preferences` | 偏好管理 - 查看和调整权重 |

## 🔧 CLI 命令

```powershell
python -m papersentry init-db        # 初始化数据库
python -m papersentry check-feeds    # 检查 feeds.yml 重复 URL/标题
python -m papersentry import-feeds   # 从 feeds.yml 导入 RSS 源
python -m papersentry refresh        # 刷新所有 RSS 源
python -m papersentry refresh-feed --feed-id 1  # 刷新单个 RSS 源
python -m papersentry score          # 重新计算所有文章分数
python -m papersentry daily          # 生成每日 Markdown 报告
python -m papersentry serve          # 启动本地 Web UI
python -m papersentry export         # 导出文章、用户行为和偏好数据
python -m papersentry reset-db       # 重置数据库（需二次确认）
```

## ⏰ 定时任务

### 方法 1: Windows Task Scheduler

1. 打开 **任务计划程序** (Task Scheduler)
2. 创建基本任务
3. 触发器: 每天 8:30
4. 操作: 启动程序
   - 程序: `powershell.exe`
   - 参数: `-ExecutionPolicy Bypass -File "D:\CC Code\projects\文献追踪\PaperSentry\scripts\run_daily.ps1"`

### 方法 2: 手动运行

```powershell
# 刷新 + 打分 + 生成报告
.\scripts\run_daily.ps1

# 启动 Web UI
.\scripts\open_app.ps1
```

## 📊 打分系统

### 最终分数 = 加权相关性 + 加权偏好 + 加权期刊权重

> 打分规则全部在 **`scoring.yml`** 中配置，换研究方向时改这一个文件即可，无需改动代码。改完运行 `python -m papersentry score` 重算全部分数。

```
final_score = relevance_weight * relevance_score
            + preference_weight * preference_score
            + journal_priority_weight * journal_priority_score
```

三个维度的量纲不同（relevance 命中多个高关键词可达 +50，而期刊权重仅 +3），
因此默认对 preference / journal_priority 放大，避免高关键词文章淹没期刊与个人偏好。
权重系数在 `scoring.yml` 的 `weights:` 段调整。

#### 相关性分数 (relevance_score)

- **高相关关键词** (polyurethane, TPU, hydrogel, PEDOT, PVDF 等): 每命中 +5，短语额外 +3，标题命中额外 +2
- **中相关关键词** (polymer, nanomaterial, biointerface 等): 每命中 +2，标题命中额外 +1
- **低优先级主题** (纯药代动力学、纯临床、纯有机合成等): -4 到 -8，仅当文本中无任何高相关命中时才生效，避免误杀交叉方向文章

#### 偏好分数 (preference_score)

根据用户行为动态学习:
- ⭐ Star: +5 (强正反馈)
- ✓ Read: +2 (中等正反馈)
- 🔗 Open: +1 (弱正反馈)
- 👍 Relevant: +5 (强正反馈)
- ✗ Ignore: -4 (强负反馈)
- 👎 Irrelevant: -5 (强负反馈)

#### 期刊权重 (journal_priority_score)

高优先级期刊 (Nature Materials, JACS, Advanced Materials 等): +2.5 ~ +3.0，
未命中时按 feed category 给基础分。期刊名与分数在 `scoring.yml` 的
`high_priority_journals` / `category_scores` 段配置。

## ⚠️ 注意事项

### ACS RSS 403 问题

ACS (American Chemical Society) 的 RSS 源可能会返回 403 Forbidden 错误。这是 ACS 服务器的限制，**不是程序崩溃**。

**解决方案**:
1. PaperSentry 会记录 403 错误到 `feed.last_error`
2. Dashboard 会显示抓取失败的源
3. 可使用 ACS e-Alerts + Inoreader 邮件简讯作为兜底
4. 后续版本会增加 `newsletter_parser.py` 解析 ACS e-Alert 邮件

### 数据安全

- 所有数据存储在本地 `data/papersentry.db`
- 审计时间戳按本地时间保存，用于 Dashboard 和每日报告的“今天”统计
- 不会下载全文 PDF，只处理 RSS 中的标题、摘要、链接、DOI、图片
- 不会绕过付费墙
- 用户行为数据完全本地存储

### 维护脚本

```powershell
# 不碰真实数据库的离线检查
python -B scripts\smoke_check.py
python -B -m unittest discover -s tests -v

# 只读审计：按质量、来源、出版社统计，并列出拟变更
python -B -m papersentry audit-abstracts
python -B -m papersentry audit-abstracts --category "Nature Portfolio" --limit 20

# SQLite 一致性备份会包含已提交的 WAL 状态，并校验备份本身
python -B -m papersentry backup-db --label before-abstract-repair

# 旧数据库启用 Wiley 关联 DOI 字段前，必须先备份并 dry-run
python -B scripts\migrate_related_doi_columns.py --dry-run
python -B scripts\migrate_related_doi_columns.py --apply

# 仅用已缓存 raw_json 修复，默认 dry-run；写库必须显式 --apply
python -B -m papersentry repair-abstracts --dry-run --batch-size 25
python -B -m papersentry repair-abstracts --apply --batch-size 25

# 联网补全同样默认 dry-run，并限制全局/单域名并发
# 顺序：出版社公开页面 -> Crossref -> OpenAlex/PubMed/Europe PMC/
# Semantic Scholar -> DOI/题名严格匹配的出版社 Figshare；不会下载 PDF
python -B -m papersentry enrich-abstracts --limit 28 --dry-run --workers 4 --per-domain 2
python -B -m papersentry enrich-abstracts --limit 28 --apply --workers 4 --per-domain 2 --batch-size 7

# 可用 --feed-id、--article-id、--article-ids、--category、--retry-errors
# 和 --resume-after-id 控制范围、断点续跑与失败重试

# 从官方文章页提取 DOI/题名已校验的 TOC 图片；默认 dry-run
python -B -m papersentry discover-page-toc --feed-id 29 --limit 5 --dry-run
python -B -m papersentry discover-page-toc --feed-id 29 --limit 5 --apply --batch-size 5

# ScienceDirect CDN TOC 补全也必须限定单一 feed，写库需显式 --apply
python -B -m papersentry discover-toc --feed-id 10 --limit 5 --dry-run

# 旧版本若曾用 UTC 写入 created_at/updated_at，可先预览再迁移
python scripts\migrate_legacy_utc_timestamps.py --dry-run
python scripts\migrate_legacy_utc_timestamps.py --apply
```

### 星标文章保护

- ⭐ 星标文章**不会被批量忽略**
- 忽略文章可以恢复
- 已读文章也可以星标

## 🔮 Inoreader 集成 (预留)

第一版以本地状态为准，不依赖 Inoreader API。

如需后续同步 Inoreader 的已读/星标状态:
1. 在 `.env` 中配置 Inoreader API 凭据
2. 参考 `papersentry/inoreader_client.py` 实现同步逻辑
3. Inoreader API 文档: https://www.inoreader.com/developers/

## 📁 项目结构

```
PaperSentry/
├─ README.md
├─ requirements.txt
├─ .env.example
├─ feeds.yml                    # RSS 源配置
├─ scoring.yml                  # 打分规则配置（关键词/期刊/权重）
├─ data/
│   └─ papersentry.db           # SQLite 数据库
├─ reports/
│   └─ daily/
│       └─ YYYY-MM-DD.md        # 每日报告
├─ papersentry/
│   ├─ __init__.py
│   ├─ __main__.py              # CLI 入口
│   ├─ config.py                # 配置管理
│   ├─ db.py                    # 数据库管理
│   ├─ models.py                # SQLAlchemy 模型
│   ├─ feeds.py                 # RSS 源管理
│   ├─ parser.py                # RSS 解析器
│   ├─ scorer.py                # 打分系统
│   ├─ preference.py            # 偏好学习
│   ├─ report.py                # 报告生成
│   ├─ web.py                   # FastAPI Web UI
│   ├─ inoreader_client.py      # Inoreader 客户端 (预留)
│   ├─ templates/               # Jinja2 模板
│   └─ static/                  # 静态文件
└─ scripts/
    ├─ run_daily.ps1            # 每日任务脚本
    └─ open_app.ps1             # 启动 Web UI 脚本
```

## 🛠️ 技术栈

- Python 3.10+
- FastAPI + Uvicorn
- Jinja2 模板引擎
- SQLite + SQLAlchemy
- feedparser (RSS 解析)
- requests + BeautifulSoup4
- python-dateutil, PyYAML, python-dotenv

## 📝 License

MIT License
