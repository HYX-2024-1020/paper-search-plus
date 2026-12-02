# 检索和交付工作流

完整任务使用 `scripts/workflow.py`。Agent 根据摸底结果列方向，撰写检索计划，并依据题录匹配、数据库索引和日期筛选。执行器以每个查询、详情、全文和 Zotero 条目为续办单位。只查请求可直接使用 MCP。

## 检索阶段

在任务目录准备 UTF-8 `search-plan.json`。提供 `topic`、`question`、`scope` 和 `providers`。每个库的 `queries` 按执行顺序排列，`id` 唯一，`parameters` 与该库的 [工具登记](../providers.json) 一致。知网可用 `details_limit` 指定需核对的不同题录数，但**默认值是 0**：列表页已有题名、作者、期刊、年份、被引和详情链接，足够初筛，检索阶段不再盲目刷几十篇详情页（这是把风控抬升到点选文字的主因）。需要补充摘要或 DOI 时，精选后再用 `scaffold-selection --details` 只对入选篇目按需拉取。WoS 用 `document_types` 请求题录类型核验，或用 `include_details` 读取摘要。把范围、方法、工况和关键指标拆成多个检索轮。

宽题用 `directions` 列出主要方向，每条查询用 `direction` 标注归属。每个启用的库都需要覆盖各方向。备选查询优先留在原方向。知网每轮选择一个 `source_index`，可多轮分别查 EI 和北大核心等分面。WoS 按核心合集索引与时间排序查找。下载目标按方向估计，避免用一个全题总数量压缩方向覆盖。

```json
{
  "topic": "主动磁轴承转子的振动抑制",
  "question": "哪些方法在转子台架上降低了可测振动？",
  "scope": "2020–2026，主动磁轴承支撑的旋转装置",
  "providers": {
    "cnki": {
      "details_limit": 12,
      "queries": [
        {"id": "同步振动", "parameters": {"query": "SU='磁悬浮转子' and SU='不平衡'", "year_start": 2020, "year_end": 2026, "sort_by": "citations", "max_results": 8}},
        {"id": "缩短词组", "fallback_for": "同步振动", "minimum_candidates": 4, "parameters": {"query": "SU='磁悬浮转子' and SU='振动'", "year_start": 2020, "year_end": 2026, "max_results": 8}}
      ]
    }
  }
}
```

`fallback_for` 引用前面已定义的查询。在候选不足、查询失败或样本与请求排序矛盾时执行补查。保留已跑完的查询，可附加检索轮或提高知网详情上限。检查报告中的网站命中、候选读取、数量、来源筛选和年份冲突。

续办优先处理中断的检索。知网安全验证的暂停标记只做短冷却：45 秒起，连续触发才翻倍（上限 300 秒），冷却过期后下一个新请求会自动重新探测，**不需要人工先喊「恢复」**。只有 `verification_required` 且 `retry_after_seconds` 很短（刚触发后的 8 秒内）或人工正在处理验证页时才需要稍等；用户明确要求立刻恢复时仍可用知网 MCP 的恢复工具或 `provider.py cnki resume_after_verification`（stdin 传入 `{}`），返回 `resumed` 或 `not_paused` 后从同一报告续办。遇到站点拒绝访问时，保留该库的检查点；访问权限恢复后，可在 `search` 阶段加 `--retry-blocked` 重试对应查询。交付阶段也会沿用仍待验证的站点状态。

若工作流运行在非交互隐藏桌面（沙箱终端 `interactive_desktop: false`），知网检索会在连接前直接跳过并写入 `environment.status = "non_interactive_desktop"`，避免反复在沙箱里启动弹不出窗口的浏览器。改用宿主的 `cnki-local` / `wos-local` 工具完成该库，或先在交互桌面启动常驻服务（`python mcp/cnki/server.py --http 8848`、`wos_archive.py --http 8849`）；端点登记在 `~/.paper-search-plus/resident.json`，`provider.py` 会自动附着，也可用 `PSP_CNKI_HTTP_URL` / `PSP_WOS_HTTP_URL` 直接指定。

## 交付阶段

程序返回码 3 表示部分交付。查看 `delivery_summary` 中的 `targets_met`（各方向全文目标与 Zotero 归档均已达成但保留付费墙/暂缺全文题录时为 `true`）、缺失全文、受阻数据库、同方向待筛候选和 Zotero 回查数。交付阶段会在 `stderr` 逐篇输出实时进度。补查后更新选择清单并续跑。用 `research_focus` 保存依据摘要提炼的研究问题或技术进展，执行器将其写入逐篇对照表。

可用内置子命令从 `search-report.json` 自动抽取规范化作者、DOI、卷期页码与数据库链接，生成待审阅的 `selection.json` 骨架（可按 `--ids` 传入 WoS 记录号、DOI 或数据库链接筛选）：

```sh
python -X utf8 skills/paper-search-plus/scripts/workflow.py scaffold-selection --report search-report.json --output selection.json
python -X utf8 skills/paper-search-plus/scripts/workflow.py scaffold-selection --report search-report.json --output selection.json --details
```

加 `--details` 时只对已入选的知网记录按需拉详情（每篇间隔 `PSP_DETAILS_INTERVAL=5` 秒，最多 `PSP_CNKI_DETAILS_MAX=12` 篇），补齐 DOI、摘要、卷期页码后再人工复核。这是把「详情页访问量」从几十篇压到精选几篇的关键，不会再把检索阶段的风控抬升到点选文字。

各方向的默认全文目标取首次入选数，补选时保留这个目标。用户指定各方向篇数时，用 `full_text_targets` 按方向填写目标。补查后仍缺原文的题录继续列出。

可在 `selection.json` 增加有序的 `reserves` 数组，字段与 `selected` 相同。每篇备选都要有方向、符合原筛选标准，并通过原数据库证据校验。已有缺口才下载对应备选；重跑复用已启用条目的检查点。未启用的备选不计入最终题录。

交付使用同一任务的 `search-report.json`。执行器逐篇核对 `database_urls` 声明的知网或 WoS 记录链接、题名，以及双方已有的 DOI。找不到匹配题录时，先在对应数据库补查并保存结果。公开全文地址填入 `pdf_url`。

在 `selection.json` 中提供 `topic`、`question`、`criteria` 和 `selected`。可选 `excluded` 用 `title` 和 `reason` 记录关键排除。每篇入选至少给：

- 书目字段 `title`、`authors`（数组）、`year`（整数）、`source`、`url`、`item_type`（`journalArticle`、`conferencePaper`、`thesis` 或 `preprint`）、`type_label`、`database_urls`（键为 `cnki` 或 `wos`）。
- 核实后的 `doi`、`volume`、`issue`、`pages` 或 `article_number`，按需提供 `abstract` 和可直接下载的授权 `pdf_url`。
- 宽题每篇填写 `directions` 数组。可附 `publication_date`、`authority` 和简短 `reason`，用于记录正式发表时间、已查证的数据库来源与题录匹配理由。程序也会从本次报告里查找对应来源分面及日期。清单列出各方向入选数与已获全文数。

默认创建或复用与主题同名的 Zotero 集合。可用 `collection_name` 指定集合，或置 `archive: false` 跳过归档。尝试获取全文后合并提交题录和已核实附件，再逐篇核对集合归属。缺少本地 Zotero 服务时仍生成其他交付物。完整交付保存在报告同级，包含文献清单、单篇与合并 RIS、`sources/` 和报告自身。

```sh
python -X utf8 skills/paper-search-plus/scripts/workflow.py search --input search-plan.json --report search-report.json
python -X utf8 skills/paper-search-plus/scripts/workflow.py deliver --input selection.json --report search-report.json
```

只有 Zotero 写入受阻时，授权恢复后运行同一命令并将阶段改为 `archive`。这会复核现有文件、条目和附件，不重新访问知网或 WoS。返回码反映本阶段的 `stage_status`；`status` 反映整轮交付。现有附件全部入库时，归档阶段可完成，整轮仍会列出缺少的原文。

使用装有 MCP 依赖的虚拟环境。默认自动发现 Antigravity（`~/.gemini/config/mcp_config.json`）或 Codex（`config.toml`）配置，可用 `--project` 选择工作区配置，或用 `--mcp-config` 指向安装生成的 stdio JSON 或 TOML。两个阶段共用同一份检索证据报告。根据待办重跑同一命令，已完成的查询和已核验文件会复用。新增可公开访问的 PDF 来源时更新 `selection.json`。如果原来源已恢复可用，用 `--retry-missing` 重试曾不可获取的文件。
