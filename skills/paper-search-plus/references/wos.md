# Web of Science 接入

## 自动检索入口

通过 `provider.py wos search` 或 MCP 调用 `wos_search`。传入 query，可选 field（TS 主题、TI 题名、DO DOI、AU 作者、SO 来源、UT 记录号）、year_start、year_end 和 max_results。登录通过 Playwright 专用浏览器配置保存。需要机构登录时，在浏览器里使用已有权限登录。设置 `WOS_LOGIN_URL` 可指定机构入口。默认等待 30 秒，返回 WoS 后继续。超时返回 `institutional_login_pending`，持续运行的 MCP 会保留浏览器，登录后重跑原查询。

只检索时返回命中总数及去重后的题名、记录号和链接。指定绝对路径 `output_dir` 会尝试逐条导出原生 RIS。使用 `full_text=true` 时另从 WoS 的全文入口、出版页标出的 PDF 或 DOI 对应的开放来源下载并核验，RIS 导出失败也会尝试全文。返回 `partial` 时分别查看 RIS 状态、`publisher_attempts` 和开放全文查询状态。WoS 收录与出版商全文访问权分别由数据库和出版商提供。

`wos_search` 批量导出时，RIS 与 PDF 使用同一文件名主体，由 WoS 记录号和经 Windows 文件名清理的题名组成。分步调用 `resolve_full_text` 或 `reuse_zotero_full_text` 时传绝对 `output_dir`，文件名以原始题名开头，末尾用方括号标出区分同名记录的短标识。兼容已有调用传入绝对 `output_path` 的用法，两个路径参数只传一个。续办可用报告中的既有 `output_path`，文件通过身份核验后直接复用。

文件名按**完整目标路径**倒推预算：题名段默认 ≤ `PSP_TITLE_CHARS`（90）字符，且 `len(绝对路径) ≤ PSP_MAX_PATH_CHARS`（230，为临时文件与 `.part` 留余量），所以 110+ 字符的深目录加 120+ 字符的长英文题名也不会再触发 Windows 260 字符 `MAX_PATH` 的 `FileNotFoundError`；目录越深题名截得越短，但始终保留可辨认的开头 + `[WOS-…]` 标识。旧版 150 字节命名的既有文件在续办时仍会被找回。

例如只读检索时传入以下 JSON。

```json
{"query":"RFID AND anti-collision","field":"TS","year_start":2018,"year_end":2023,"source_index":"SCI-EXPANDED","max_results":8}
```

2026-12-01 通过 MCP 实测上述查询，年份条件下 194 条，应用 SCI-EXPANDED 后 112 条，返回前 8 条。另一次主题查询返回 55 个不同记录号。DOI 样例的一次调用完成检索、导出、PDF 下载匹配与 Zotero 去重回查。

## 机构网页检索与导出

从 [WoS 核心合集](https://www.webofscience.com/wos/woscc/basic-search) 的 Editions 菜单核对可用索引及年份覆盖。常见选项包括 SCI-EXPANDED、SSCI、AHCI、CPCI-S 和 ESCI。实际覆盖取决于访问权限。单篇索引以题录的 Web of Science Index 字段为准。

Fielded Search 在 Topic 字段输入 `"RFID" AND "anti-collision"`，Editions 为 All，未加年份条件。返回 895 条，筛选 Article 后为 365 条，再筛选 Open Access 为 125 条。样例为 [WOS:000442864900072](https://www.webofscience.com/wos/woscc/full-record/WOS:000442864900072)，DOI 为 `10.3390/app8081282`，实查索引为 SCI-EXPANDED。单条题录通过 Export → RIS (other reference software) → Export 导出，实测默认字段包含 DOI 和 WoS 记录号。

## 全文

单 UT 直达详情页的题名优先取 `[data-ta="FullRTa-fullRecordtitle-0"]`，并过滤 `WOS Top Header`、`Web of Science` 等站点壳层文本；DOM 异常时依次回退到 `citation_title`、`document.title`，最后按 DOI 查 OpenAlex 题名。RIS 与 PDF 文件名一律使用核实后的题名。

下载按「WoS 详情页主区域 + Full Text Options 下拉菜单（含 `.cdk-overlay-pane`）免费/机构库优先 → 浏览器内直取 → 真实标签页解析 `citation_pdf_url`/PDF 链接/嵌入式 `iframe`（如 IEEE `stamp.jsp`、Wiley `pdfdirect`、PLOS `type=printable`）与浏览器附件下载接管 → 多源 DOI/题名开放来源（arXiv DOI 直推 / OpenAlex 含无 DOI 精确题名反查 / Unpaywall / Semantic Scholar / Europe PMC 含 `ptpmcrender` 直链 / OSTI / Crossref）」推进：同一篇内已触发人机校验的 host 会被记住，落地页跳转链也一并记录（如 `linkinghub.elsevier.com → www.sciencedirect.com`），之后再遇到同一入口直接标 `skipped_challenged_host` / `skipped_challenged_redirect`，不再重复撞同一堵墙。arXiv URL 按规范 ID 去重避免重复下载；HTML 页返回 401/403/429 时改在真实浏览器标签页里解析 PDF 链接或接管附件下载（覆盖 Pure、DSpace、Zenodo 等机构库，Zenodo 自动补 `?download=1`）；机构库落地页只取 `meta[name="citation_pdf_url"]`、同域 `iframe`/`embed` 与同域下载形态（`/bitstreams?/`、`/files/*.pdf`、`/download`、`?download=1`），正文引文区指向 `arxiv.org`、`neurips.cc` 等跨域参考文献的 PDF 会被收进 `external_links` 而不下载，避免把无关文献当成本文全文、也避免单篇耗时被拉长到数分钟。PDF 身份核验覆盖前 2 页（兼容机构库封面页）并对预印本标题微调做高阈值实义词核验；慢链路提供可配置预算（`PSP_PDF_TIMEOUT`，默认 180 秒）与持续低速看门狗（25 秒不足 128KB 或 60 秒后均速低于 15KB/s 即切换下一 OA 源），失败时记录 `transport_errors`。Cloudflare Turnstile 拦截的站点（ScienceDirect、OUP、Taylor & Francis、部分机构库）即使真实浏览器也被拦，归类 `bot_challenge_blocked`；有 OA 候选但没下到时归类 `oa_download_failed` 并保留 `oa_candidate_urls`。

详情页的 `open_access` 先读 `app-full-record-links`、徽章/`data-ta` 元素与标题、侧栏整段文本，再看 `citation_oa` / `dc.rights` 元数据；Gold OA 出版商的徽章偶尔完全不渲染（实测 OUP *Policy and Society* 的 `10.1093/polsoc/puae025`），此时按 DOI 回查 OpenAlex，命中就写入 `open_access: true`、`open_access_labels: ["OpenAlex: gold"]` 与 `oa_status`，避免同一篇在列表页和单 UT 详情页给出相反结论。

WoS 的出版商链接跳转至 MDPI，当前浏览器返回 Access Denied。ProQuest 链接进入 Cloudflare 拦截页。同一篇的 [德乌斯托大学机构库条目](https://deustoteka.deusto.es/items/711c4179-a370-4688-90ed-06b33b03c7ae/full) 标明出版版本和 CC BY 4.0，实取 PDF 28 页，首页题名和 DOI 与 WoS 一致。这次验证了合法开放全文，订阅限定全文仍待实测。

## Zotero 归档

项目 MCP `wos-local` 注册了 `archive`。它接受单篇期刊 RIS、已下载 PDF、全文来源 HTTPS URL 和 Zotero 顶层集合名称。先核对 PDF 首页的题名和 DOI，再按 DOI、题名查本地 Zotero「我的文库」。父条目保存 WoS 原始记录链接，PDF 附件保存实际全文来源。若已有匹配条目，返回现有归档状态，便于回查，避免再次创建条目。对于已有条目缺附件或集合不匹配的情况，当前需在 Zotero 补齐后回查。

Codex 中可用仓库虚拟环境执行 `scripts/provider.py wos check` 和 `scripts/provider.py wos archive`。归档参数通过 JSON 文件或 stdin 传入。归档使用 Zotero 桌面端的本地接口。

批量归档优先调用共享 `archive_selection`。检索和导出使用机构网页，全文可以来自已核实的开放页面或当前会话获授权的出版页面。

## 多字段检索与精选交付

在现有 field/query 基础上，wos_search 支持 rows。每行使用 field、query 和 operator，可用 TS（主题）、TI（题名）、AB（摘要）、AK（作者关键词）、DO、AU、SO、UT；第一行的 operator 省略。年份仍通过 year_start/year_end 传入。验证检索式的运算顺序，复杂并列组可拆为多轮后合并。sort_by="time" 或 "citations" 在站点菜单选择降序，并记录 sort_applied。检索候选时默认保留简要字段；选中后传 include_details=true 查询发表日期、类型、来源、作者、核心合集被引、摘要和可见 DOI。详情缺字段时保留未知。

需要验证类型时传 `document_types`，可选 `Article`、`Review`、`Proceedings Paper`。工具逐条检查原始记录，在有年份条件时排除年份未知或越界项。报告区分站点总数、实际读取数、可用数与排除原因。排序控件与样本顺序独立记录。

示例
```json
{"query":"","rows":[{"field":"TI","query":"\"Recursive Self-Improvement\""},{"field":"TS","query":"\"large language models\"","operator":"AND"}],"year_start":2025,"year_end":2026,"sort_by":"time","max_results":5,"include_details":true}
```

用已选记录号做 UT 补查或定向导出，再按需获取原文（`wos-local` 进程内复用活跃 Edge 会话并在空闲 20 秒后自动释放，单 UT 交付直达详情页以减少跳转耗时）。详情页提取结构化 `authors_list`、`source_index`、`volume`、`issue`、`pages`、`article_number` 与 `open_access` 标记。找到授权下载 PDF 链接时尝试带机构会话获取（自动跟随如 Elsevier `linkinghub` 的 HTML 跳转并在遇站点人机校验时立即停止），只有通过身份核对才使用；同时通过 `resolve_full_text` 联合 OpenAlex、Europe PMC REST API 与 OSTI 解析开放 PDF，并区分 `paywall_or_no_access`、`oa_unresolved` 与 `bot_challenge_blocked`。需要用出版社提供的无 DOI 版本时，核对原文首页题名和作者，并在任务记录写入出处。

## 共享 Zotero 归档

archive_selection 接受 collection_name 及 records，可同时归档 CNKI 和 WoS 记录。每条传 title、authors（姓名数组）、year、source、url、item_type，按需补 doi、abstract、已核验的绝对 file_path、full_text_url 和 full_text_verified。正式会议用 conferencePaper；综述用 journalArticle；用户要求补充的学位论文及预印本分别用 thesis、preprint。缺全文也可写题录。

调用使用 Zotero 10 本地写入接口。Zotero 授予的持久密钥按本地文库标识保存在系统凭据库，供 MCP 和命令行重启后复用。单次授权只允许一次写操作，后续写入保存待办，一批至多发起一次授权请求。系统凭据库不可用时，当前进程仍可复用持久密钥。个人文库中已匹配的条目检查目标集合与附件 MD5，按需补缺，保留现有集合归属。历史 wos_archive 入口保留原有单篇期刊 RIS 与 PDF 调用。

Zotero 桌面端的本地持久密钥按文库和客户端使用。旧版运行时若已丢失手里的密钥，首次写入需要 Zotero 新签发一次。密钥会在明确失效后移除。 [Zotero 本地 API](https://www.zotero.org/support/dev/web_api/v3/local_api)


归档前可用 reuse_zotero_full_text 复用 Zotero 原文。传归档题录 record 和当前任务的绝对 output_dir。返回已核实的附件键、原文出处和任务目录文件路径。首次写入授权由 Zotero 负责，持久 MCP 进程可复用该次授权会话内的凭证。
