"""MCP Server 冒烟测试：用 stdio 客户端把工具全跑一遍。

前置：用 mcp_server/.venv 里的 python 运行
    .venv\\Scripts\\python.exe tests\\mcp_smoke.py
成功打印 MCP OK，失败打印 MCP FAIL 并以非 0 退出。
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

REPO = Path(__file__).resolve().parents[1]
MCP_ROOT = REPO / "mcp_server"
BRIDGE_PORT = 8799
FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'ok' if ok else 'FAIL'}] {name} {detail}")
    if not ok:
        FAILURES.append(f"{name}: {detail}")


def text_of(result) -> str:
    return "".join(
        getattr(item, "text", "") for item in (getattr(result, "content", None) or [])
    )


def is_error(result) -> bool:
    return bool(getattr(result, "isError", getattr(result, "is_error", False)))


def start_fake_bridge() -> subprocess.Popen:
    process = subprocess.Popen(
        [sys.executable, str(REPO / "tests" / "fake_bridge.py"), "--port", str(BRIDGE_PORT)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    deadline = time.time() + 15
    while time.time() < deadline:
        line = process.stdout.readline()
        if "READY" in line:
            return process
        if process.poll() is not None:
            rest = (line or "") + (process.stdout.read() or "")
            raise RuntimeError(
                f"假桥接启动失败（退出码 {process.returncode}，端口 {BRIDGE_PORT}）：{rest.strip()[:400]}"
            )
    raise RuntimeError("假桥接 15 秒内没有就绪")


async def run_client() -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(MCP_ROOT)
    env["PYTHONUNBUFFERED"] = "1"
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "blender_mcp_bridge_mcp.server",
            "--bridge-port",
            str(BRIDGE_PORT),
            "--no-web",
        ],
        env=env,
    )
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            tools = await session.list_tools()
            names = {tool.name for tool in tools.tools}
            expected = {
                "bridge_status",
                "scene_sync",
                "list_objects",
                "get_object",
                "get_viewport_snapshot",
                "get_pause_state",
                "get_human_instructions",
                "open_blender",
                "create_primitive",
                "delete_object",
                "set_material_color",
                "add_modifier",
                "set_modifier_param",
                "save_blend",
                "export_glb",
            }
            check("tools_listed", expected <= names, f"missing={sorted(expected - names)}")

            status = await session.call_tool("bridge_status", {})
            status_text = text_of(status)
            check("bridge_status", '"connected": true' in status_text.replace("True", "true"),
                  status_text[:120].replace("\n", " "))

            sync = await session.call_tool("scene_sync", {})
            check("scene_sync", '"object_count": 2' in text_of(sync), text_of(sync)[:80])

            objects = await session.call_tool("list_objects", {"limit": 10})
            check("list_objects", '"Cube"' in text_of(objects), text_of(objects)[:80])

            obj = await session.call_tool("get_object", {"name": "Cube"})
            check("get_object", '"type": "MESH"' in text_of(obj), text_of(obj)[:80])

            missing = await session.call_tool("get_object", {"name": "Nope"})
            check("get_object_error", is_error(missing) and "NOT_FOUND" in text_of(missing),
                  text_of(missing)[:120])

            snapshot = await session.call_tool("get_viewport_snapshot", {"width": 320, "height": 240})
            kinds = [getattr(item, "type", "?") for item in (snapshot.content or [])]
            check("get_viewport_snapshot", "image" in kinds, f"content={kinds}")

            pause = await session.call_tool("get_pause_state", {})
            check("get_pause_state", '"phase": "RUNNING"' in text_of(pause), text_of(pause)[:100])

            instructions = await session.call_tool("get_human_instructions", {})
            check("get_human_instructions", '"count": 0' in text_of(instructions), text_of(instructions)[:80])


def main() -> int:
    process = start_fake_bridge()
    try:
        asyncio.run(run_client())
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()

    print(json.dumps({"failures": FAILURES}, ensure_ascii=False))
    print("MCP OK" if not FAILURES else "MCP FAIL")
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    sys.exit(main())
