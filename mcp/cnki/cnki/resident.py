"""Record a running HTTP MCP endpoint so a sandboxed CLI can attach to it.

知网/WoS 的验证窗口必须出现在用户的交互桌面上。沙箱或隐藏桌面里另起一个
stdio MCP 子进程时，它启动的浏览器窗口永远弹不出来（`non_interactive_desktop`），
还会抢占 `PROFILE_DIR` 导致 `profile_in_use`。

这里让两个服务都能以常驻 HTTP 模式运行，并把端点写进
`~/.paper-search-plus/resident.json`；`provider.py` / `workflow.py` 检测到该文件就
直接附着同一进程，从根本上避开「沙箱弹不出窗」和「配置目录被占用」。
"""

import json
import os
from pathlib import Path
import tempfile
import time


def registry_path() -> Path:
    override = os.environ.get("PSP_RESIDENT_FILE")
    return Path(override) if override else Path.home() / ".paper-search-plus" / "resident.json"


def read_endpoints() -> dict:
    try:
        data = json.loads(registry_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_endpoint(server: str, url: str, headers: dict | None = None) -> Path:
    path = registry_path()
    data = read_endpoints()
    entry = {"url": url, "pid": os.getpid(), "updated_at": int(time.time())}
    if headers:
        entry["headers"] = headers
    data[server] = entry
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        temporary = Path(handle.name)
    os.replace(temporary, path)
    return path


def clear_endpoint(server: str) -> None:
    path = registry_path()
    data = read_endpoints()
    if server in data:
        data.pop(server, None)
        try:
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass


def run_http(mcp, server: str, port: int, host: str = "127.0.0.1") -> None:
    """以 streamable-HTTP 方式常驻运行，并把端点登记到 resident.json。"""
    mcp.settings.host = host
    mcp.settings.port = int(port)
    mcp.settings.streamable_http_path = "/mcp"
    url = f"http://{host}:{int(port)}/mcp"
    path = write_endpoint(server, url)
    print(f"{server} 常驻服务已启动：{url}（端点写入 {path}）", flush=True)
    try:
        mcp.run(transport="streamable-http")
    finally:
        clear_endpoint(server)
