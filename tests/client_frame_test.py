"""大帧回归：BridgeClient 这条真实路径能不能收到超过 64 KiB 的帧。

背景：asyncio.open_connection 默认 limit=64KiB，一帧 JPEG 经 base64 后单行约 179KB，
readline() 会抛 ValueError 把读循环打死，而 subscribed 仍是 True —— 症状是「订阅成功但零帧」。
裸 socket 用例走不到这条路，所以单独压一条。

用法：mcp_server/.venv/Scripts/python.exe tests/client_frame_test.py
成功打印 FRAME OK，失败打印 FRAME FAIL 并以非 0 退出。
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
MCP_ROOT = REPO / "mcp_server"
sys.path.insert(0, str(MCP_ROOT))

from blender_mcp_bridge_mcp.client import BridgeClient  # noqa: E402

PORT = 8801
FRAME_BYTES = 200_000
LINE_LIMIT = 64 * 1024
FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'ok' if ok else 'FAIL'}] {name} {detail}")
    if not ok:
        FAILURES.append(f"{name}: {detail}")


def start_fake_bridge() -> subprocess.Popen:
    process = subprocess.Popen(
        [sys.executable, str(REPO / "tests" / "fake_bridge.py"),
         "--port", str(PORT), "--frame-bytes", str(FRAME_BYTES)],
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
                f"假桥接启动失败（退出码 {process.returncode}，端口 {PORT}）：{rest.strip()[:400]}"
            )
    raise RuntimeError("假桥接 15 秒内没有就绪")


async def raw_limit_probe(limit: int) -> str:
    """用指定的 StreamReader 上限读同一路数据，看会不会被大行打死。"""
    reader, writer = await asyncio.open_connection("127.0.0.1", PORT, limit=limit)
    try:
        payload = {"id": 1, "op": "subscribe", "params": {"fps": 20, "width": 640, "height": 480}}
        writer.write(json.dumps(payload).encode("utf-8") + b"\n")
        await writer.drain()
        deadline = time.time() + 10
        while time.time() < deadline:
            line = await asyncio.wait_for(reader.readline(), timeout=5)
            if not line:
                return "closed"
            if len(line) > LINE_LIMIT:
                return "ok"
    except ValueError as exc:
        return f"raises:{type(exc).__name__}"
    except asyncio.TimeoutError:
        return "timeout"
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except (OSError, RuntimeError):
            pass
    return "no-big-line"


async def run_checks() -> None:
    client = BridgeClient("127.0.0.1", PORT, request_timeout=15)
    try:
        await client.connect()
        await client.subscribe(fps=10, width=640, height=480)

        deadline = time.time() + 20
        while client.frame_count < 1 and time.time() < deadline:
            await asyncio.sleep(0.1)

        frame = client.last_frame or {}
        image = frame.get("image") or ""
        check("frame_received", client.frame_count >= 1,
              f"frames={client.frame_count} subscribed={client.subscribed}")
        check("frame_over_64k", len(image) > LINE_LIMIT,
              f"b64_chars={len(image)} 阈值={LINE_LIMIT}")

        # 收完大帧后读循环还得活着：再发一次普通请求
        pause = await client.request("get_pause_state", {}, timeout=10)
        check("read_loop_alive", isinstance(pause, dict) and "status" in pause,
              str(pause)[:80])
    finally:
        await client.close()

    small = await raw_limit_probe(LINE_LIMIT)
    check("sensitivity_small_limit_raises", small.startswith("raises"), small)
    large = await raw_limit_probe(16 * 1024 * 1024)
    check("sensitivity_large_limit_ok", large == "ok", large)


def main() -> int:
    process = start_fake_bridge()
    try:
        asyncio.run(run_checks())
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()

    print(json.dumps({"failures": FAILURES}, ensure_ascii=False))
    print("FRAME OK" if not FAILURES else "FRAME FAIL")
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    env = os.environ.get("PYTHONPATH", "")
    sys.exit(main())
