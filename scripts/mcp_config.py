"""Print the stdio configuration for the repository's two MCP servers."""

import argparse
import json
from pathlib import Path
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--format", choices=("codex", "json"), default="codex")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    entrypoints = {
        "cnki-local": root / "mcp/cnki/server.py",
        "wos-local": root / "skills/paper-search-plus/scripts/wos_archive.py",
    }
    # Resolving a virtualenv symlink on Unix would select the base interpreter.
    python = Path(sys.executable).absolute().as_posix()
    servers = {
        name: {"command": python, "args": ["-X", "utf8", entrypoint.as_posix()]}
        for name, entrypoint in entrypoints.items()
    }
    if args.format == "json":
        print(json.dumps({"mcpServers": servers}, ensure_ascii=False, indent=2))
        return
    for name, server in servers.items():
        print(f"[mcp_servers.{name}]")
        for key, value in server.items():
            print(f"{key} = {json.dumps(value, ensure_ascii=False)}")
        print("tool_timeout_sec = 600")
        print()


if __name__ == "__main__":
    main()
