# PaperSentry RSS 摘要与 TOC 独立验证提示词

请以代码审查和只读验证者身份检查本地项目：

`D:\CC Code\projects\文献追踪\PaperSentry`

当前环境为 Windows PowerShell，日期为 2026-06-19。先完整阅读 `HANDOFF_ABSTRACT_COMPLETION.md`、`README.md`，以及本轮涉及的摘要候选、解析、工作流、元数据和 TOC 模块与测试。不要修改代码、模板、CSS 或数据库；不要执行任何 `--apply` 命令；不要进行全库联网补全；不要下载 PDF。

## 一、自动化与数据库只读验证

从项目根目录依次执行：

```powershell
python -B -m unittest discover -s tests -v
python -B scripts\smoke_check.py
python -B -m papersentry repair-abstracts --dry-run --batch-size 25
```

预期：47 项 unittest 全部通过，smoke 输出 `[OK] smoke check passed`。当前离线修复 dry-run 为 `checked = 3105`，其中 `unchanged = 3095`、`clear_non_article_summary = 10`、`would_change = 10`；这 10 条是更正/期号记录的只读重分类建议，不要直接 apply。

另用 Python/Jinja2 解析 `papersentry/templates/*.html`。只读检查 `data/papersentry.db`：总文章数应为 3105；质量分布应为 complete 1250、metadata 580、missing 489、short 80、truncated 706；`PRAGMA integrity_check` 应为 `ok`；`PRAGMA foreign_key_check` 应为空。确认 complete 中标题等于摘要、非 article、Wiley 封面/人物简介模板、常见 mojibake 均为 0。不要把合法数学公式中的 LaTeX 命令误判为污染。

## 二、代码审查重点

1. 出版社公开页面优先；第三方来源必须有精确 DOI，并以题名相似度 0.86 为最低阈值。
2. Crossref、OpenAlex、PubMed/Europe PMC、Semantic Scholar 和 Figshare 的回退顺序、缓存、限流及失败记录合理。
3. Figshare 只接受 DOI/题名一致的 journal contribution，不读取附件、PDF、缩略图或补充材料说明。
4. 多来源冲突会提示；OpenAlex 仅为完整摘要片段子集时不制造假冲突。
5. 出版社页面身份通过 citation DOI/题名校验，不能误取作者、Source Data、参考文献、推荐文章、封面说明或人物简介。
6. 第三方来源输出含中文来源标签、可靠性和“非官方摘要来源，需要核对”提示。
7. `discover-page-toc` 与 `discover-toc` 均默认 dry-run、限定 feed、小批量、显式 `--apply`；只接受官方页面 DOI/题名绑定的图片元数据，不下载 PDF。
8. 低可信候选不能覆盖高可信完整摘要，英文摘要变化必须清空旧 `summary_zh`。
9. 旧 Dashboard 的 Jinja 模板和 CSS 本轮没有改动。

## 三、样本与浏览器回归

只读抽查文章 588（Nature 官方摘要与 TOC）、2260（PubMed）、2230（OpenAlex）、2250（出版社 Figshare）和 1134 或 1294（ScienceDirect/OpenAlex）。核对标题、DOI、期刊、摘要、摘要来源、可靠性、来源提示与摘要边界；不可靠或无摘要记录保持 metadata/missing 是正确结果。

必要时启动本地服务但不要触发已读、星标或偏好写操作：

```powershell
Start-Process -FilePath "python" -ArgumentList "-B","-m","papersentry","serve" -WorkingDirectory (Get-Location) -WindowStyle Hidden
```

在 `http://127.0.0.1:8765/` 检查旧 Dashboard、原导航、Top 5、RSS 健康栏、桌面与 390x844 移动视口、上述 feed/文章详情页，并确认浏览器控制台 error/warn 为 0。不得提出或实施 UI 重做。

## 四、报告格式

先按严重程度列出问题，每条给出文件与行号、影响和可复现证据；再列开放问题与残余风险；最后简述通过项。若没有发现问题，明确写“未发现阻断问题”，并列出未覆盖的网络限制。不要用 complete 数量增长作为成功标准，以误判率、来源身份和候选边界为准。