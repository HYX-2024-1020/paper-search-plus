# 知网适配器

默认执行专业检索。参数和返回字段以 MCP tools/list 及 [登记表](../providers.json) 为准。入口使用本地机构会话的可见 Edge。

## 检索与题录

- cnki_search 的 search_mode="professional" 进入知网高级检索页，再选择「专业检索」。网页帮助确认 SU（主题）、TI（篇名）、KY（关键词）、AB（摘要）、TKA（篇关摘）、LY（来源）、DOI、CF 等字段。参考网页给出的引号和布尔语法，拆开长查询试查。
- 真实冒烟使用 SU='大语言模型' and SU=('自我改进' + '自训练' + '自进化')，传 db_code="CJFD" 和 sort_by="citations"，核对了专业检索、期刊筛选和知网被引降序控件。CNKI 空白被引单元格返回 null。核对词法时可用短表达式，勿把不同数据库的语法直接复用。
- 支持 sort_by="relevance"、"time"、"citations" 和 max_pages。分别记录网站显示总量、读取行数、去重后的候选数和硬筛选后的可用量。返回排序控件证据、样本顺序及缺失值数量。控件未确认或观察到顺序矛盾时，时间与被引结果只按样本重排。
- 知网专业检索结果页没有「来源类别」分面（该分面只在总库/高级检索视图）。当 `search_mode="professional"` 同时传 `source_index` 时，若检索式只由 `SU='…'` 组成，会自动降级为基础检索再去勾选分面，并在结果里返回 `search_mode_fallback: "professional_source_filter"` 与 `original_query`；含 TI/KY/AB 等字段的复合检索式不降级，以免改变检索含义。分面失败时 `source_filter.diagnostics` 会给出分组是否找到、可见标签、点击后勾选态与结果总数变化。
- db_code 可用 CJFD（期刊）、CPFD（会议）、CDFD（博士）或 CMFD（硕士）。依靠文献类型分面或结果行的「数据库」字段核对。年份条件严格过滤。source_index 执行结果页来源类别，可选 EI、北大核心、CSCD、CSSCI、SCI。每轮选一个，再合并结果。只有分面确认才给题录打来源类别标签。单篇 Engineering Village accession number 需要独立核验。
- 用 cnki_details 查询选中记录的原始页，返回能读取的摘要、DOI、来源和类型证据。若题录或摘要信息不完整，可用出版社验证。采用基本搜索补查时传 search_mode="basic"，并在检索记录说明原因和实际执行方式。

## 原文及验证

- cnki_download_pdf 接受真实详情链接、原文目录绝对路径和题名。优先 PDF，可能返回 CAJ。根据首页身份核对后才计为已核验。
- 同一知网浏览器会话的检索、详情和下载顺序运行，并在连续检索/详情/下载请求间自动施加礼貌间隔（默认 `CNKI_MIN_REQUEST_INTERVAL=2.5` 秒加随机抖动），避免高频连刷触发整站风控；无待验证/待登录页空闲约 20 秒后自动关闭 Edge 释放 `PROFILE_DIR` 锁（被占用时返回 `profile_in_use`）。登录探测访问正常检索首页 `https://kns.cnki.net/kns8s/` 并同时识别 CARSI 与校园网 IP 自动登录 Cookie（`Ecp_LoginStuts`/`LID`/`c_m_LinID`）。
- 知网对 `kns.cnki.net` 启用了滑块拼图风控：未持有通行 Cookie 时任何检索、详情或下载入口都会 302 到 `/verify/home?captchaType=blockPuzzle`。MCP 内置自动验证（可通过 `CNKI_AUTO_CAPTCHA=0` 关闭）：读取验证页的背景图与拼图块，用掩膜模板匹配求出缺口横坐标，再以带缓动的鼠标轨迹拖动滑块，最多换图重试 4 次；通过后站点把通行 Cookie 写入 `PROFILE_DIR`，后续请求不再触发验证。自动验证不适用（例如点选文字验证）时才转入人工流程：记录暂停标记并置前现有验证页，按 `captcha_wait`（默认 30 秒）被动观察原标签页，人工通过且稳定 ≥ 4 秒后自动续办一次；若再次跳回验证入口则立即关闭该任务页并保持暂停，同时在返回结果中附带 `verification_state`（区分 `verification_repeated` / `verification_page_closed` / `non_interactive_desktop`）与 `verification_trace` 跳转轨迹。若运行在非交互隐藏桌面（如沙箱终端 `exebox-...`）则立即短路关闭隐藏页并提示改由宿主直连 MCP 工具完成人工验证。若调用前跨进程暂停标记已存在，则直接返回 `already_paused: true` 与 `verification_window_opened: false`，并在 `retry_after_seconds` 给出剩余冷却时间。知网的风控等级按请求速率限时抬升（实测同一配置静置后从 `clickWord` 回落到 `blockPuzzle`），因此暂停标记默认冷却 `CNKI_PAUSE_COOLDOWN=180` 秒后自动续办一次，避免一次风控停死整段链路；设为 0 则恢复「必须人工恢复」的旧行为。用户明确要求恢复时调用 `cnki_resume_after_verification`，确认可继续后按检查点重放待办。Windows 常规检索使用最小化窗口和后台标签页。
- 收到 HTTP 429 时保留 Retry-After。明确 HTTP 403 和安全验证分别处理。条目无权下载时记录站点状态并尝试用户允许的合法全文来源。
- 完整工作流把已核实的两库题录交给共享 archive_selection。历史 cnki_import_to_zotero 仍用于兼容既有期刊调用。旧 cnki_batch 的下载与入库默认值保持不变，完整跨库检索按 Skill 流程先精选再下载。

知网入口及语法以实际网页为准。[知网高级检索](https://kns.cnki.net/kns8s/AdvSearch)
