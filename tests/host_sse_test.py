"""宿主页面 SSE 结构回归：真 server + 假桥接，不需要 Blender。

抓的是一类「自检全绿、页面却是黑的」bug：
服务端把帧推到 /events 时，如果把 image 平铺在顶层而不是嵌在 frame 里，
页面 showFrame() 读 payload.frame.image 直接 return，浏览器永远停在「还没有帧」，
而 /state 里 frames_published 还在涨、clients=1，看着一切正常。

断言只卡结构，不卡帧数、不卡字节大小——数字随分辨率和机器波动，结构不该波动。
    .venv\\Scripts\\python.exe tests\\host_sse_test.py
成功打印 HOST SSE OK，失败以非 0 退出。
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

REPO = Path(__file__).resolve().parents[1]
MCP_ROOT = REPO / "mcp_server"
BRIDGE_PORT = 8796
WEB_PORT = 8795
FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'ok' if ok else 'FAIL'}] {name} {detail}")
    if not ok:
        FAILURES.append(f"{name}: {detail}")


def start_fake_bridge(port: int) -> subprocess.Popen:
    process = subprocess.Popen(
        [sys.executable, str(REPO / "tests" / "fake_bridge.py"), "--port", str(port)],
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


def wait_web(port: int, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/state", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:  # noqa: BLE001 - 端口还没起来就是连接失败
            time.sleep(0.2)
    return False


def read_events(port: int, seconds: float = 4.0) -> list[dict]:
    """订阅 /events，收集 seconds 秒内的 data 消息（解不出来的行直接算失败证据）。"""
    url = f"http://127.0.0.1:{port}/events"
    request = urllib.request.Request(url, headers={"Accept": "text/event-stream"})
    payloads: list[dict] = []
    broken: list[str] = []
    started = time.time()
    resp = urllib.request.urlopen(request, timeout=seconds + 15)
    try:
        while time.time() - started < seconds:
            line = resp.readline()
            if not line:
                break
            line = line.strip()
            if not line.startswith(b"data: "):
                continue
            raw = line[6:].decode("utf-8", "replace")
            try:
                payloads.append(json.loads(raw))
            except ValueError:
                broken.append(raw[:120])
    finally:
        resp.close()
    if broken:
        check("events_json_parse", False, broken[0])
    return payloads


async def run() -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(MCP_ROOT)
    env["PYTHONUNBUFFERED"] = "1"
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m", "blender_mcp_bridge_mcp.server",
            "--bridge-port", str(BRIDGE_PORT),
            "--web-port", str(WEB_PORT),
            "--fps", "5",
            "--width", "320",
            "--height", "240",
        ],
        env=env,
    )
    # 注意：stdio 客户端必须把 stdin 一直开着。手工 subprocess 起 server 时如果把 stdin
    # 立刻关掉（EOF），进程握手后立刻退出，端口看着有过 banner 其实已经没人听了。
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            check("host_web_up", await asyncio.to_thread(wait_web, WEB_PORT),
                  f"http://127.0.0.1:{WEB_PORT}/state")
            payloads = await asyncio.to_thread(read_events, WEB_PORT, 4.0)

    frames = [p for p in payloads if p.get("type") == "frame"]
    check("frame_arrived", len(frames) > 0, f"收到 {len(frames)} 条 frame / 共 {len(payloads)} 条消息")
    if not frames:
        return

    flat = [p for p in frames if "image" in p]
    check("image_not_flattened", not flat, f"{len(flat)} 条把 image 平铺在顶层了（页面会读不到）")

    nested_bad = [p for p in frames if not isinstance(p.get("frame"), dict)]
    check("frame_block_present", not nested_bad, f"{len(nested_bad)} 条缺 frame 对象")

    empty = [
        p for p in frames
        if not isinstance((p.get("frame") or {}).get("image"), str)
        or not (p.get("frame") or {}).get("image")
    ]
    check("frame_image_nonempty", not empty, f"{len(empty)} 条 frame.image 为空或不是字符串")

    missing_keys = [
        p for p in frames
        if not {"format", "width", "height"} <= set((p.get("frame") or {}).keys())
    ]
    check("frame_meta_keys", not missing_keys, f"{len(missing_keys)} 条缺 format/width/height")


def main() -> int:
    process = start_fake_bridge(BRIDGE_PORT)
    try:
        asyncio.run(run())
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()

    print(json.dumps({"failures": FAILURES}, ensure_ascii=False))
    print("HOST SSE OK" if not FAILURES else "HOST SSE FAIL")
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    sys.exit(main())
