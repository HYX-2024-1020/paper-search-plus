"""List providers, check live MCP schemas, or run a registered operation (Python 3.11+)."""
import argparse
import asyncio
from datetime import timedelta
import json
import os
from pathlib import Path
import sys
import tempfile
import tomllib

SKILL = Path(__file__).resolve().parents[1]


def server_config(server: str, project: Path | None):
    codex_root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
    candidates = [(codex_root / "config.toml", Path.cwd())]
    if project is not None:
        project = project.resolve()
        candidates.insert(0, (project / ".codex/config.toml", project))
    elif SKILL.parents[1].name == ".agents":
        # A portable installation can still ship its configuration with the project.
        project_root = SKILL.parents[2]
        candidates.append((project_root / ".codex/config.toml", project_root))
    for config_path, launch_root in candidates:
        if not config_path.is_file():
            continue
        with config_path.open(encoding="utf-8-sig") as stream:
            settings = tomllib.loads(stream.read())
        config = settings.get("mcp_servers", {}).get(server)
        if config is not None:
            return config, launch_root
    raise ValueError(f"MCP service {server} is not configured in Codex")


async def dispatch(args, provider):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    config, launch_root = server_config(provider["server"], args.project)
    if config.get("enabled") is False:
        raise ValueError(f"MCP service {provider['server']} is disabled")
    env = {key: os.environ[key] for key in config.get("env_vars", []) if key in os.environ}
    env.update(config.get("env", {}))
    params = StdioServerParameters(command=config["command"], args=config.get("args", []),
                                   env=env, cwd=str(launch_root / config.get("cwd", ".")))
    timeout = timedelta(seconds=config.get("tool_timeout_sec", 300))
    async with stdio_client(params) as streams, ClientSession(*streams, read_timeout_seconds=timeout) as client:
        await client.initialize()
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
    parser.add_argument("--project", type=Path, help="Optional project configuration override")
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
