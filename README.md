# 论文强化搜索 · Paper Search Plus

`paper-search-plus` 是一套 Agent Skill 和两套本地 MCP 服务器。它把研究主题转成中国知网专业检索与 Web of Science 核心合集检索，核对题录和摘要、精选候选，并按需下载有权获取的全文和归档到 Zotero。支持只查、限定数据库、只下载和续办。

- [Skill](skills/paper-search-plus/SKILL.md) 定义检索、筛选、证据核验和续办流程。
- [知网 MCP](mcp/cnki/server.py) 提供检索、题录详情、登录、全文下载与 Zotero 工具。
- [WoS MCP](skills/paper-search-plus/scripts/wos_archive.py) 提供多字段检索、RIS 导出、全文核验与两库共享的 Zotero 归档。

## 安装运行环境

准备带桌面会话的电脑、Git 和完整的 Python 3.11 或更新版本。浏览器用于操作已获授权的数据库会话。需要归档时，安装并启动 Zotero 10 桌面端，按其界面完成本地 API 写入授权。

```sh
git clone https://github.com/HYX-2024-1020/paper-search-plus.git
cd paper-search-plus
python -m venv .venv
```

Windows PowerShell

```powershell
& ./.venv/Scripts/python.exe -m pip install -e ./mcp/cnki
& ./.venv/Scripts/python.exe -m playwright install chromium
& ./.venv/Scripts/python.exe -X utf8 scripts/mcp_config.py
```

macOS / Linux

```sh
./.venv/bin/python -m pip install -e ./mcp/cnki
./.venv/bin/python -m playwright install chromium
./.venv/bin/python -X utf8 scripts/mcp_config.py
```

Linux 可能需要按 Playwright 的提示安装系统依赖。MCP 运行时使用仓库中两份入口脚本的绝对路径，移动仓库后重新生成配置。推荐每个数据库配置目录同一时间只交给一个 MCP 宿主使用。

## 接入 Agent

**Antigravity** 用同一个虚拟环境的 Python 执行 `-X utf8 scripts/mcp_config.py --format json`，将生成的 `mcpServers` 条目合并到全局配置 `~/.gemini/config/mcp_config.json`（保留既有服务条目，并可按需在各服务的 `env` 中追加 `PROFILE_DIR`、`WOS_LOGIN_URL` 等环境变量）。将整个 [skills/paper-search-plus](skills/paper-search-plus) 目录复制到 `~/.gemini/config/skills/paper-search-plus/`（或目标工作区的 `.agents/skills/paper-search-plus/`）。重新加载 MCP 后即可直接调用。

**Codex** 将上一步生成的两个 `[mcp_servers.*]` 段合并到用户级 `config.toml`。默认位置为 `~/.codex/config.toml`，设置了 `CODEX_HOME` 时使用该目录。已有同名服务时更新对应段。将整个 [skills/paper-search-plus](skills/paper-search-plus) 目录复制到用户技能目录 `~/.codex/skills/`，也可以放在目标工作区的 `.agents/skills/`。重新启动宿主或开启新会话，调用 `$paper-search-plus`。

**其他 Agent** 用同一个虚拟环境的 Python 执行 `-X utf8 scripts/mcp_config.py --format json`，将生成的 `mcpServers` 条目合并到宿主的 stdio MCP 配置。把整个 Skill 目录安装到宿主的技能目录。只支持 MCP 的客户端也可直接调用两个服务器的工具，工作流说明见 [SKILL.md](skills/paper-search-plus/SKILL.md)。

示例请求：**用论文强化搜索，只查 Web of Science 核心合集，精选 5 篇关于虚拟现实近眼显示的 2022 年以来论文。**

## 更新与同步

合并 PR 后仓库里的 `skills/paper-search-plus/` 不会自动进入宿主技能目录，Agent 因此会继续运行旧版脚本。用幂等同步脚本代替手工复制：

```sh
python -X utf8 scripts/sync_skill.py            # 同步到 ~/.gemini、~/.dsh、~/.codex 下的 skills/paper-search-plus
python -X utf8 scripts/sync_skill.py --check    # 只检查，安装目录落后时返回码 1
python -X utf8 scripts/sync_skill.py --target D:/skills/paper-search-plus --clean
```

脚本按内容哈希增量复制（未变化的文件不重写），写入 `SKILL_BUILD.json` 构建戳（含源提交、时间与逐文件哈希）。安装目录里缺少或对不上构建戳时，`workflow.py` 会在启动时提示「安装目录未同步」。在仓库检出内直接运行属于开发态，不会提示。

## 常驻服务（沙箱 / 隐藏桌面）

知网和 WoS 的人工验证窗口必须出现在交互桌面上。若 CLI 运行在非交互隐藏桌面（如沙箱终端返回 `interactive_desktop: false`），在沙箱里另起的浏览器永远弹不出窗口，还会抢占 `PROFILE_DIR`。让服务常驻在交互桌面：

```sh
python -X utf8 mcp/cnki/server.py --http 8848
python -X utf8 skills/paper-search-plus/scripts/wos_archive.py --http 8849
```

端点写入 `~/.paper-search-plus/resident.json`；`provider.py`、`workflow.py` 检测到后通过 streamable-HTTP 附着同一进程，不再另起子进程。也可用 `PSP_CNKI_HTTP_URL` / `PSP_WOS_HTTP_URL` 直接指定端点。

## 登录与存储

- 知网通过 `cnki_open_login_page` 打开浏览器，由使用者完成机构登录或人工验证。可在 `mcp/cnki/.env`（参考 [模板](mcp/cnki/.env.example)）覆盖持久化浏览器目录、Cookie 文件和下载暂存位置。知网入口的滑块拼图默认自动通过（`CNKI_AUTO_CAPTCHA=1`），通过后通行 Cookie 保存在 `PROFILE_DIR`，后续检索不再触发验证；只有点选文字等自动验证不适用的形态才转人工。
- WoS 默认打开核心合集，使用专用 Chromium 配置。遇到登录跳转时，在弹出的浏览器中用已有权限完成登录。可在 `wos-local` 的 MCP 环境中设置 `WOS_LOGIN_URL`（机构提供的 WoS 登录入口）、`WOS_BROWSER_CHANNEL`（例如 `msedge` 或 `chrome`）和 `WOS_PROFILE_DIR`（浏览器配置目录）。未指定目录时，使用本机应用数据目录或 XDG 状态目录下的 `paper-search-plus/wos-profile`。
- 完整任务默认将已获授权、经过核验的全文保存在工作区对应的 `sources`，在 Zotero 的「我的文库」中归档，并在 `sources` 同级保存检索记录。浏览器登录状态由各自的本地配置目录保存。

## 验证安装

在已配置 Antigravity（`~/.gemini/config/mcp_config.json`）或 Codex（`~/.codex/config.toml`）的环境中，用虚拟环境的 Python 从仓库根目录执行以下两个命令（也可用 `--mcp-config` 显式指定 JSON 或 TOML 配置文件）。把开头的 `python` 换成上述虚拟环境解释器路径，或先激活虚拟环境。这两个检查会启动 MCP 服务并验证工具及参数注册。

```sh
python -X utf8 skills/paper-search-plus/scripts/provider.py cnki check
python -X utf8 skills/paper-search-plus/scripts/provider.py wos check
python -X utf8 scripts/sync_skill.py --check
```

需要按多个方向检索、按数据库来源类别和时间筛选，并输出清单、RIS、全文与 Zotero 专题集合时，使用 [工作流说明](skills/paper-search-plus/references/workflow.md)。它接受 Codex 配置或通用 stdio JSON，并用同一个报告从待办续跑。更新到本版后重新执行安装步骤中的 `pip install -e ./mcp/cnki`，以获得系统凭据库支持。

## 许可

项目以 MIT 许可发布。知网实现基于 wuruiqi 的 [cnki-mcp](https://github.com/wuruiqi/cnki-mcp)，保留了[上游许可证](mcp/cnki/LICENSE)。项目许可见 [LICENSE](LICENSE)。
