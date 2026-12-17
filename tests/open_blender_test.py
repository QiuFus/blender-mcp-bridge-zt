"""open_blender 的两条不需要真 Blender 的分支：复用已有桥接、端口被别的程序占着。

真机启动那条由 `tests/e2e_phase4.py` 负责（会弹出 Blender 窗口，不进 check.ps1）。

    .venv\\Scripts\\python.exe tests/open_blender_test.py
成功打印 OPEN OK，失败非 0 退出。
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
DEFAULT_PORT = 8796
PORT = DEFAULT_PORT
FAILURES: list[str] = []

sys.path.insert(0, str(MCP_ROOT))


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'ok' if ok else 'FAIL'}] {name}{'' if ok else ' ' + detail}")
    if not ok:
        FAILURES.append(f"{name}: {detail}")


def find_free_port(preferred: int, span: int = 20) -> int:
    for candidate in range(preferred, preferred + span):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(("127.0.0.1", candidate))
            except OSError:
                continue
            return candidate
    raise RuntimeError(f"{preferred}..{preferred + span - 1} 全被占用")


def text_of(result) -> str:
    return "".join(getattr(item, "text", "") for item in (getattr(result, "content", None) or []))


def is_error(result) -> bool:
    return bool(getattr(result, "isError", getattr(result, "is_error", False)))


def server_params() -> StdioServerParameters:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(MCP_ROOT)
    env["PYTHONUNBUFFERED"] = "1"
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "blender_mcp_bridge_mcp.server", "--bridge-port", str(PORT), "--no-web"],
        env=env,
    )


def check_detection() -> None:
    """探测不依赖 PATH：本机 Blender 在 Tools\\Blender-* 下，必须能定位到。"""
    from blender_mcp_bridge_mcp.launcher import detect_blender

    candidates = detect_blender()
    check("detect_blender", bool(candidates), "一个候选都没有（BLENDER_EXE 没设、Tools 里也没有）")
    if candidates:
        first = candidates[0]["path"]
        check("detect_blender_path_exists",
              os.path.isfile(first) and Path(first).name.lower().startswith("blender"),
              f"{first}（来源：{candidates[0]['source']}）")


class SilentListener:
    """能建立 TCP 连接但永远不说 hello 的端口：模拟「端口被别的程序占了」。"""

    def __init__(self, port: int) -> None:
        self.port = port
        self.server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        # 上一个用例刚释放端口时 Windows 会有一小段占用窗口，重试几次就好
        last_error: Exception | None = None
        for _ in range(10):
            try:
                self.server = await asyncio.start_server(self._handle, "127.0.0.1", self.port)
                return
            except OSError as exc:
                last_error = exc
                await asyncio.sleep(0.5)
        raise RuntimeError(f"{self.port} 起不来：{last_error}")

    async def _handle(self, reader, writer) -> None:
        try:
            await asyncio.sleep(30)  # 故意不回任何东西
        finally:
            try:
                writer.close()
            except OSError:
                pass

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()


async def call_open_blender() -> tuple[bool, str]:
    async with stdio_client(server_params()) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            result = await session.call_tool("open_blender", {"timeout": 5})
            return is_error(result), text_of(result)


def start_fake_bridge(port: int) -> subprocess.Popen:
    process = subprocess.Popen(
        [sys.executable, str(REPO / "tests" / "fake_bridge.py"),
         "--port", str(port), "--port-span", "1"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
    )
    deadline = time.time() + 15
    while time.time() < deadline:
        line = process.stdout.readline()
        if "READY" in line:
            return process
        if process.poll() is not None:
            raise RuntimeError(f"假桥接没起来：{(line or '').strip()[:200]}")
    raise RuntimeError("假桥接 15 秒内没就绪")


async def main() -> int:
    global PORT
    preferred = int(os.environ.get("BLMCP_TEST_OPEN_PORT") or DEFAULT_PORT)
    PORT = find_free_port(preferred)
    if PORT != preferred:
        print(f"  [note] 端口 {preferred} 被占用，顺延到 {PORT}")

    check_detection()

    # ① 端口上已经有桥接：必须复用，且不重复开 Blender
    process = start_fake_bridge(PORT)
    try:
        is_err, text = await call_open_blender()
        payload = {} if is_err else json.loads(text)
        check("reuse_existing_bridge",
              not is_err and payload.get("reused") is True and payload.get("launched") is False,
              text[:200])
        check("reuse_reports_addon_version", bool(payload.get("addon_version")),
              f"addon_version={payload.get('addon_version')}")
        check("reuse_mentions_existing",
              "复用现有实例" in (payload.get("note") or ""), payload.get("note") or "")
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()

    # ② 端口被非桥接程序占着：必须明确报错，不能硬拉 Blender 白等 90 秒
    listener = SilentListener(PORT)
    await listener.start()
    try:
        started = time.monotonic()
        is_err, text = await call_open_blender()
        elapsed = time.monotonic() - started
        check("port_occupied_by_other",
              is_err and "不是 Blender 桥接" in text,
              text[:200])
        check("port_occupied_fails_fast", elapsed < 20, f"耗时 {elapsed:.1f} 秒")
    finally:
        await listener.stop()

    print(json.dumps({"failures": FAILURES}, ensure_ascii=False))
    print("OPEN OK" if not FAILURES else "OPEN FAIL")
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
