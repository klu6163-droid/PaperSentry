# PaperSentry 摘要补全交接提示词

下面整段可直接作为下一轮 Codex 的首条提示词。

---

你正在接手本地项目：

`D:\CC Code\projects\文献追踪\PaperSentry`

目标：系统性解决科研 RSS 摘要不完整、元数据/版权/引用说明混入摘要的问题。必须保留当前已经恢复的旧 Dashboard UI，禁止重做页面、导航、配色、布局或首页信息架构。本轮重点只允许修改抓取、摘要候选选择、质量判定、离线修复、测试和必要的摘要来源提示。

## 开始前必须做

1. 先读 `README.md`、`HANDOFF_ABSTRACT_COMPLETION.md`、`papersentry/parser.py`、`papersentry/abstract_resolver.py`、`papersentry/models.py`、`papersentry/db.py`、`scripts/smoke_check.py`。
2. 检查真实数据库，但不要直接批量覆写。当前数据库是 `data/papersentry.db`，当前有效备份是：
   `data/backups/papersentry.db.reader-final-20260619-013419.bak`
3. 在任何真实数据迁移前，再创建一个 SQLite 一致性备份并执行 `PRAGMA integrity_check`。不要只复制仍有未 checkpoint WAL 的数据库文件。
4. 当前目录不是 Git 仓库，不要依赖 `git checkout` 或 `git status` 回退。
5. 当前旧 UI 已恢复，服务地址为 `http://127.0.0.1:8765/`。不要再做 Inoreader 风格 UI 改造。

## 当前数据基线

总文章数 2,556：

- `complete`: 1,267
- `truncated`: 422
- `missing`: 371
- `metadata`: 488
- `short`: 8
- 论文 `article`: 2,520
- 通知 `notice`: 22
- 期刊杂项 `issue`: 14

主要来源：`content` 1,085、空来源 838、`none` 451、`summary` 94、`crossref` 69、`crossref_title_search` 19。

注意：`complete=1267` 不是可信金标准。旧 Dashboard 的 RSC 推荐样本仍能看到摘要尾部混入：

- `To cite this article before page numbers are assigned...`
- `The content of this RSS Feed (c) The Royal Society of Chemistry`
- 期刊名、年份、卷页、DOI、作者列表等前导元数据

这说明当前质量分类存在假阳性，必须先审计再补全。

## 已经完成且应保留的改动

- `articles` 已有 `abstract_quality` 和 `content_kind` 字段。
- RSS 省略号结尾已可标为 `truncated`，短描述和纯元数据可分开保存。
- `summary` 用于完整摘要；`rss_summary` 用于截断简讯/短描述；`abstract_raw` 保存获胜候选原文；`abstract_source` 保存来源。
- PNAS 截断摘要已验证可以通过单篇 enrichment + Crossref 补成完整摘要。
- Issue Information、In This Issue、封面、勘误、撤稿等已有初步 `content_kind` 分类。
- 旧 Dashboard UI、Top 5、RSS 健康栏和原导航已经恢复。

不要推翻这些字段或把截断内容重新塞回 `summary`。

## 根因与必须修复的策略

不要再采用“第一个看起来有效就返回”或“最长文本就是摘要”的策略。改成两阶段：

### 阶段一：收集候选，不提前返回

对每篇文章收集所有可用候选，并记录来源、原文、清洗结果、HTTP 状态和错误：

1. RSS `content` / `summary` / `description`
2. 页面 `citation_abstract`、`dc.description.abstract` 等学术 meta
3. JSON-LD 中 `ScholarlyArticle` / `Article` 的 `abstract`，谨慎使用 `description`
4. 出版社 Abstract 区块选择器
5. Crossref DOI 查询
6. 无 DOI 时的 Crossref 标题查询，必须校验标题相似度
7. 只有公开、合法且无需绕过付费墙的来源；不抓 PDF，不规避访问控制

建议引入内部 `AbstractCandidate` 数据结构，至少包含：

`text_raw, text_clean, source, source_rank, quality, confidence, final_url, status_code, error`

### 阶段二：质量评估与候选决策

候选选择优先级应由“来源可信度 + 结构边界 + 完整性”共同决定，而不是单纯长度：

1. 出版社明确 Abstract 区块 / `citation_abstract`
2. DOI 精确匹配的 Crossref abstract
3. 结构明确的 RSS `ABSTRACT` 区块
4. 学术 JSON-LD `abstract`
5. 通用 description 只能作为简讯，除非通过严格完整性检查

完整摘要必须同时满足：

- 不是标题复述、卷期信息、作者列表、勘误通知或版权说明
- 不是以 `...`、`…`、`[...]`、`Read more` 结束
- 清除尾部出版信息后仍有完整自然语言结尾
- 没有已知导航、引用、版权或推荐文章文本
- 来源和 DOI/标题与目标文章一致

如果没有通过完整性检查的候选：

- 不写 `summary`
- 最佳截断描述写入 `rss_summary`
- `abstract_quality` 写 `truncated` / `short` / `metadata` / `missing`
- 保留各层失败原因，方便重试和审计

永远不要用较低质量候选覆盖已有的可信完整摘要。摘要英文发生变化时，清空旧 `summary_zh`，避免中文翻译与英文不一致。

## 必须覆盖的出版社案例

为以下真实格式建立固定回归样例，优先从数据库 `raw_json` 选取脱敏 fixture，测试不得访问网络：

1. **RSC**：同一段里包含期刊/卷页/DOI/作者、科学摘要、`To cite this article...`、`The content of this RSS Feed...`。必须精确去掉头尾模板，不删除科学正文和 DOI/化学式。
2. **APS**：正文后接 `[Phys. Rev. ...] Published ...`。去掉出版尾巴后若正文以省略号结束，必须判 `truncated`。
3. **PNAS**：`Significance... ...` 是截断简讯，不能判完整；应继续页面或 Crossref。
4. **Wiley**：TOC teaser 后有独立 `ABSTRACT` 标题，必须只取标题后的完整 Abstract。
5. **Nature**：RSS 可能只有标题或一句短描述，不能冒充摘要。
6. **ScienceDirect**：`Publication date / Source / Author(s)` 纯元数据必须为空，并走 DOI/page fallback。
7. **Crossref JATS**：保留科学符号、上下标文本、希腊字母、单位和括号，去掉 XML 包装但不截句。

## 批量补全执行策略

不要一次对 800+ 篇无差别并发请求：

1. 先做 `--dry-run` 审计命令，输出每种质量、来源、出版社和拟变更数量。
2. 优先级：星标 > 高相关 > 最近文章 > 其他；`issue/notice` 默认不补全。
3. 支持 `--limit`、`--feed-id`、`--article-id`、`--category`、断点续跑和失败重试。
4. 设置全局并发和每域名并发限制；复用 HTTP session；对 403/429/超时分类记录，不要无限重试。
5. DOI/Crossref 结果做本地缓存，避免重复请求。
6. 每批提交，失败不回滚整批；输出成功、未找到、受限、解析错误和来源分布。
7. 先选 20-50 篇覆盖各出版社的样本运行，再扩大范围。

## 验收标准

完成前必须同时满足：

1. `python -B scripts\smoke_check.py` 通过。
2. 所有 Jinja 模板可解析，旧 Dashboard 外观没有变化。
3. 数据库 `PRAGMA integrity_check` 为 `ok`。
4. 真实抽样至少覆盖上述 7 类来源，每类记录旧文本、新文本、来源和质量。
5. `complete` 中以下模式计数必须为 0：
   - 结尾省略号
   - `To cite this article`
   - `The content of this RSS Feed`
   - APS `[Phys. Rev. ...] Published ...`
   - 纯 Volume/Issue/EarlyView
   - 摘要等于标题
6. 不允许因为清洗导致摘要只剩半句或删除 DOI、化学式、希腊字母、单位。
7. 浏览器验证首页、RSS 源页、文章详情页；旧 UI、Top 5、导航、已读/星标操作保持正常，控制台无新错误。
8. 汇报修复前后质量分布，但不要把数量增长本身当成功；以误判率和人工抽样为准。

## 工作方式

先审计和写测试，再改算法；先小批真实验证，再迁移全库。遇到 RSC 这类模板必须基于 HTML 结构/明确哨兵清洗，禁止使用会误删科学句子的宽泛逐行正则。完成后给出：修改文件、真实样本结果、前后统计、备份路径、验证命令和仍受出版社访问限制的缺口。

---
