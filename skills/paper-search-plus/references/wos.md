# Web of Science 接入

## 自动检索入口

通过 `provider.py wos search` 或 MCP 调用 `wos_search`。传入 query，可选 field（TS 主题、TI 题名、DO DOI、AU 作者、SO 来源、UT 记录号）、year_start、year_end 和 max_results。登录通过 Playwright 专用浏览器配置保存。需要机构登录时，在浏览器里使用已有权限登录。设置 `WOS_LOGIN_URL` 可指定机构入口。默认等待 30 秒，返回 WoS 后继续。超时返回 `institutional_login_pending`，持续运行的 MCP 会保留浏览器，登录后重跑原查询。

可在一次 search 调用中组合任务。只检索时返回命中总数及去重后的题名、记录号和链接。指定绝对路径 output_dir 后逐条导出 WoS 原生 RIS，指定 full_text=true 后按 DOI 获取并核验开放 PDF，指定 collection_name 则继续归档到 Zotero。返回 partial 时检查每条记录的 delivery_error、full_text_status 或 archive。默认只检索。WoS 查询使用学校订阅网页；OpenAlex 仅用于定位同 DOI 的开放副本。

`wos_search` 批量导出时，RIS 与 PDF 使用同一文件名主体，由 WoS 记录号和经 Windows 文件名清理的题名组成。分步调用 `resolve_full_text` 或 `reuse_zotero_full_text` 时传绝对 `output_dir`，工具按 DOI 生成短标识并加上题名，缺 DOI 时以原题名生成短标识。兼容已有调用传入绝对 `output_path` 的用法，两个路径参数只传一个。续办可用报告中的既有 `output_path`，文件通过身份核验后直接复用。

例如只读检索时传入以下 JSON。

```json
{"query":"RFID AND anti-collision","field":"TS","year_start":2018,"year_end":2023,"source_index":"SCI-EXPANDED","max_results":8}
```

2026-12-01 通过 MCP 实测上述查询，年份条件下 194 条，应用 SCI-EXPANDED 后 112 条，返回前 8 条。另一次主题查询返回 55 个不同记录号。DOI 样例的一次调用完成检索、导出、PDF 下载匹配与 Zotero 去重回查。

## 机构网页检索与导出

从 [WoS 核心合集](https://www.webofscience.com/wos/woscc/basic-search) 的 Editions 菜单核对可用索引及年份覆盖。常见选项包括 SCI-EXPANDED、SSCI、AHCI、CPCI-S 和 ESCI。实际覆盖取决于访问权限。单篇索引以题录的 Web of Science Index 字段为准。

Fielded Search 在 Topic 字段输入 `"RFID" AND "anti-collision"`，Editions 为 All，未加年份条件。返回 895 条，筛选 Article 后为 365 条，再筛选 Open Access 为 125 条。样例为 [WOS:000442864900072](https://www.webofscience.com/wos/woscc/full-record/WOS:000442864900072)，DOI 为 `10.3390/app8081282`，实查索引为 SCI-EXPANDED。单条题录通过 Export → RIS (other reference software) → Export 导出，实测默认字段包含 DOI 和 WoS 记录号。

## 全文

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

用已选记录号做 UT 补查或定向导出，再按需获取原文。找到授权下载 PDF 链接时尝试带机构会话获取，只有通过身份核对才使用；同时可走 resolve_full_text 解析 DOI 对应的出版商或 OpenAlex 列出的开放 PDF。需要用出版社提供的无 DOI 版本时，核对原文首页题名和作者，并在任务记录写入出处。

## 共享 Zotero 归档

archive_selection 接受 collection_name 及 records，可同时归档 CNKI 和 WoS 记录。每条传 title、authors（姓名数组）、year、source、url、item_type，按需补 doi、abstract、已核验的绝对 file_path、full_text_url 和 full_text_verified。正式会议用 conferencePaper；综述用 journalArticle；用户要求补充的学位论文及预印本分别用 thesis、preprint。缺全文也可写题录。

调用使用 Zotero 10 的本地写入接口，写操作按 Zotero 提示授权。个人文库中已匹配的条目检查目标集合与附件 MD5，按需补缺，保留现有集合归属。返回父条目键、已核验附件键及集合链接。历史 wos_archive 入口保留原有单篇期刊 RIS 与 PDF 调用。

本地 API 读写、授权及文件上传机制见 [Zotero 本地 API](https://www.zotero.org/support/dev/web_api/v3/local_api)。


归档前可用 reuse_zotero_full_text 复用 Zotero 原文。传归档题录 record 和当前任务的绝对 output_dir。返回已核实的附件键、原文出处和任务目录文件路径。首次写入授权由 Zotero 负责，持久 MCP 进程可复用该次授权会话内的凭证。
