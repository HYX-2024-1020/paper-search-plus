"""List providers, check live MCP schemas, or run a registered operation (Python 3.11+)."""
import argparse
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import os
from pathlib import Path
import sys
import tempfile
import tomllib

SKILL = Path(__file__).resolve().parents[1]
INTERACTIVE_WAIT = 30
# 知网验证窗口的人工观察时间：太短会把「人刚开始点」当成「已暂停」。
CNKI_CAPTCHA_WAIT = int(os.environ.get("PSP_CNKI_CAPTCHA_WAIT", "75"))
PROFILE_IN_USE_WAIT = 30
PAUSED = {"verification_required", "search_interrupted_by_verification",
          "institutional_login_pending", "cnki_login_pending", "rate_limited",
          "zotero_authorization_required", "profile_in_use", "non_interactive_desktop"}
# 常驻服务（HTTP 传输）的发现文件：沙箱隐藏桌面里启动的 stdio MCP 无法弹窗，
# 改为附着到用户交互桌面中已经跑着的同一个服务进程。
RESIDENT_FILE = Path(os.environ.get("PSP_RESIDENT_FILE")
                     or Path.home() / ".paper-search-plus" / "resident.json")
_HTTP_ENV = {"cnki-local": "PSP_CNKI_HTTP_URL", "wos-local": "PSP_WOS_HTTP_URL"}


def incomplete_sources(report):
    pending_sources = []
    search = report.get("search", {})
    plans = report.get("plan", {}).get("providers", {})
    for name in sorted(set(search) | set(plans)):
        block = search.get(name, {})
        queries = block.get("queries", {})
        states = {q.get("state") for q in queries.values()}
        detail_states = {q.get("state") for q in block.get("details", {}).values()}
        planned = plans.get(name, {}).get("queries", [])
        recovered = {q.get("fallback_for") for q in planned if queries.get(q["id"], {}).get("state") == "complete"}
        unfinished = any(not q.get("fallback_for") and q["id"] not in recovered
                         and queries.get(q["id"], {}).get("state") != "complete" for q in planned)
        if (block.get("error") or unfinished or states & {"pending", "blocked"}
                or detail_states & {"failed", "pending", "blocked"} or ("failed" in states and "complete" not in states)):
            pending_sources.append(name)
    return pending_sources


def retry_after(result):
    if result.get("status") != "rate_limited" or not result.get("retry_after"):
        return None
    value = str(result["retry_after"])
    try:
        if value.isdecimal():
            return (datetime.now(timezone.utc) + timedelta(seconds=int(value))).isoformat()
        return parsedate_to_datetime(value).astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError):
        return None


def _load_servers(path: Path) -> dict:
    with path.open(encoding="utf-8-sig") as stream:
        if path.suffix.casefold() == ".json":
            return json.load(stream).get("mcpServers", {})
        return tomllib.loads(stream.read()).get("mcp_servers", {})


def server_config(server: str, project: Path | None, config_path: Path | None = None):
    if config_path:
        path = config_path.resolve()
        servers = _load_servers(path)
        if server not in servers:
            raise ValueError(f"MCP service {server} is not configured in {path.name}")
        return servers[server], path.parent
    candidates: list[tuple[Path, Path]] = []
    if project is not None:
        project = project.resolve()
        candidates.extend([
            (project / ".codex/config.toml", project),
            (project / ".mcp.json", project),
        ])
    elif SKILL.parents[1].name == ".agents":
        # A portable installation can still ship its configuration with the project.
        project_root = SKILL.parents[2]
        candidates.extend([
            (project_root / ".codex/config.toml", project_root),
            (project_root / ".mcp.json", project_root),
        ])
    codex_env = os.environ.get("CODEX_HOME")
    if codex_env:
        candidates.append((Path(codex_env).resolve() / "config.toml", Path.cwd()))
    antigravity_root = Path(os.environ.get("ANTIGRAVITY_CONFIG_DIR") or Path.home() / ".gemini" / "config").resolve()
    candidates.append((antigravity_root / "mcp_config.json", Path.cwd()))
    default_codex = (Path.home() / ".codex" / "config.toml").resolve()
    if not codex_env or default_codex != (Path(codex_env).resolve() / "config.toml"):
        candidates.append((default_codex, Path.cwd()))
    for candidate_path, launch_root in candidates:
        if not candidate_path.is_file():
            continue
        config = _load_servers(candidate_path).get(server)
        if config is not None:
            return config, launch_root
    raise ValueError(f"MCP service {server} is not configured in Antigravity or Codex")


def resident_endpoint(server: str) -> dict | None:
    """返回常驻服务端点（HTTP 传输）。存在时优先附着，不再另起 stdio 子进程。"""
    env_name = _HTTP_ENV.get(server)
    if env_name and (url := os.environ.get(env_name, "").strip()):
        return {"url": url, "source": f"env:{env_name}"}
    try:
        data = json.loads(RESIDENT_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    entry = data.get(server) if isinstance(data, dict) else None
    if isinstance(entry, str) and entry.strip():
        return {"url": entry.strip(), "source": str(RESIDENT_FILE)}
    if isinstance(entry, dict) and str(entry.get("url") or "").strip():
        headers = entry.get("headers") if isinstance(entry.get("headers"), dict) else None
        return {"url": str(entry["url"]).strip(), "headers": headers,
                "source": str(RESIDENT_FILE)}
    return None


@asynccontextmanager
async def connect(server, project, config_path=None):
    from mcp import ClientSession, StdioServerParameters

    endpoint = resident_endpoint(server)
    timeout = timedelta(seconds=600)
    if endpoint:
        from mcp.client.streamable_http import streamablehttp_client
        print(f"[{server}] 附着常驻服务 {endpoint['url']}（{endpoint.get('source')}）",
              file=sys.stderr, flush=True)
        entered = False
        try:
            async with streamablehttp_client(endpoint["url"], headers=endpoint.get("headers")) as (read, write, _):
                async with ClientSession(read, write, read_timeout_seconds=timeout) as client:
                    await client.initialize()
                    entered = True
                    yield client
            return
        except Exception as error:  # noqa: BLE001
            if entered:
                raise
            # 常驻服务已退出但登记文件还在：回退到 stdio，别让整条链路卡死。
            print(f"[{server}] 常驻服务不可用（{type(error).__name__}: {error}），回退到 stdio 启动",
                  file=sys.stderr, flush=True)

    from mcp.client.stdio import stdio_client

    config, launch_root = server_config(server, project, config_path)
    if config.get("enabled") is False:
        raise ValueError(f"MCP service {server} is disabled")
    env = {key: os.environ[key] for key in config.get("env_vars", []) if key in os.environ}
    # 透传父进程中的运行期调优环境变量，避免命令行设置的 PSP_PDF_TIMEOUT 等在子进程失效。
    for key, value in os.environ.items():
        if key.startswith(("WOS_", "CNKI_")):
            env.setdefault(key, value)
    env.update(config.get("env", {}))
    for key, value in os.environ.items():
        if key.startswith(("PSP_", "UNPAYWALL_")):
            env[key] = value
    params = StdioServerParameters(command=config["command"], args=config.get("args", []),
                                   env=env, cwd=str(launch_root / config.get("cwd", ".")))
    timeout = timedelta(seconds=config.get("tool_timeout_sec", 600))
    async with stdio_client(params) as streams, ClientSession(*streams, read_timeout_seconds=timeout) as client:
        await client.initialize()
        yield client


async def call(client, spec, data):
    if not isinstance(data, dict) or set(data) - set(spec["parameters"]):
        raise ValueError("Expected a JSON object with registered operation parameters")
    result = await client.call_tool(spec["tool"], data)
    if result.isError:
        raise RuntimeError(str(result.content))
    if len(result.content) == 1 and result.content[0].type == "text":
        try:
            return json.loads(result.content[0].text)
        except json.JSONDecodeError:
            return result.content[0].text
    return [item.model_dump(mode="json") for item in result.content]


async def invoke(client, operations, action, payload):
    from mcp.shared.exceptions import McpError

    try:
        result = await call(client, operations[action], payload)
        if isinstance(result, dict) and result.get("status") == "profile_in_use":
            # 宿主 MCP 完成登录后仍会占用浏览器配置约 20 秒；这里自动退避重试，
            # 免得工作流因一次锁冲突整段退回 pending。
            deadline = asyncio.get_running_loop().time() + PROFILE_IN_USE_WAIT
            while asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(5)
                result = await call(client, operations[action], payload)
                if not (isinstance(result, dict) and result.get("status") == "profile_in_use"):
                    break
        if isinstance(result, dict):
            return result
    except (McpError, RuntimeError, OSError, TimeoutError) as error:
        return {"status": "tool_error", "message": str(error)}
    return {"status": "unexpected_tool_response"}


async def wait_for_cnki_verification(result, call_cnki):
    """Keep this CLI client and its browser alive for one manual interaction."""
    if (not result.get("verification_window_opened")
            or result.get("already_paused")
            or result.get("verification_waited")):
        return False
    print("知网等待原窗口人工验证。再次跳回验证页会停止。", file=sys.stderr, flush=True)
    for _ in range(CNKI_CAPTCHA_WAIT):
        await asyncio.sleep(1)
        state = await call_cnki("resume_after_verification", {"continue_once": True})
        if state.get("status") == "resumed":
            return True
        if state.get("status") not in {"verification_required", "verification_page_closed"}:
            break
    return False


async def finish_cnki_login(action, payload, result, call_cnki):
    if result.get("status") != "login_required":
        return result
    login = await call_cnki("login", {"wait_seconds": INTERACTIVE_WAIT})
    if login.get("status") == "verification_required":
        return login
    if login.get("session_detected"):
        result = await call_cnki(action, payload)
        if result.get("status") != "login_required":
            return result
    return {"status": "cnki_login_pending", "login": login}


async def dispatch(args, provider):
    async with connect(provider["server"], args.project, args.mcp_config) as client:
        operations = provider["operations"]
        if args.action == "check":
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            for spec in operations.values():
                tool = tools[spec["tool"]]
                missing = set(spec["parameters"]) - set(tool.inputSchema["properties"])
                if missing:
                    raise ValueError(f"{tool.name} lacks parameters {sorted(missing)}")
            return {"server": provider["server"], "verified_operations": list(operations)}
        spec = operations[args.action]
        data = json.loads(args.input.read_text(encoding="utf-8-sig") if args.input else sys.stdin.read())
        return await call(client, spec, data)


def write_report(path: Path, data: dict) -> dict:
    if not path.is_absolute() or path.name != "search-report.json":
        raise ValueError("Report requires an absolute search-report.json path")
    if not isinstance(data, dict) or not isinstance(data.get("topic"), str) or not data["topic"].strip():
        raise ValueError("Report requires a nonempty topic")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        except BaseException:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return {"status": "saved", "report": str(path)}



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", nargs="?", help="omit to list providers")
    parser.add_argument("action", nargs="?", default="check", help="check, search, download, archive")
    configuration = parser.add_mutually_exclusive_group()
    configuration.add_argument("--project", type=Path, help="Optional project configuration override")
    configuration.add_argument("--mcp-config", type=Path, help="Explicit stdio MCP JSON or TOML configuration")
    parser.add_argument("--input", type=Path, help="JSON parameters file; default: stdin")
    parser.add_argument("--report", type=Path, help="Absolute search-report.json path for checkpoint")
    args = parser.parse_args()
    providers = json.loads((SKILL / "providers.json").read_text(encoding="utf8"))
    if args.provider == "checkpoint":
        if not args.report or args.action != "check":
            parser.error("Use checkpoint --report <absolute search-report.json> [--input <snapshot>]")
        data = json.loads(args.input.read_text(encoding="utf-8-sig") if args.input else sys.stdin.read())
        result = write_report(args.report, data)
    elif args.provider:
        provider = providers.get(args.provider)
        if not provider or provider["status"] != "connected":
            parser.error(f"Provider not connected: {args.provider}")
        if args.action != "check" and args.action not in provider["operations"]:
            parser.error(f"Unsupported operation: {args.action}")
        result = asyncio.run(dispatch(args, provider))
    else:
        result = {key: value["status"] for key, value in providers.items()}
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
