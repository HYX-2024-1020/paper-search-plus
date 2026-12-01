# 检索和交付工作流

完整任务使用 `scripts/workflow.py`。Agent 根据摸底结果列方向，撰写检索计划，并依据题录匹配、数据库索引和日期筛选。执行器以每个查询、详情、全文和 Zotero 条目为续办单位。只查请求可直接使用 MCP。

## 检索阶段

在任务目录准备 UTF-8 `search-plan.json`。提供 `topic`、`question`、`scope` 和 `providers`。每个库的 `queries` 按执行顺序排列，`id` 唯一，`parameters` 与该库的 [工具登记](../providers.json) 一致。知网可用 `details_limit` 指定需核对的不同题录数。WoS 用 `document_types` 请求题录类型核验，或用 `include_details` 读取摘要。把范围、方法、工况和关键指标拆成多个检索轮。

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

## 交付阶段

在 `selection.json` 中提供 `topic`、`question`、`criteria` 和 `selected`。可选 `excluded` 用 `title` 和 `reason` 记录关键排除。每篇入选至少给：

- 书目字段 `title`、`authors`（数组）、`year`（整数）、`source`、`url`、`item_type`（`journalArticle`、`conferencePaper`、`thesis` 或 `preprint`）、`type_label`、`database_urls`（键为 `cnki` 或 `wos`）。
- 核实后的 `doi`、`volume`、`issue`、`pages` 或 `article_number`，按需提供 `abstract` 和可直接下载的授权 `pdf_url`。
- 宽题每篇填写 `directions` 数组。可附 `publication_date`、`authority` 和简短 `reason`，用于记录正式发表时间、已查证的数据库来源与题录匹配理由。程序也会从本次报告里查找对应来源分面及日期。清单列出各方向入选数与已获全文数。

默认创建或复用与主题同名的 Zotero 集合。可用 `collection_name` 指定集合，或置 `archive: false` 跳过归档。先写题录，再补已核实附件。缺少本地 Zotero 服务时仍生成其他交付物。完整交付保存在报告同级，包含文献清单、单篇与合并 RIS、`sources/` 和报告自身。

```sh
python -X utf8 skills/paper-search-plus/scripts/workflow.py search --input search-plan.json --report search-report.json
python -X utf8 skills/paper-search-plus/scripts/workflow.py deliver --input selection.json --report search-report.json
```

使用装有 MCP 依赖的虚拟环境。默认读取 Codex 用户配置，可用 `--project` 选择工作区配置，或用 `--mcp-config` 指向安装生成的 stdio JSON 或 TOML。两个阶段可以共用一个报告。根据待办重跑同一命令，已完成的查询和已核验文件会复用。新增可公开访问的 PDF 来源时更新 `selection.json`。如果原来源已恢复可用，用 `--retry-missing` 重试曾不可获取的文件。
