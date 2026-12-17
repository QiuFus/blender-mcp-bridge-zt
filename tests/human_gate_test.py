"""阶段 5：补充指令「送到没送到」的自检（假桥接 + 真 server，不需要 Blender）。

信道的现实：MCP 是请求-响应，服务端无法主动打断模型，唯一可靠的信道是「模型下一次读到的
工具返回」。所以这里验的是两件事：每个工具返回里夹带 human_pending（piggyback），
以及有待读时写操作被 HUMAN_INTERRUPT 硬拦（取走即放行）。

六项必测：
  1. 有待读时写操作返回 HUMAN_INTERRUPT，且 body 里带指令原文
  2. 取走之后同一个调用直接通过
  3. 读操作任何时候都不被拦
  4. 两条指令按输入顺序返回
  5. --no-human-gate 时不拦写
  6. 待读清空后返回里没有 human_pending 这个 key
外加两条：bridge_status 的 human_gate 形状、/state 的 pending_instructions / last_taken_at。

    .venv\\Scripts\\python.exe tests\\human_gate_test.py
成功打印 HUMAN_GATE OK，失败非 0 退出。
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

REPO = Path(__file__).resolve().parents[1]
MCP_ROOT = REPO / "mcp_server"
DEFAULT_PORT = 8802
PORT = DEFAULT_PORT
DEFAULT_WEB_PORT = 8803
WEB_PORT = DEFAULT_WEB_PORT
FAILURES: list[str] = []
# 收件箱落盘后必须指到临时文件，否则自检会把真实的未读指令搅和进来
INBOX_FILE = Path(tempfile.gettempdir()) / "blmcp_test_human_gate_inbox.json"

FIRST = "把立方体改成 2 米高，位置靠左"
SECOND = "材质换成验收蓝"


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'ok' if ok else 'FAIL'}] {name}{'' if ok else ' ' + detail}")
    if not ok:
        FAILURES.append(f"{name}: {detail}")


def text_of(result) -> str:
    return "".join(getattr(item, "text", "") for item in (getattr(result, "content", None) or []))


def is_error(result) -> bool:
    return bool(getattr(result, "isError", getattr(result, "is_error", False)))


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


def start_fake_bridge() -> subprocess.Popen:
    process = subprocess.Popen(
        [sys.executable, str(REPO / "tests" / "fake_bridge.py"),
         "--port", str(PORT), "--port-span", "1"],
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


def server_params(extra: list[str]) -> StdioServerParameters:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(MCP_ROOT)
    env["PYTHONUNBUFFERED"] = "1"
    args = ["-m", "blender_mcp_bridge_mcp.server", "--bridge-port", str(PORT),
            "--web-port", str(WEB_PORT), "--inbox-file", str(INBOX_FILE), *extra]
    return StdioServerParameters(command=sys.executable, args=args, env=env)


async def with_server(extra: list[str], body) -> None:
    async with stdio_client(server_params(extra)) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            await body(session)


def say(text: str) -> dict:
    """模拟宿主页面点「发送」：POST /say。"""
    body = json.dumps({"text": text}).encode("utf-8")
    request = urllib.request.Request(
        f"http://127.0.0.1:{WEB_PORT}/say",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


def host_state() -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{WEB_PORT}/state", timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


def write_call(session, location):
    return session.call_tool("set_object_transform", {"name": "Cube", "location": location})


async def stage_gate_on(session) -> None:
    status = json.loads(text_of(await session.call_tool("bridge_status", {})))
    gate = status.get("human_gate") or {}
    check("status_human_gate_shape",
          gate.get("enabled") is True and gate.get("pending") == 0,
          json.dumps(gate, ensure_ascii=False))

    check("say_accepted", say(FIRST).get("ok") is True, "POST /say 没有成功")

    blocked = await write_call(session, [0.0, 0.0, 1.5])
    detail = text_of(blocked)
    # ① 写操作被硬闸拦住，错误体里必须带指令原文（不能只说「有指令」）
    check("write_blocked_with_text",
          is_error(blocked) and "HUMAN_INTERRUPT" in detail and FIRST in detail,
          detail[:240])
    body = {}
    if "HUMAN_INTERRUPT:" in detail:
        try:
            body = json.loads(detail.split("HUMAN_INTERRUPT:", 1)[1].strip())
        except ValueError:
            body = {}
    check("interrupt_body_detail",
          body.get("count") == 1
          and (body.get("instructions") or [{}])[0].get("received_at")
          and "get_human_instructions" in (body.get("next") or ""),
          json.dumps(body, ensure_ascii=False)[:240])

    # ③ 5.1 起读操作也挡一拍：第一次读被拦，同一批只挡这一次
    blocked_read = await session.call_tool("list_objects", {"limit": 10})
    blocked_read_detail = text_of(blocked_read)
    check("read_blocked_once",
          is_error(blocked_read) and '"mode": "read_once"' in blocked_read_detail
          and FIRST in blocked_read_detail, blocked_read_detail[:240])

    listing = await session.call_tool("list_objects", {"limit": 10})
    payload = json.loads(text_of(listing)) if not is_error(listing) else {}
    check("read_passes_after_once",
          not is_error(listing) and '"total"' in text_of(listing), text_of(listing)[:120])
    check("piggyback_on_read",
          (payload.get("human_pending") or {}).get("count") == 1
          and (payload.get("human_pending") or {}).get("latest") == FIRST
          and (payload.get("human_pending") or {}).get("must_call") == "get_human_instructions",
          json.dumps(payload.get("human_pending"), ensure_ascii=False))

    state = host_state()
    check("state_reports_pending",
          state.get("pending_instructions") == 1, json.dumps(state, ensure_ascii=False)[:160])

    check("say_accepted_second", say(SECOND).get("ok") is True, "第二条没发进去")

    taken = await session.call_tool("get_human_instructions", {})
    taken_payload = json.loads(text_of(taken)) if not is_error(taken) else {}
    items = taken_payload.get("items") or []
    # ④ 两条按输入顺序
    check("order_preserved",
          taken_payload.get("count") == 2
          and [item.get("text") for item in items] == [FIRST, SECOND],
          json.dumps([item.get("text") for item in items], ensure_ascii=False))
    check("taken_metadata",
          bool(taken_payload.get("taken_at")) and bool(taken_payload.get("taken_at_iso"))
          and all(isinstance(item.get("age_s"), (int, float)) for item in items)
          and all(item.get("source") == "host" for item in items),
          json.dumps(items, ensure_ascii=False)[:200])

    # ② 取走之后同一个写调用直接通过
    retried = await write_call(session, [0.0, 0.0, 1.5])
    retry_payload = json.loads(text_of(retried)) if not is_error(retried) else {}
    check("write_passes_after_take",
          (not is_error(retried)) and retry_payload.get("applied") is True,
          text_of(retried)[:200])

    # ⑥ 清空后返回里不再有 human_pending（写 null 也不行，老调用方会看见新字段）
    clean = await session.call_tool("list_objects", {"limit": 10})
    check("no_field_when_clean",
          not is_error(clean) and "human_pending" not in text_of(clean), text_of(clean)[:160])

    state_after = host_state()
    check("state_reports_taken",
          state_after.get("pending_instructions") == 0
          and float(state_after.get("last_taken_at") or 0) > 0,
          json.dumps(state_after, ensure_ascii=False)[:200])


async def stage_gate_off(session) -> None:
    check("say_accepted_gate_off", say("随便加个球").get("ok") is True, "POST /say 没有成功")
    # ④ --no-human-gate：读也没被拦（行为回到「只提示不挡」）
    listing_first = await session.call_tool("list_objects", {"limit": 10})
    check("no_gate_read_not_blocked",
          not is_error(listing_first) and '"total"' in text_of(listing_first),
          text_of(listing_first)[:160])
    allowed = await write_call(session, [0.0, 0.0, 0.1])
    payload = json.loads(text_of(allowed)) if not is_error(allowed) else {}
    # ⑤ --no-human-gate：写不被拦
    check("no_gate_does_not_block",
          (not is_error(allowed)) and payload.get("applied") is True, text_of(allowed)[:200])
    # 关掉硬闸只是不拦，piggyback 仍然要送 —— 它俩是两件事
    listing = await session.call_tool("list_objects", {"limit": 10})
    check("no_gate_still_piggybacks",
          "human_pending" in text_of(listing), text_of(listing)[:160])


def main() -> int:
    global PORT, WEB_PORT
    PORT = find_free_port(int(os.environ.get("BLMCP_TEST_HUMAN_BRIDGE_PORT") or DEFAULT_PORT))
    WEB_PORT = find_free_port(int(os.environ.get("BLMCP_TEST_HUMAN_WEB_PORT") or DEFAULT_WEB_PORT))
    print(f"[human_gate] bridge_port={PORT} web_port={WEB_PORT} inbox={INBOX_FILE}", flush=True)
    INBOX_FILE.unlink(missing_ok=True)

    fake = start_fake_bridge()
    try:
        asyncio.run(with_server([], stage_gate_on))
        asyncio.run(with_server(["--no-human-gate"], stage_gate_off))
    finally:
        fake.terminate()
        try:
            fake.wait(timeout=5)
        except subprocess.TimeoutExpired:
            fake.kill()

    if FAILURES:
        print(json.dumps({"failures": FAILURES}, ensure_ascii=False, indent=2))
        print("HUMAN_GATE FAIL")
        return 1
    print("HUMAN_GATE OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
