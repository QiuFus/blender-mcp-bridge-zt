"""暂停门控冒烟：不开 Blender，对着假桥接验证 MCP Server 侧的暂停语义。

覆盖：
  - 工具的注册面（结构化写 + execute_blender_code）
  - execute_blender_code 默认关闭（EXECUTE_CODE_DISABLED），与结构化写分开开关
  - PAUSE_REQUESTED 与 PAUSED 都拦写（AI_PAUSED），两者在 get_pause_state 里可区分
  - 暂停期间读操作照旧放行
  - 恢复后要求先 scene_sync（NEED_SCENE_SYNC），同步完才能继续写
  - 写失败时附加字段（applied / rolled_back / atomic / scene）能穿到客户端

用法：mcp_server/.venv/Scripts/python.exe tests/mcp_pause_smoke.py
成功打印 PAUSE OK，失败打印 PAUSE FAIL。
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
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


def set_phase(phase: str, inflight: int = 0) -> dict:
    """直接跟假桥接摆相位（测试专用）。"""
    sock = socket.create_connection(("127.0.0.1", BRIDGE_PORT), timeout=10)
    try:
        stream = sock.makefile("rwb")
        payload = {"id": 1, "op": "_test_set_phase", "params": {"phase": phase, "inflight": inflight}}
        stream.write(json.dumps(payload).encode("utf-8") + b"\n")
        stream.flush()
        line = stream.readline()
        return json.loads(line.decode("utf-8")).get("result") or {}
    finally:
        sock.close()


def server_params(*extra: str) -> StdioServerParameters:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(MCP_ROOT)
    env["PYTHONUNBUFFERED"] = "1"
    return StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "blender_mcp_bridge_mcp.server",
            "--bridge-port",
            str(BRIDGE_PORT),
            "--no-web",
            *extra,
        ],
        env=env,
    )


async def phase_checks(session: ClientSession) -> None:
    """默认开关（没给 --allow-execute-code）下的全部语义。"""
    tools = await session.list_tools()
    names = {tool.name for tool in tools.tools}
    expected = {"set_object_transform", "execute_blender_code"}
    check("write_tools_listed", expected <= names, f"missing={sorted(expected - names)}")

    status = await session.call_tool("bridge_status", {})
    check("execute_code_off_by_default", '"allow_execute_code": false' in text_of(status),
          text_of(status)[:160].replace("\n", " "))

    # 开关关着的时候，连相位都不用问，直接拒
    disabled = await session.call_tool("execute_blender_code", {"code": "1 + 1"})
    check("execute_code_disabled",
          is_error(disabled) and "EXECUTE_CODE_DISABLED" in text_of(disabled),
          text_of(disabled)[:120])

    # RUNNING：结构化写放行
    set_phase("RUNNING")
    ok_write = await session.call_tool("set_object_transform",
                                       {"name": "Cube", "location": [1, 2, 3]})
    check("write_allowed_when_running",
          not is_error(ok_write) and '"applied": true' in text_of(ok_write),
          text_of(ok_write)[:120].replace("\n", " "))

    # PAUSE_REQUESTED：写被拒，读放行，相位可分辨
    set_phase("PAUSE_REQUESTED", inflight=1)
    requested = await session.call_tool("get_pause_state", {})
    requested_text = text_of(requested)
    check("phase_pause_requested_visible",
          '"phase": "PAUSE_REQUESTED"' in requested_text, requested_text[:120].replace("\n", " "))

    blocked = await session.call_tool("set_object_transform", {"name": "Cube", "location": [9, 9, 9]})
    check("write_blocked_when_pause_requested",
          is_error(blocked) and "AI_PAUSED" in text_of(blocked), text_of(blocked)[:120])

    read_ok = await session.call_tool("list_objects", {"limit": 5})
    check("read_allowed_when_pause_requested",
          not is_error(read_ok) and '"Cube"' in text_of(read_ok), text_of(read_ok)[:80])

    # PAUSED：同样拦写，且与 PAUSE_REQUESTED 能区分
    set_phase("PAUSED")
    paused = await session.call_tool("get_pause_state", {})
    paused_text = text_of(paused)
    check("phase_paused_visible",
          '"phase": "PAUSED"' in paused_text and '"inflight": 0' in paused_text,
          paused_text[:140].replace("\n", " "))

    blocked2 = await session.call_tool("set_object_transform", {"name": "Cube", "scale": [2, 2, 2]})
    check("write_blocked_when_paused",
          is_error(blocked2) and "AI_PAUSED" in text_of(blocked2), text_of(blocked2)[:120])

    # 恢复：先要 scene_sync，之后才放行
    set_phase("RUNNING")
    needs_sync = await session.call_tool("set_object_transform", {"name": "Cube", "location": [4, 4, 4]})
    check("write_needs_scene_sync_after_resume",
          is_error(needs_sync) and "NEED_SCENE_SYNC" in text_of(needs_sync),
          text_of(needs_sync)[:140])

    sync = await session.call_tool("scene_sync", {})
    check("scene_sync_after_resume", not is_error(sync) and '"object_count": 2' in text_of(sync),
          text_of(sync)[:80])

    after_sync = await session.call_tool("set_object_transform", {"name": "Cube", "location": [5, 5, 5]})
    check("write_allowed_after_scene_sync",
          not is_error(after_sync) and '"applied": true' in text_of(after_sync),
          text_of(after_sync)[:120].replace("\n", " "))


async def execute_code_checks(session: ClientSession) -> None:
    """打开 --allow-execute-code 之后的行为。"""
    set_phase("RUNNING")
    await session.call_tool("scene_sync", {})

    status = await session.call_tool("bridge_status", {})
    check("execute_code_flag_on", '"allow_execute_code": true' in text_of(status),
          text_of(status)[:120].replace("\n", " "))

    good = await session.call_tool("execute_blender_code", {"code": "result = 1 + 1"})
    check("execute_code_ok", not is_error(good) and '"applied": true' in text_of(good),
          text_of(good)[:120].replace("\n", " "))

    bad = await session.call_tool("execute_blender_code", {"code": "raise RuntimeError('x')"})
    bad_text = text_of(bad)
    check("execute_code_failure_surfaces_atomicity",
          is_error(bad) and "EXECUTE_FAILED" in bad_text and "rolled_back" in bad_text
          and "atomic" in bad_text,
          bad_text[:200].replace("\n", " "))

    set_phase("PAUSED")
    blocked = await session.call_tool("execute_blender_code", {"code": "1 + 1"})
    check("execute_code_blocked_when_paused",
          is_error(blocked) and "AI_PAUSED" in text_of(blocked), text_of(blocked)[:120])
    set_phase("RUNNING")


async def run_all() -> None:
    async with stdio_client(server_params()) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            await phase_checks(session)

    async with stdio_client(server_params("--allow-execute-code")) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            await execute_code_checks(session)


def main() -> int:
    process = start_fake_bridge()
    try:
        asyncio.run(run_all())
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
    print(json.dumps({"failures": FAILURES}, ensure_ascii=False))
    print("PAUSE OK" if not FAILURES else "PAUSE FAIL")
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    sys.exit(main())
