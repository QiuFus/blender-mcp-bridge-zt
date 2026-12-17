"""中文往返回归：Windows 默认 stdio 是 cp936，工具却要收发「顽皮少年」这类中文名。

两件事各测一遍：
1. 启动即切码：在 PYTHONIOENCODING=cp936 的环境里起真 server，横幅里的
   `stdio=` 必须是 utf-8。去掉 _force_utf8_stdio() 后这里是 gbk，断言立刻红。
2. 端到端往返：假桥接挂一个中文名对象，经 stdio 客户端 list_objects 拿回来，
   名字必须与预期逐字相等（不是乱码、也没有 U+FFFD 替换字符）。

断言卡「编码名 / 字符串相等」，不卡帧数、不卡字节。
    .venv\\Scripts\\python.exe tests\\utf8_stdio_test.py
成功打印 UTF8 OK，失败以非 0 退出。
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
DEFAULT_BRIDGE_PORT = 8798
BRIDGE_PORT = DEFAULT_BRIDGE_PORT
OBJECT_NAME = "顽皮少年"
FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'ok' if ok else 'FAIL'}] {name}{'' if ok else ' ' + detail}")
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
    for candidate in range(preferred, preferred + span):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(("127.0.0.1", candidate))
            except OSError:
                continue
            return candidate
    raise RuntimeError(f"{preferred}..{preferred + span - 1} 全被占用，可用环境变量指定端口")


def server_env(extra: dict | None = None) -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(MCP_ROOT)
    env["PYTHONUNBUFFERED"] = "1"
    if extra:
        env.update(extra)
    return env


def start_fake_bridge(port: int, extra_object: str) -> subprocess.Popen:
    process = subprocess.Popen(
        [sys.executable, str(REPO / "tests" / "fake_bridge.py"),
         "--port", str(port), "--extra-object", extra_object],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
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


def check_server_stdio_encoding(bridge_port: int) -> None:
    """环境按 cp936 起，server 自己必须把文本层翻成 utf-8。"""
    process = subprocess.Popen(
        [sys.executable, "-m", "blender_mcp_bridge_mcp.server",
         "--bridge-port", str(bridge_port), "--no-web"],
        stdin=subprocess.PIPE,       # 留空管道，不能立刻 EOF，否则进程起来就退
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=server_env({"PYTHONIOENCODING": "cp936"}),   # 模拟 Windows 默认码页
    )
    seen = "stdio=?"
    try:
        deadline = time.time() + 20
        while time.time() < deadline:
            line = process.stderr.readline()
            if not line:
                if process.poll() is not None:
                    break
                continue
            if "stdio=" not in line:
                continue
            seen = line.split("stdio=", 1)[1].split()[0].strip()
            break
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
    check("server_stdio_utf8", seen == "utf-8", f"横幅报 stdio={seen}（PYTHONIOENCODING=cp936）")


def text_of(result) -> str:
    return "".join(getattr(item, "text", "") for item in (getattr(result, "content", None) or []))


async def run_roundtrip() -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "blender_mcp_bridge_mcp.server",
              "--bridge-port", str(BRIDGE_PORT), "--no-web"],
        env=server_env(),
    )
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            result = await session.call_tool("list_objects", {"limit": 20})
            if getattr(result, "isError", False):
                check("list_objects_callable", False, text_of(result)[:200])
                return
            text = text_of(result)
            payload = json.loads(text)
            names = [obj.get("name") for obj in (payload.get("objects") or [])]
            check("chinese_name_in_payload", OBJECT_NAME in text, f"原文里没有 {OBJECT_NAME}（被转义或被写坏）")
            check("chinese_name_verbatim", OBJECT_NAME in names, f"objects={names}")
            check("no_replacement_char", "\ufffd" not in text, "返回文本出现 U+FFFD（解码坏掉的标志）")


def main() -> int:
    global BRIDGE_PORT
    preferred = port_from_env("BLMCP_TEST_BRIDGE_PORT", DEFAULT_BRIDGE_PORT)
    BRIDGE_PORT = find_free_port(preferred)
    if BRIDGE_PORT != preferred:
        print(f"  [note] 端口 {preferred} 被占用，顺延到 {BRIDGE_PORT}")

    check_server_stdio_encoding(BRIDGE_PORT)

    process = start_fake_bridge(BRIDGE_PORT, OBJECT_NAME)
    try:
        asyncio.run(run_roundtrip())
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()

    print(json.dumps({"failures": FAILURES}, ensure_ascii=False))
    print("UTF8 OK" if not FAILURES else "UTF8 FAIL")
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    sys.exit(main())
