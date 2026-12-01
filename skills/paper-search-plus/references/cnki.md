# 知网适配器

默认执行专业检索。参数和返回字段以 MCP tools/list 及 [登记表](../providers.json) 为准。入口使用本地机构会话的可见 Edge。

## 检索与题录

- cnki_search 的 search_mode="professional" 进入知网高级检索页，再选择「专业检索」。网页帮助确认 SU（主题）、TI（篇名）、KY（关键词）、AB（摘要）、TKA（篇关摘）、LY（来源）、DOI、CF 等字段。参考网页给出的引号和布尔语法，拆开长查询试查。
- 真实冒烟使用 SU='大语言模型' and SU=('自我改进' + '自训练' + '自进化')，传 db_code="CJFD" 和 sort_by="citations"，核对了专业检索、期刊筛选和知网被引降序控件。CNKI 空白被引单元格返回 null。核对词法时可用短表达式，勿把不同数据库的语法直接复用。
- 支持 sort_by="relevance"、"time"、"citations" 和 max_pages。返回排序是否由网站确认、抓取页数、已读候选数、网站显示总量和文献类型依据。知网总量可以是页面所示范围的总量，实际保留条目按类型和年份复核。站点排序不可确认时，时间和被引只在已抓到的候选上重排。
- db_code 可用 CJFD（期刊）、CPFD（会议），明确要求时使用 CDFD（博士）或 CMFD（硕士）。确认文献类型分面，或用结果行的「数据库」字段逐条核对。db_code 为 CPFD 时仍须核验具体会议。年份收集后严格过滤，未知年份不进入已指定范围。source_index="EI" 仅在知网来源筛选确认后采用，单篇 Engineering Village accession number 需要独立核验。
- 用 cnki_details 查询选中记录的原始页，返回能读取的摘要、DOI、来源和类型证据。若题录或摘要信息不完整，可用出版社验证。采用基本搜索补查时传 search_mode="basic"，并在检索记录说明原因和实际执行方式。

## 原文及验证

- cnki_download_pdf 接受真实详情链接、原文目录绝对路径和题名。优先 PDF，可能返回 CAJ。根据首页身份核对后才计为已核验。
- 同一知网浏览器会话的检索、详情和下载顺序运行。观察到登录或安全验证页面时，激活浏览器标签页并尝试确认 Windows 窗口置前。验证仍在原调用等待时，页面通过后继续；超时返回 verification_required，有持久 MCP 会话时保留相应上下文。优先在该会话按原参数续办。CLI 子进程退出后使用任务记录重放未完成操作。
- 收到 HTTP 429 时保留 Retry-After。明确 HTTP 403 和安全验证分别处理。条目无权下载时记录站点状态并尝试用户允许的合法全文来源。
- 完整工作流把已核实的两库题录交给共享 archive_selection。历史 cnki_import_to_zotero 仍用于兼容既有期刊调用。旧 cnki_batch 的下载与入库默认值保持不变，完整跨库检索按 Skill 流程先精选再下载。

知网入口及语法以实际网页为准。[知网高级检索](https://kns.cnki.net/kns8s/AdvSearch)
