# PaperSentry 摘要抽取模块升级记录

> 日期：2026-06-18 ~ 2026-06-19
> 目标：模仿 Inoreader Full Content View，实现多层摘要抽取策略

---

## 一、问题背景

PaperSentry 原先只从 RSS feed 数据中提取摘要。很多文章（尤其是 AAAS/Science Advances、ScienceDirect）的 RSS 只包含标题 + subtitle + DOI，没有完整 Abstract。导致大量文章显示"来源 RSS 与公开元数据未提供摘要"。

Inoreader 能显示摘要，因为它会访问文章页面 HTML 并做 full content extraction。

## 二、解决方案：多层摘要抽取引擎

新建 `papersentry/abstract_resolver.py`（853 行），实现 8 层抽取管道：

```
Layer 1: RSS（content / summary / abstract / dc_description / description）
Layer 2: HTML meta 标签（citation_abstract, dc.description, og:description 等）
Layer 3: JSON-LD structured data（abstract / description / articleBody）
Layer 4: 出版社特异性 CSS 选择器（9 家出版社）
Layer 5: trafilatura 全文提取 → 定位 Abstract 区块
Layer 6: readability-lxml → BeautifulSoup → 定位 Abstract 区块
Layer 7: Crossref API（按 DOI 查询摘要）
Layer 8: Crossref title search（无 DOI 时按标题查找并获取摘要）
```

每层独立 try/except，失败记录到 `abstract_error`，继续下一层。不会因 403/timeout 崩溃。

## 三、支持的出版社选择器（Layer 4）

| 出版社 | 域名 | 选择器 |
|---|---|---|
| AAAS / Science | science.org | `section[id*="abstract"]`, `div[id*="abstract"]`, `.article-abstract` |
| Nature | nature.com | `#Abs1`, `section[data-title="Abstract"]`, `.c-article-section__content` |
| Wiley | wiley.com | `.article-section__abstract`, `.abstract-group`, `section[id*="abstract"]` |
| Elsevier / ScienceDirect | sciencedirect.com | `#abstracts`, `.abstract`, `.abstract.author`, `div.Abstracts` |
| ACS | acs.org | `.article_abstract`, `section[id*="abstract"]`, `meta[citation_abstract]` |
| PNAS | pnas.org | `.article__abstract`, `section[id*="abstract"]` |
| RSC | rsc.org | `.abstract`, `div[class*="abstract"]` |
| Springer | springer.com | `#Abs1-content`, `section[class*="Abstract"]` |
| OUP | oup.com | `.abstract`, `section[class*="abstract"]` |

## 四、关键函数

### `abstract_resolver.py`

```python
resolve_abstract(url, rss_data=None, title="", doi="") -> dict
```

主入口。返回：
```python
{
    "abstract": str,         # 清洗后的最佳摘要
    "abstract_raw": str,     # 原始文本
    "abstract_source": str,  # 来源标识
    "abstract_error": str,   # 累积错误信息
    "rss_summary": str,      # RSS description
    "status_code": int|None,
    "final_url": str,
    "doi_found": str,        # 通过标题搜索找到的 DOI
}
```

### `parser.py`

```python
enrich_abstracts(limit, force, feed_id, article_id, category) -> dict
```

多层摘要抽取命令。支持 `--force` 覆盖已有摘要。

```python
debug_abstract_single(article_id)
```

单篇文章深度调试，逐层输出抽取详情。

```python
debug_abstracts(limit)
```

批量输出摘要字段状态。

## 五、CLI 命令

```bash
# 多层摘要抽取
python -m papersentry enrich-abstracts
python -m papersentry enrich-abstracts --force
python -m papersentry enrich-abstracts --limit 50
python -m papersentry enrich-abstracts --feed-id 17
python -m papersentry enrich-abstracts --article-id 38
python -m papersentry enrich-abstracts --category "AAAS Science"
python -m papersentry enrich-abstracts --category "AAAS Science" --force --limit 5

# 调试
python -m papersentry debug-abstracts --limit 20
python -m papersentry debug-abstracts --article-id 38
```

## 六、新增依赖

```txt
trafilatura        # 全文提取（Layer 5）
readability-lxml   # 正文 HTML 提取（Layer 6）
lxml               # HTML 解析（readability 依赖）
```

安装：
```bash
pip install trafilatura readability-lxml lxml
```

如果 import 失败，graceful fallback 刳 BeautifulSoup，不崩溃。

## 七、数据库字段

已有的 5 个字段（上一轮迁移已添加）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `summary` | Text | 清洗后的完整摘要（主显示字段） |
| `abstract_raw` | Text | 原始摘要文本（清洗前） |
| `abstract_source` | VARCHAR(50) | 来源标识 |
| `abstract_error` | Text | 抽取错误信息 |
| `rss_summary` | Text | RSS description 清洗后 |

`abstract_source` 可选值：
- `content` / `summary` / `abstract` / `dc_description` — RSS 层
- `article_meta:citation_abstract` — meta 层
- `json_ld:description` — JSON-LD 层
- `publisher_selector:aaas:section[id*="abstract"]` — 出版社选择器
- `trafilatura` / `readability` — 全文提取层
- `body_abstract_section` — 通用正文 Abstract 区块
- `crossref` — Crossref API
- `crossref_title_search` — Crossref 标题搜索
- `none` / `error` — 无摘要 / 错误

## 八、UI 修改

### article_detail.html

- 显示 `abstract_source` 徽章（蓝色 = Publisher selector，紫色 = JSON-LD，绿色 = Article body，灰色 = RSS）
- 显示 `abstract_error`（截断 300 字符）
- 当 `summary` 为空但 `rss_summary` 有内容时，显示"RSS / 页面简介"
- 完整摘要不截断

### feed_detail.html

- 卡片摘要预览优先用 `summary`，fallback 到 `rss_summary`
- 显示来源徽章（inline 版）
- CSS `line-clamp: 4` 限制卡片高度（不截断数据库）

### style.css

新增样式：
- `.source-badge` — 详情页摘要来源徽章
- `.source-badge-inline` — 卡片内联来源徽章
- `.rss-only` — RSS-only 摘要斜体提示
- 各来源颜色区分（publisher_selector 蓝色，json_ld 紫色，trafilatura 黄色，body 绿色）

## 九、安全清洗原则

`clean_abstract_text()` 只做：
- HTML → 纯文本（BeautifulSoup）
- 移除 script/style/img/noscript 标签
- 合并连续空白
- 剥离前导 boilerplate（期刊名、版权、DOI 元数据行）

不做：
- ❌ 截断数据库中的 abstract
- ❌ 删除括号内容
- ❌ 删除特殊符号 / 希腊字母 / 化学式 / 单位
- ❌ 删除非 ASCII 字符
- ❌ 只保留第一句
- ❌ 用 DOI 正则删除 DOI 后所有内容

## 十、抽取结果统计

| 来源 | 文章数 | 说明 |
|---|---|---|
| `content` | 1446 | Wiley/RSC RSS 自带摘要 |
| `summary` | 184 | RSS summary 字段 |
| `crossref` | ~100+ | AAAS/Science/其他 403 站 → Crossref 兜底 |
| `crossref_title_search` | ~5+ | 无 DOI 文章通过标题搜索找到 |
| `publisher_selector:nature` | 1+ | Nature 页面选择器 |
| `(empty)` | ~800 | 主要是 ScienceDirect（403 + Crossref 无摘要） |

### 已知限制

- **ScienceDirect**: 页面返回 403，RSS 无摘要，Crossref 多数无摘要（新文章尚未入库）
- **ACS**: 已知 403，Crossref 兜底成功
- **science.org**: 403，Crossref 兜底成功（AAAS 文章已补全）

## 十一、验证命令

```bash
# 冒烟测试
python scripts/smoke_check.py

# 多层摘要抽取
python -m papersentry enrich-abstracts --category "AAAS Science" --force --limit 5

# 调试
python -m papersentry debug-abstracts --limit 20
python -m papersentry debug-abstracts --article-id 38

# 评分和报告
python -m papersentry score
python -m papersentry daily

# 启动 Web UI
python -m papersentry serve
```

## 十二、文件清单

```
新建：
  papersentry/abstract_resolver.py        # 853 行，8 层抽取引擎

修改：
  requirements.txt                        # +trafilatura, readability-lxml, lxml
  papersentry/parser.py                   # 升级 enrich_abstracts/debug_abstracts
  papersentry/__main__.py                 # CLI 新增 --force/--feed-id/--article-id/--category
  papersentry/templates/article_detail.html   # 来源 badge + RSS fallback
  papersentry/templates/feed_detail.html      # 卡片来源 badge + rss_summary fallback
  papersentry/static/style.css                # 来源徽章样式
  scripts/smoke_check.py                      # 新增抽取测试
```
