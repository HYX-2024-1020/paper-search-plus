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
- 同一知网浏览器会话的检索、详情和下载顺序运行，并在连续检索/详情/下载请求间自动施加礼貌间隔（默认 `CNKI_MIN_REQUEST_INTERVAL=2.5` 秒加随机抖动），避免高频连刷触发整站风控；无待验证/待登录页空闲约 20 秒后自动关闭 Edge 释放 `PROFILE_DIR` 锁（被占用时返回 `profile_in_use`）。`cnki_login_status` 默认只读本地 Cookie（毫秒级返回 `probe: "cookie"` 或 `"cookie_file"`），不再为一次状态查询启动浏览器空转；需要页面级确认时传 `probe: true`，只做一次 8 秒超时的首页探测，既不自动验证也不等待人工。两种方式都识别 CARSI 与校园网 IP 自动登录 Cookie（`Ecp_LoginStuts`/`LID`/`c_m_LinID`）。
- 知网对 `kns.cnki.net` 启用了滑块拼图风控：未持有通行 Cookie 时任何检索、详情或下载入口都会 302 到 `/verify/home?captchaType=blockPuzzle`。MCP 内置自动验证（可通过 `CNKI_AUTO_CAPTCHA=0` 关闭）：读取验证页的背景图与拼图块，用掩膜模板匹配求出缺口横坐标，再以带缓动的鼠标轨迹拖动滑块，最多换图重试 4 次；通过后站点把通行 Cookie 写入 `PROFILE_DIR`，后续请求不再触发验证。
- 自动验证只处理**滑块拼图**（`blockPuzzle`）。点选文字（`clickWord`）依赖图像 OCR 与文字语义匹配，可靠性低且失败会加速风控升级，因此**不做自动破解**，一律转人工：立刻把验证页置前，按 `captcha_wait`（默认 `CNKI_VERIFY_WAIT=75` 秒）被动观察原标签页，页面一离开 `/verify/` 且稳定 ≥ 4 秒就自动续办一次。**人工处理中的窗口不会被收走**：即使暂停冷却到期，只要页面还停在验证页，新请求只返回 `already_paused` + `verification_window_opened: true`，不会关闭窗口、也不会另开请求；人工点完后再调用一次即自动续办。同一页通过后又跳回验证时立即关闭该任务页，返回里带 `verification_state`（`verification_repeated` / `verification_page_closed` / `non_interactive_desktop`）与 `verification_trace`。
- **点选文字目前无法自动通过**：验证题型与 `ident` 绑定。把验证页 URL 的 `captchaType` 改成 `blockPuzzle` 后，页面确实会渲染滑块、也能拿到并拖动（`/verify-api/get` 按请求类型发挑战），但 `/verify-api/web/check` 会按 `ident` 绑定的题型校验，拖完就跳回点选；对同一目标连续重试 6 次，服务端仍然只发 `clickWord`。所以遇到点选时不要绕，直接置前窗口交给人工（页面离开 `/verify/` 后自动续办，人工处理中的窗口不会被冷却逻辑收走）。
- 当前策略固定为「滑块自动、点选人工」；另有一个**实验性**的点选文字自动尝试（`CNKI_AUTO_CLICKWORD=1` 开启，默认关闭；实测：纯模板 8%、加 ddddocr 逐字识别后真实校验 10 张过 1 张、9 张因置信度不足放弃，暂不建议开启，后续路线见 issue #3）：从提示 `请依次点击【…】` 取目标字，按纯色平涂切出候选字块，用系统字体按字块原生尺寸做多字体/多角度 IoU 匹配，再按提示顺序以拟人节奏点击。实测对站点真实校验接口的通过率仅约 10%（`scripts/clickword_eval.py` 可复测），近形字和遮挡字容易认错，所以默认不开启；开启后置信度不足会直接放弃，不提交坐标、也不增加失败次数。
- 暂停只是**短冷却**，不再「一动就永久锁死」：首次触发冷却 45 秒（`CNKI_PAUSE_COOLDOWN`），短时间内连续触发按 2 倍递增、上限 300 秒（`CNKI_PAUSE_MAX_COOLDOWN`）。冷却期内用户主动发起的新请求不会被陈旧标记直接拒绝：超过 `CNKI_PROBE_MIN_GAP`（默认 8 秒）就自动重新探测一次，成功即清除标记。只有「刚触发后 8 秒内」「人工正在处理验证页」或显式设置 `CNKI_PAUSE_COOLDOWN=0` 三种情况才返回 `already_paused: true`，并附 `retry_after_seconds` 与 `can_auto_resume`。`cnki_resume_after_verification` 因此变成可选：仅在用户明确要求立刻恢复时调用，返回 `resumed` 或 `not_paused` 后按检查点续办。
- 若运行在非交互隐藏桌面（沙箱终端返回 `interactive_desktop: false`，如 `exebox-...`），浏览器窗口永远弹不出来：立即短路关闭隐藏页并提示改由宿主直连的 `cnki-local` 工具完成人工验证；`workflow.py` 在检索前就会识别该环境并跳过知网，避免反复重启浏览器。根治办法是让服务常驻在交互桌面：`python mcp/cnki/server.py --http 8848`（WoS 为 `wos_archive.py --http 8849`），端点写入 `~/.paper-search-plus/resident.json`，沙箱里的 `provider.py` / `workflow.py` 会自动通过 streamable-HTTP 附着同一进程，既不会弹不出窗，也不会抢占 `PROFILE_DIR`。Windows 常规检索使用最小化窗口和后台标签页。
- 检索阶段默认不再批量刷详情页：`search-plan.json` 未写 `details_limit` 时按 0 处理，列表页题录足够初筛；精选后用 `workflow.py scaffold-selection --details` 只对入选的少量篇目按需拉详情（每篇间隔 `PSP_DETAILS_INTERVAL=5` 秒，上限 `PSP_CNKI_DETAILS_MAX=12`）。
- 收到 HTTP 429 时保留 Retry-After。明确 HTTP 403 和安全验证分别处理。条目无权下载时记录站点状态并尝试用户允许的合法全文来源。
- 完整工作流把已核实的两库题录交给共享 archive_selection。历史 cnki_import_to_zotero 仍用于兼容既有期刊调用。旧 cnki_batch 的下载与入库默认值保持不变，完整跨库检索按 Skill 流程先精选再下载。

知网入口及语法以实际网页为准。[知网高级检索](https://kns.cnki.net/kns8s/AdvSearch)
