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
python -m papersentry translate-titles --limit 20 --dry-run
python -m papersentry translate-titles --limit 20 --apply --workers 4
python -m papersentry enrich-images
```

对于返回 403、超时或连接失败的 ACS RSS，PaperSentry 会根据 `feeds.yml`
中的期刊 ISSN 自动查询 Crossref。

抓取与翻译已解耦：`refresh` 只负责抓取与入库，不会因翻译端点慢而阻塞。
New articles keep `title_zh` empty during RSS refresh. Preview with `python -m papersentry translate-titles --limit 20 --dry-run`, then cache reviewed results with `python -m papersentry translate-titles --limit 20 --apply --workers 4`.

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

可选的 Camoufox/Playwright 回退只会在 `discover-browser-metadata` 这类显式命令中运行，普通摘要补全默认关闭浏览器，`discover-browser-metadata` 会对小批 dry-run/apply 授权一次浏览器运行。它只读取无需交互即可展示的公开 HTML/meta/JSON-LD/Abstract 区块和图片元数据。遇到登录、验证码、Cloudflare challenge、订阅或机构访问提示时会返回 `access_restricted`，不会点击或绕过访问控制。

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

# 受控浏览器回退仅用于显式小批 ACS 公开页面；普通补全默认关闭且命令默认 dry-run
# 需先在 .env 配置 PAPERSENTRY_CAMOUFOX_PYTHON/PAPERSENTRY_CAMOUFOX_EXECUTABLE
python -B -m papersentry discover-browser-metadata --article-id 2230 --dry-run
python -B -m papersentry discover-browser-metadata --feed-id 9 --limit 5 --dry-run
python -B -m papersentry discover-browser-metadata --feed-id 9 --limit 5 --apply --batch-size 5

# 摘要中文翻译默认只预览 complete 且缺 summary_zh 的摘要；写库必须显式 --apply
python -B -m papersentry translate-summaries --feed-id 9 --limit 5 --dry-run
python -B -m papersentry translate-summaries --feed-id 9 --limit 5 --apply --workers 2
python -B -m papersentry translate-summaries --article-id 2230 --dry-run

# 从官方文章页提取 DOI/题名已校验的 TOC 图片；默认 dry-run
python -B -m papersentry discover-page-toc --feed-id 29 --limit 5 --dry-run
python -B -m papersentry discover-page-toc --feed-id 29 --limit 5 --apply --batch-size 5

# ScienceDirect CDN TOC 补全也必须限定单一 feed，写库需显式 --apply
python -B -m papersentry discover-toc --feed-id 10 --limit 5 --dry-run

# 旧版本若曾用 UTC 写入 created_at/updated_at，可先预览再迁移
python scripts\migrate_legacy_utc_timestamps.py --dry-run
python scripts\migrate_legacy_utc_timestamps.py --apply
```

### Web UI 启动自动回填

On the first dashboard open of each Web service session, PaperSentry freezes missing abstract, missing TOC, missing `title_zh`, and missing `summary_zh` article IDs, then attempts bounded backfill in small batches. The dashboard does not wait for network work; the header shows abstract, TOC, title translation, summary translation, and final status. Apply mode creates one `before-startup-backfill` consistent backup before writes.

The automatic path first uses cached RSS data, public publisher pages, Crossref, OpenAlex, Europe PMC, Semantic Scholar, and verified public image CDNs. If those leave ACS DOI articles incomplete, an explicit startup Camoufox fallback can run for at most `PAPERSENTRY_STARTUP_BACKFILL_CAMOUFOX_LIMIT` articles (`--with-camoufox` for CLI dry-run/apply, or `.env` for Web startup). It never uses an LLM to generate English abstracts or images. Title translation may use the no-key translation endpoint; summary translation only runs when a translation backend is configured. CAPTCHA, login, Cloudflare challenge, subscription, and institutional access barriers are recorded as failures and not bypassed.

```powershell
# 小批只读验证
python -B -m papersentry startup-backfill --limit 3 --batch-size 3 --workers 1 --dry-run
python -B -m papersentry startup-backfill --limit 3 --batch-size 3 --workers 1 --with-camoufox --camoufox-limit 10 --dry-run

# 手动执行小批；命令会先备份
python -B -m papersentry startup-backfill --limit 10 --batch-size 5 --workers 2 --apply
```

Each service session tries at most 5000 candidates per stage by default: abstracts, TOC, title translation, and summary translation. Tune or disable this with `.env` `PAPERSENTRY_STARTUP_BACKFILL_*`. Articles that cannot be filled from trusted public sources or configured translation backends remain missing rather than guessed.

### 数据保留与空间管理

`retention-cleanup` 默认只预览，不写库、不删文件。候选仅包括已读/已忽略、未星标且最后状态时间超过保留期的文章；未读和星标始终保留。每轮最多处理 5000 篇，旧数据库首次增加 `read_at` 前会自动创建 `before-schema-migration` 一致性备份。

```powershell
# 预览 7 天策略和预计释放空间
python -B -m papersentry retention-cleanup --days 7 --backup-days 7 --dry-run

# 检查 records/files 后再执行；命令会先创建 before-retention-cleanup 备份
python -B -m papersentry retention-cleanup --days 7 --backup-days 7 --apply
```

备份清理始终至少保留最新 3 份；`data/cache` 只清理超过保留期的可再生请求缓存；`data/toc_images` 只清理超过保留期且没有剩余文章引用的孤儿文件。需要每日自动维护时，可由 Windows 任务计划程序每天调用一次上述 `--apply` 命令，保留期和单轮上限可通过 `.env` 的 `PAPERSENTRY_RETENTION_*` 调整。

### RSS、摘要和翻译运维流程

所有批量维护默认从 dry-run 开始。只有 dry-run 输出已经人工检查、目标范围明确、且已经创建新的 SQLite 一致性备份后，才允许执行 `--apply`。不要把 403、429、超时或代理错误当作“摘要缺失”直接覆盖进库。

#### 安全执行顺序

```powershell
# 1) 先确认工作树和数据库健康；不要用 reset/checkout 回退用户改动
git status --short
python -B scripts\smoke_check.py
python -B -m papersentry audit-abstracts --limit 50

# 2) RSS 刷新：只负责抓取和入库，不会批量翻译摘要
python -B -m papersentry refresh-feed --feed-id 9
python -B -m papersentry refresh

# 3) 任何写库 apply 前，先创建本轮专用备份并保留输出路径
python -B -m papersentry backup-db --label before-rss-abstract-translation-work

# 4) apply 后再跑健康检查和 Web UI smoke
python -B scripts\smoke_check.py
python -B -m papersentry serve
```

Web UI 默认地址是 `http://127.0.0.1:8765/`。数据库维护后刷新页面即可看到新数据；如果改过代码或环境变量，先停止旧服务再重新 `serve`。不要在日志、截图或文档里打印 `.env` 中的 API key。

#### dry-run 和 apply 的区别

| 命令 | dry-run 做什么 | apply 做什么 | apply 前检查 |
| --- | --- | --- | --- |
| `startup-backfill` | Freezes missing abstract, TOC, `title_zh`, and `summary_zh` candidates and previews bounded batches; no writes. Camoufox is off unless `--with-camoufox` or the startup env switch is explicit. | Creates one `before-startup-backfill` backup before the round, then writes identity-checked abstracts, validated TOC URLs, optional capped ACS Camoufox results, and translation backend results; Web dashboard schedules this once per service session. | Start with `--limit 3 --dry-run`; use `--with-camoufox --camoufox-limit 10` for the full capped validation. Access-control pages remain empty/failed. |
| `retention-cleanup` | 统计超过保留期的已读/已忽略且未星标文章、过期缓存/备份和孤儿 TOC；不迁移、不删除。 | 自动创建并校验 `before-retention-cleanup` 备份，再按 `--max-articles` 上限删除文章和关联行为；旧备份至少保留 3 份。 | 先检查 `eligible_articles`、`selected_articles`、`reclaimable_bytes` 和记录样本；未读/星标永不进入候选。 |
| `repair-abstracts` | 只用已缓存 `raw_json` 重新判定摘要质量、来源和预览；事务回滚，输出 `would_change`/`details`。不联网。 | 按 `--batch-size` 写入离线修复结果；可能清空误判完整摘要，英文摘要变化时会清空旧 `summary_zh`。当前实现不自动备份。 | 先跑 `audit-abstracts` 和小范围 `--dry-run`，再手动 `backup-db`。优先用 `--feed-id`、`--article-id`、`--category` 或小 `--limit`。 |
| `enrich-abstracts` | 联网收集候选并预览结果，顺序为出版社公开页面、Crossref、OpenAlex/PubMed/Europe PMC/Semantic Scholar、严格匹配的出版社仓储；数据库事务回滚。 | 按批写入通过完整性检查的摘要/来源/质量；不会用标题、作者、日期或图片说明生成摘要。当前实现不自动备份。 | 先限定范围和并发，例如 `--feed-id`/`--limit`/`--workers 2 --per-domain 1`；429 后降低并发或稍后用 `--retry-errors`、`--resume-after-id`。 |
| `translate-titles` | Previews articles missing `title_zh`; no translation endpoint call and no writes. | Creates `before-title-translation` backup, then writes `title_zh`; without an LLM key, only titles may use the no-key translation endpoint. | Start with `--limit 20 --dry-run`, then small-batch `--apply`; network failures keep `title_zh` empty. |
| `translate-summaries` | 只筛选 `abstract_quality == complete`、有英文 `summary`、且默认缺 `summary_zh` 的文章；不调用翻译 API，不写库。 | 调用翻译后端写入 `summary_zh`，`--force` 才重译已有中文摘要；最多 2 个摘要翻译 worker；有待翻译且后端可用时会自动创建 `before-summary-translation` 备份。 | 仍需先手动 `backup-db` 并先翻译 5-10 篇检查术语、公式、符号和可读性；不要一次翻译全库。 |
| `discover-browser-metadata` | 只对显式 `--article-id` 或 `--feed-id` 的 ACS DOI 页面运行受控 Camoufox 回退，`--limit` 硬上限 10、单 worker；预览公开摘要和 TOC 候选，事务回滚。 | 自动创建 `before-browser-metadata` 备份后写入通过 DOI/题名校验的摘要、TOC 或受限错误；仅用于公开 HTML/meta/JSON-LD/Abstract 区块和图片元数据。 | 必须已配置 `PAPERSENTRY_CAMOUFOX_PYTHON/PAPERSENTRY_CAMOUFOX_EXECUTABLE`，先单篇 dry-run 人工看 `source`、`reliability`、`toc_action`、`error`。遇到登录、验证码、Cloudflare challenge、订阅或机构访问控制时停止并记录 `access_restricted`。 |

常用小批命令：

```powershell
# 离线修复：先看 would_change/details，再备份后 apply
python -B -m papersentry repair-abstracts --feed-id 9 --limit 25 --dry-run --batch-size 25
python -B -m papersentry backup-db --label before-repair-abstracts-feed-9
python -B -m papersentry repair-abstracts --feed-id 9 --limit 25 --apply --batch-size 25

# 联网摘要补全：429 或 403 多时先减小 workers/per-domain，不要扩大批量
python -B -m papersentry enrich-abstracts --feed-id 9 --limit 10 --dry-run --workers 2 --per-domain 1
python -B -m papersentry backup-db --label before-enrich-abstracts-feed-9
python -B -m papersentry enrich-abstracts --feed-id 9 --limit 10 --apply --workers 2 --per-domain 1 --batch-size 5

# 摘要中文翻译：dry-run 不触发 API；apply 才调用翻译端点
python -B -m papersentry translate-summaries --feed-id 9 --limit 5 --dry-run
python -B -m papersentry backup-db --label before-translate-summaries-feed-9
python -B -m papersentry translate-summaries --feed-id 9 --limit 5 --apply --workers 2

# ACS 公开页面浏览器回退：只能显式小批，不能作为通用爬虫
python -B -m papersentry discover-browser-metadata --article-id 2230 --dry-run
python -B -m papersentry discover-browser-metadata --feed-id 9 --limit 5 --dry-run
python -B -m papersentry backup-db --label before-browser-metadata-feed-9
python -B -m papersentry discover-browser-metadata --feed-id 9 --limit 5 --apply --batch-size 5
```

#### 常见失败处理

| 现象 | 判断 | 处理 |
| --- | --- | --- |
| ACS RSS 403 | `refresh` 或 Dashboard 里看到 ACS feed 的 `403 Forbidden`。这是 RSS 源受限，不是程序崩溃。 | 先确认 `feeds.yml` 是否配置 Crossref 回退；单源用 `python -B -m papersentry refresh-feed --feed-id <id>` 复现。不要用浏览器回退批量抓 RSS；`discover-browser-metadata` 只用于显式小批 ACS 公开文章页。 |
| Crossref 429 | 输出含 `rate_limited`、`Crossref HTTP 429` 或 RSS 回退失败。 | 暂停扩大批量，降低 `--workers`/`--per-domain`，设置或检查 `PAPERSENTRY_CROSSREF_MAILTO` 与 `PAPERSENTRY_CROSSREF_MIN_INTERVAL`，稍后用 `--retry-errors` 或 `--resume-after-id` 接续。429 不能覆盖已有可靠摘要。 |
| Windows 系统代理 `127.0.0.1:9` | 多个来源同时出现 `connection_error`，错误里含 `127.0.0.1:9` 或本机拒绝连接。 | 这是系统/环境代理指向空端口。可临时在 `.env` 设 `PAPERSENTRY_IGNORE_SYSTEM_PROXY=true` 后重启命令，或修正 Windows/PowerShell 代理。排查时只看代理变量名和值，不打印任何 API key。 |
| 图片验证 403 | TOC 补全记录里 `toc_error` 或错误为 `image HTTP 403`。 | 说明候选图片前缀无法公开验证。保留为空或记录 `invalid`，不要下载完整大图、PDF、补充材料，也不要冒充登录态、绕过防盗链或访问控制。 |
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
