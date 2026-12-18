"""阶段 5.1：补充指令在「读/抓图为主」的节奏下也要送达（假桥接 + 真 server）。

上一轮实测：第一条指令被取走，第二条在同一实例的收件箱里躺了 7.7 分钟 —— 模型整段时间
只读/抓图不写，piggyback 挂在文本工具返回里，它可以一路忽略；图片返回则完全不带货。
这轮补四条：图片也带货、读也挡一拍、提示改陈述式硬要求、收件箱落盘扛重启。

六项必测：
  ① get_viewport_snapshot 返回 [图片, 文本] 两块，文本块里有 human_pending
  ② 有待读时读操作第一次被拦（read_once），取走后放行
  ③ 同一条指令不会拦住第二次（严格一拍，否则每次调用都拦 = 死循环）
  ④ --no-human-gate 时读也不拦
  ⑤ 重启 server 后同一 --inbox-file 里未读还在
  ⑥ last_call_at / calls_since_pending / seen_at 按事实变化

    .venv\\Scripts\\python.exe tests\\human_delivery_test.py
成功打印 HUMAN_DELIVERY OK，失败非 0 退出。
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
DEFAULT_PORT = 8804
PORT = DEFAULT_PORT
DEFAULT_WEB_PORT = 8805
WEB_PORT = DEFAULT_WEB_PORT
FAILURES: list[str] = []
INBOX_FILE = Path(tempfile.mkdtemp(prefix="blmcp_delivery_")) / "inbox.json"

FIRST = "把立方体改成 2 米高，位置靠左"
SECOND = "材质换成验收蓝"
RESTART = "重启之后这条还得在"


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'ok' if ok else 'FAIL'}] {name}{'' if ok else ' ' + detail}")
    if not ok:
        FAILURES.append(f"{name}: {detail}")


def text_of(result) -> str:
    return "".join(getattr(item, "text", "") for item in (getattr(result, "content", None) or []))


def kinds_of(result) -> list[str]:
    return [getattr(item, "type", type(item).__name__) for item in (result.content or [])]


def has_image(result) -> bool:
    return any(getattr(item, "type", "") == "image" for item in (result.content or []))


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


async def stage_t0_shape(session) -> None:
    """t=0 形状：刚起、模型一次工具都没调时，/state 的键与值都必须是事实。

    这条是 INBOX 补的：以前 calls_since_pending / last_call_at 要等第一次工具调用才出现，
    页面用 `|| 0` 兜住，线上不炸，但"数字必须是事实"在这个时刻没做到。
    """
    state = host_state()
    wanted = ("pending_instructions", "pending_since", "seen_at", "last_taken_at",
              "last_call_at", "calls_since_pending")
    missing = [key for key in wanted if key not in state]
    print("  t=0 /state          = " + json.dumps(
        {key: state.get(key) for key in wanted}, ensure_ascii=False))
    check("t0_state_keys", not missing, "缺键：" + ", ".join(missing))
    check("t0_state_zeros",
          state.get("pending_instructions") == 0
          and state.get("calls_since_pending") == 0
          and not state.get("last_call_at")
          and not state.get("seen_at")
          and not state.get("pending_since")
          and not state.get("last_taken_at"),
          json.dumps({key: state.get(key) for key in wanted}, ensure_ascii=False))


async def stage_delivery(session) -> None:
    status = json.loads(text_of(await session.call_tool("bridge_status", {})))
    gate = status.get("human_gate") or {}
    check("status_shape",
          gate.get("enabled") is True and gate.get("pending") == 0
          and gate.get("calls_since_pending") == 0,
          json.dumps(gate, ensure_ascii=False))

    check("say_accepted", say(FIRST).get("ok") is True, "POST /say 没有成功")

    # ⑥ 到这时模型一次工具都没调过：calls_since_pending=0、seen_at=0
    state0 = host_state()
    check("state_after_say_zero_calls",
          state0.get("pending_instructions") == 1
          and state0.get("calls_since_pending") == 0
          and (state0.get("seen_at") or 0) == 0,
          json.dumps({k: state0.get(k) for k in
                      ("pending_instructions", "calls_since_pending", "seen_at", "pending_since")},
                     ensure_ascii=False))

    # bridge_status 也带货（它是文本工具，走 _dumps）：调用次数 +1、seen_at 顶起来，
    # 但整批还没被取走 —— 这正是页面上的「已送出·未取走」
    status2 = json.loads(text_of(await session.call_tool("bridge_status", {})))
    state1 = host_state()
    check("calls_counted_and_seen",
          (status2.get("human_gate") or {}).get("calls_since_pending") == 1
          and state1.get("calls_since_pending") == 1
          and (state1.get("seen_at") or 0) > 0
          and state1.get("pending_instructions") == 1,
          json.dumps({k: state1.get(k) for k in
                      ("calls_since_pending", "seen_at", "pending_instructions")},
                     ensure_ascii=False))

    # ② 读操作第一次被拦（抓图也算读）
    blocked = await session.call_tool("get_viewport_snapshot", {"width": 320, "height": 240})
    detail = text_of(blocked)
    check("read_blocked_once",
          is_error(blocked) and '"mode": "read_once"' in detail and FIRST in detail,
          detail[:260])

    # 取走之前先验一次「同一条只挡一次」：再读一次就该放行，并且把 seen_at 顶上
    listing = await session.call_tool("list_objects", {"limit": 10})
    payload = json.loads(text_of(listing)) if not is_error(listing) else {}
    state2 = host_state()
    check("same_batch_not_blocked_twice",
          not is_error(listing) and '"total"' in text_of(listing), text_of(listing)[:160])
    check("seen_at_set_after_return",
          (state2.get("seen_at") or 0) > 0 and state2.get("calls_since_pending") == 3,
          json.dumps({k: state2.get(k) for k in
                      ("calls_since_pending", "seen_at", "pending_instructions")},
                     ensure_ascii=False))
    check("piggyback_on_text_read",
          (payload.get("human_pending") or {}).get("must_call") == "get_human_instructions"
          and (payload.get("human_pending") or {}).get("count") == 1,
          json.dumps(payload.get("human_pending"), ensure_ascii=False))

    # ① 抓图返回 [图片, 文本] 两块，文本块带 human_pending
    shot = await session.call_tool("get_viewport_snapshot", {"width": 320, "height": 240})
    shot_text = text_of(shot)
    shot_json = {}
    if shot_text.strip():
        try:
            shot_json = json.loads(shot_text)
        except ValueError:
            shot_json = {}
    print("  snapshot content types = " + json.dumps(kinds_of(shot), ensure_ascii=False))
    print("  snapshot text block     = " + shot_text.strip()[:300])
    check("snapshot_two_blocks",
          not is_error(shot) and has_image(shot) and len(shot.content or []) == 2
          and kinds_of(shot)[0] == "image" and kinds_of(shot)[1] == "text",
          json.dumps(kinds_of(shot), ensure_ascii=False))
    check("snapshot_text_carries_pending",
          (shot_json.get("human_pending") or {}).get("count") == 1
          and (shot_json.get("human_pending") or {}).get("latest") == FIRST
          and (shot_json.get("human_pending") or {}).get("must_call") == "get_human_instructions",
          shot_text[:300])
    check("snapshot_hint_is_statement",
          (shot_json.get("human_pending") or {}).get("hint", "").find("立刻取走") >= 0,
          json.dumps(shot_json.get("human_pending"), ensure_ascii=False)[:200])

    # 写操作在取走之前仍然每一拍都拦（读的豁免不影响写）
    blocked_write = await write_call(session, [0.0, 0.0, 1.5])
    check("write_still_blocked",
          is_error(blocked_write) and '"mode": "write"' in text_of(blocked_write),
          text_of(blocked_write)[:200])

    # ② 取走即放行
    taken = await session.call_tool("get_human_instructions", {})
    taken_payload = json.loads(text_of(taken))
    check("take_returns_pending",
          taken_payload.get("count") == 1
          and (taken_payload.get("items") or [{}])[0].get("text") == FIRST,
          json.dumps(taken_payload, ensure_ascii=False)[:200])
    state3 = host_state()
    check("state_cleared_after_take",
          state3.get("pending_instructions") == 0
          and state3.get("calls_since_pending") == 0
          and (state3.get("seen_at") or 0) == 0,
          json.dumps({k: state3.get(k) for k in
                      ("pending_instructions", "calls_since_pending", "seen_at")},
                     ensure_ascii=False))
    allowed = await write_call(session, [0.0, 0.0, 1.5])
    check("write_passes_after_take",
          (not is_error(allowed)) and json.loads(text_of(allowed)).get("applied") is True,
          text_of(allowed)[:200])

    # 没有待读时抓图只返回图片（老客户端行为不变）
    clean_shot = await session.call_tool("get_viewport_snapshot", {"width": 320, "height": 240})
    check("snapshot_image_only_when_clean",
          not is_error(clean_shot) and len(clean_shot.content or []) == 1 and has_image(clean_shot),
          json.dumps(kinds_of(clean_shot), ensure_ascii=False))


async def stage_no_gate(session) -> None:
    check("say_second", say(SECOND).get("ok") is True, "第二条没发进去")
    # ④ --no-human-gate：读不挡，抓图第一拍就能拿到两块
    shot = await session.call_tool("get_viewport_snapshot", {"width": 320, "height": 240})
    check("no_gate_read_not_blocked",
          not is_error(shot) and has_image(shot), text_of(shot)[:200])
    check("no_gate_snapshot_still_carries",
          "human_pending" in text_of(shot) and len(shot.content or []) == 2,
          json.dumps(kinds_of(shot), ensure_ascii=False))


async def stage_restart(session) -> None:
    # ⑤ 重启之后未读还在：这台上一个进程刚被杀，什么都没取走
    state = host_state()
    check("restart_pending_survives",
          state.get("pending_instructions") == 1,
          json.dumps(state, ensure_ascii=False)[:200])
    taken = await session.call_tool("get_human_instructions", {})
    payload = json.loads(text_of(taken))
    check("restart_text_survives",
          payload.get("count") == 1
          and (payload.get("items") or [{}])[0].get("text") == RESTART,
          json.dumps(payload, ensure_ascii=False)[:200])


async def stage_seed_restart(session) -> None:
    check("say_restart", say(RESTART).get("ok") is True, "第三条没发进去")
    check("seeded_pending", host_state().get("pending_instructions") == 1, "种下的未读没落盘")


def main() -> int:
    global PORT, WEB_PORT
    PORT = find_free_port(int(os.environ.get("BLMCP_TEST_HUMAN_DELIVERY_BRIDGE_PORT") or DEFAULT_PORT))
    WEB_PORT = find_free_port(int(os.environ.get("BLMCP_TEST_HUMAN_DELIVERY_WEB_PORT") or DEFAULT_WEB_PORT))
    print(f"[human_delivery] bridge_port={PORT} web_port={WEB_PORT} inbox={INBOX_FILE}", flush=True)
    INBOX_FILE.unlink(missing_ok=True)

    fake = start_fake_bridge()
    try:
        # 先验 t=0 形状：这一轮开始前不要有任何工具调用
        asyncio.run(with_server([], stage_t0_shape))
        asyncio.run(with_server([], stage_delivery))
        # 收件箱里此时是空的；种一条，然后整个进程退出 = 「连接器重启」
        asyncio.run(with_server([], stage_seed_restart))
        asyncio.run(with_server([], stage_restart))
        # --no-human-gate 单独一轮，验证读不拦
        asyncio.run(with_server(["--no-human-gate"], stage_no_gate))
    finally:
        fake.terminate()
        try:
            fake.wait(timeout=5)
        except subprocess.TimeoutExpired:
            fake.kill()

    INBOX_FILE.unlink(missing_ok=True)
    if FAILURES:
        print(json.dumps({"failures": FAILURES}, ensure_ascii=False, indent=2))
        print("HUMAN_DELIVERY FAIL")
        return 1
    print("HUMAN_DELIVERY OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
