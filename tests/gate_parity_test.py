"""相位馈值回归：新起的 server 首次调 bridge_status，gate.phase 必须等于插件端相位。

抓的是另一类「看着对、其实错」的 bug：
bridge_status 早先只读本进程缓存里的 GATE，不把刚从 Blender 拿到的相位喂进去，
于是新进程第一次调用会报 gate.phase=IDLE，而 Blender 端明明已经 PAUSED——
恰恰是「以 bridge_status 为准」这条验收方式最容易踩的地方。

断言卡结构与小写相位字符串，不卡时间戳、不卡计数。
    .venv\\Scripts\\python.exe tests\\gate_parity_test.py
成功打印 GATE OK，失败以非 0 退出。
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
DEFAULT_BRIDGE_PORT = 8793
BRIDGE_PORT = DEFAULT_BRIDGE_PORT
ADDON_PHASE = "PAUSED"
FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'ok' if ok else 'FAIL'}] {name} {detail}")
    if not ok:
        FAILURES.append(f"{name}: {detail}")


def port_from_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        raise SystemExit(f"{name}={raw!r} 不是端口号") from None


def find_free_port(preferred: int, span: int = 20) -> int:
    """先试默认端口，被占用就在后面顺延 span 个。"""
    for candidate in range(preferred, preferred + span):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(("127.0.0.1", candidate))
            except OSError:
                continue
            return candidate
    raise RuntimeError(f"{preferred}..{preferred + span - 1} 全被占用，可用环境变量指定端口")


def start_fake_bridge(port: int, phase: str) -> subprocess.Popen:
    process = subprocess.Popen(
        [sys.executable, str(REPO / "tests" / "fake_bridge.py"),
         "--port", str(port), "--phase", phase],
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
            raise RuntimeError(f"假桥接启动失败（退出码 {process.returncode}）：{rest.strip()[:400]}")
    raise RuntimeError("假桥接 15 秒内没有就绪")


def text_of(result) -> str:
    return "".join(
        getattr(item, "text", "") for item in (getattr(result, "content", None) or [])
    )


async def run() -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(MCP_ROOT)
    env["PYTHONUNBUFFERED"] = "1"
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "blender_mcp_bridge_mcp.server",
              "--bridge-port", str(BRIDGE_PORT), "--no-web"],
        env=env,
    )
    # stdio 客户端的 stdin 必须一直开着：手工 subprocess 起 server 时若 stdin 立刻 EOF，
    # 进程会握手完就退出，端口上短暂有过 banner，实际没人听。
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            # 关键：这是本进程对 bridge_status 的第一次调用，前面不许有任何 get_pause_state
            status = await session.call_tool("bridge_status", {})
            text = text_of(status)
            if getattr(status, "isError", False):
                check("bridge_status_callable", False, text[:200])
                return
            payload = json.loads(text)

            addon = payload.get("addon") or {}
            gate = payload.get("gate") or {}

            check("bridge_connected", bool(payload.get("connected")), f"connected={payload.get('connected')}")
            check("addon_reports_phase", addon.get("status") == ADDON_PHASE,
                  f"addon.status={addon.get('status')} 期望 {ADDON_PHASE}")
            check("gate_block_present", "phase" in gate, json.dumps(gate, ensure_ascii=False))
            check("gate_phase_matches_addon", gate.get("phase") == addon.get("status"),
                  f"gate.phase={gate.get('phase')} addon.status={addon.get('status')}")
            check("gate_phase_not_stale_idle", gate.get("phase") != "IDLE",
                  f"gate.phase={gate.get('phase')}（新进程初始值没被喂值）")


def main() -> int:
    global BRIDGE_PORT
    preferred = port_from_env("BLMCP_TEST_BRIDGE_PORT", DEFAULT_BRIDGE_PORT)
    BRIDGE_PORT = find_free_port(preferred)
    if BRIDGE_PORT != preferred:
        print(f"  [note] 端口 {preferred} 被占用，桥接顺延到 {BRIDGE_PORT}")

    process = start_fake_bridge(BRIDGE_PORT, ADDON_PHASE)
    try:
        asyncio.run(run())
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()

    print(json.dumps({"failures": FAILURES}, ensure_ascii=False))
    print("GATE OK" if not FAILURES else "GATE FAIL")
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    sys.exit(main())
