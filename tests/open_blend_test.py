"""阶段 6：装载已有 .blend 的自检（真 server + 假桥接，不需要 Blender）。

验的是「协议与门控」，不是「Blender 能不能打开这个文件」—— 后者只有真 Blender 能答，
放在 smoke_bridge.py（-b）与 gui_open_blend.py（带窗口）里。

    .venv\\Scripts\\python.exe tests\\open_blend_test.py

覆盖：
  1. 白名单内绝对路径 → open_blend 通过，返回 filepath / object_count / self_check / pump 证据
  2. dirty 且 force=False → DIRTY_FILE，带 is_dirty / filepath / object_count
  3. force=True → 通过，且 previous_* 里能看到丢掉的旧内容
  4. 相对路径 / `..` / 白名单外 / 非 .blend / 文件不存在 → 全拒（codes 各自钉死）
  5. PAUSED 时 → AI_PAUSED（写操作，暂停拦）
  6. 有待读补充指令时 → HUMAN_INTERRUPT，取走后重试即通过
  7. bridge_status 的 current_file 会跟着 open_blend 变

成功打印 OPEN_BLEND OK，失败非 0 退出。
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
DEFAULT_PORT = 8820
PORT = DEFAULT_PORT
DEFAULT_WEB_PORT = 8821
WEB_PORT = DEFAULT_WEB_PORT
INBOX_FILE = Path(tempfile.gettempdir()) / "blmcp_open_blend_inbox.json"
FAILURES: list[str] = []

ROOT = Path(tempfile.gettempdir()) / "blmcp_open_blend" / f"root_{os.getpid()}"
OUTSIDE = Path(tempfile.gettempdir()) / "blmcp_open_blend" / f"outside_{os.getpid()}"


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'ok' if ok else 'FAIL'}] {name}{'' if ok else ' ' + detail}")
    if not ok:
        FAILURES.append(f"{name}: {detail}")


def text_of(result) -> str:
    return "".join(getattr(item, "text", "") for item in (getattr(result, "content", None) or []))


def is_error(result) -> bool:
    return bool(getattr(result, "isError", getattr(result, "is_error", False)))


def payload_of(result) -> dict:
    try:
        return json.loads(text_of(result))
    except json.JSONDecodeError:
        return {}


def error_body(result) -> dict:
    """错误文本的形态是 `<CODE>: {json}`，把那段 JSON 抠出来当结构用。"""
    text = text_of(result)
    start = text.find("{")
    if start < 0:
        return {}
    try:
        return json.loads(text[start:])
    except json.JSONDecodeError:
        return {}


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
    request = urllib.request.Request(
        f"http://127.0.0.1:{WEB_PORT}/say",
        data=json.dumps({"text": text}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


def make_blend(name: str) -> Path:
    """假桥接不解析内容，写个占位文件就够（真 Blender 的用例在 smoke / GUI 里）。"""
    path = ROOT / name
    path.write_bytes(b"BLENDER-fake\n")
    return path


async def stage_whitelist_and_dirty(session) -> None:
    inside = str(make_blend("loaded.blend"))

    opened = await session.call_tool("open_blend", {"path": inside})
    body = payload_of(opened)
    check("open_blend_ok",
          not is_error(opened) and body.get("applied") is True and body.get("filepath") == inside,
          text_of(opened)[:180])
    check("open_blend_reports_content",
          body.get("filepath_matches") is True and int(body.get("object_count") or 0) > 0
          and len(body.get("objects") or []) == int(body.get("object_count") or 0),
          f"object_count={body.get('object_count')} objects={body.get('objects')}")
    check("open_blend_self_check_evidence",
          (body.get("self_check") or {}).get("ok") is True
          and (body.get("pump") or {}).get("timer_registered") is True
          and body.get("addon_version") == "0.8.0",
          json.dumps(body.get("self_check"), ensure_ascii=False)[:160])

    # 现在文件已经装上了；把当前场景摆成「有未保存修改」，再试一次不带 force（下个 stage 做）
    status = payload_of(await session.call_tool("bridge_status", {}))
    current = status.get("current_file") or {}
    check("bridge_status_current_file",
          current.get("filepath") == inside and int(current.get("object_count") or 0) > 0,
          json.dumps(current, ensure_ascii=False)[:160])


async def stage_dirty_gate(session) -> None:
    """dirty 闸：**只验逻辑分支**。

    dirty 由假桥接 `_test_set_file` 注入，等价于"插件已经报 dirty"这件事本身。
    真实 Blender 里 dirty 从哪来（bmesh 直写不置 is_dirty、必须靠自记账）由
    `dirty_gate_real_test.py`（真 `blender -b`）与 `gui_dirty_gate.py`（GUI）验，
    不要以为这条能替代它们 —— 0.7.0 就是只靠注入才漏了真机失效。
    """
    target = str(make_blend("next.blend"))

    set_dirty()

    refused = await session.call_tool("open_blend", {"path": target})
    error = error_body(refused)
    check("dirty_refused_without_force",
          is_error(refused) and "DIRTY_FILE" in text_of(refused)
          and error.get("is_dirty") is True and "force=True" in text_of(refused),
          text_of(refused)[:200])
    check("dirty_refusal_reports_state",
          error.get("filepath") == str(ROOT / "loaded.blend")
          and int(error.get("object_count") or 0) > 0,
          f"filepath={error.get('filepath')} objects={error.get('object_count')}")

    forced = await session.call_tool("open_blend", {"path": target, "force": True})
    forced_body = payload_of(forced)
    check("force_true_discards_old",
          not is_error(forced) and forced_body.get("force") is True
          and forced_body.get("filepath") == target
          and forced_body.get("previous_file") == str(ROOT / "loaded.blend")
          and forced_body.get("previous_dirty") is True,
          json.dumps({k: forced_body.get(k) for k in
                      ("force", "filepath", "previous_file", "previous_dirty")},
                     ensure_ascii=False))


def set_dirty() -> None:
    """用裸 socket 打假桥接的 `_test_set_file`（MCP 层没有、也不该有这个入口）。"""
    request = json.dumps({"id": 1, "op": "_test_set_file",
                          "params": {"filepath": str(ROOT / "loaded.blend"), "dirty": True}})
    with socket.create_connection(("127.0.0.1", PORT), timeout=10) as sock:
        sock.sendall(request.encode("utf-8") + b"\n")
        sock.settimeout(10)
        buffer = b""
        while b"\n" not in buffer:
            chunk = sock.recv(65536)
            if not chunk:
                break
            buffer += chunk
        for line in buffer.split(b"\n"):
            if not line.strip():
                continue
            message = json.loads(line.decode("utf-8"))
            if message.get("id") == 1:
                return


async def stage_rejections(session) -> None:
    inside = make_blend("ok_suffix.blend")
    # 白名单外那一条要放一个真文件，否则会先被 NOT_FOUND 挡住，验不到 PATH_NOT_ALLOWED
    outside = OUTSIDE / "outside.blend"
    outside.write_bytes(b"BLENDER-fake\n")
    cases = [
        ("relative", "relative/nope.blend", "BAD_REQUEST"),
        ("dotdot", str(ROOT / "sub" / ".." / "x.blend"), "BAD_REQUEST"),
        ("outside", str(outside), "PATH_NOT_ALLOWED"),
        ("suffix", str(ROOT / "x.txt"), "BAD_REQUEST"),
        ("missing", str(ROOT / "no_such.blend"), "NOT_FOUND"),
    ]
    (ROOT / "sub").mkdir(parents=True, exist_ok=True)
    for name, path, expected in cases:
        result = await session.call_tool("open_blend", {"path": path})
        detail = text_of(result)
        check(f"reject_{name}",
              is_error(result) and expected in detail and "Traceback" not in detail,
              detail[:160])
    _ = inside


async def stage_paused(session) -> None:
    """PAUSED 时 open_blend 必须被拦（它是 WRITE_OP）。"""
    # 摆相位：假桥接的 request_pause + inflight=0 → PAUSED
    with socket.create_connection(("127.0.0.1", PORT), timeout=10) as sock:
        sock.sendall(json.dumps({"id": 7, "op": "request_pause", "params": {}}).encode() + b"\n")
        sock.settimeout(10)
        _ = sock.recv(65536)
    try:
        target = str(make_blend("while_paused.blend"))
        paused_call = await session.call_tool("open_blend", {"path": target})
        check("paused_blocks_open_blend",
              is_error(paused_call) and "AI_PAUSED" in text_of(paused_call),
              text_of(paused_call)[:180])
    finally:
        with socket.create_connection(("127.0.0.1", PORT), timeout=10) as sock:
            sock.sendall(json.dumps({"id": 8, "op": "_test_set_phase",
                                     "params": {"phase": "RUNNING"}}).encode() + b"\n")
            sock.settimeout(10)
            _ = sock.recv(65536)


async def stage_human_gate(session) -> None:
    """有待读指令时 open_blend 被 HUMAN_INTERRUPT 拦住；取走后同一调用直接通过。"""
    check("say_accepted", say("先把树挪到左边再说").get("ok") is True, "POST /say 没成功")
    target = str(make_blend("after_take.blend"))
    first = await session.call_tool("open_blend", {"path": target})
    check("pending_blocks_open_blend",
          is_error(first) and "HUMAN_INTERRUPT" in text_of(first)
          and "先把树挪到左边再说" in text_of(first),
          text_of(first)[:200])

    taken = payload_of(await session.call_tool("get_human_instructions", {}))
    check("instructions_taken", int(taken.get("count") or 0) >= 1, json.dumps(taken, ensure_ascii=False)[:160])

    second = await session.call_tool("open_blend", {"path": target})
    check("open_after_take_passes", not is_error(second), text_of(second)[:180])


def main() -> int:
    global PORT, WEB_PORT
    PORT = find_free_port(DEFAULT_PORT)
    WEB_PORT = find_free_port(DEFAULT_WEB_PORT)
    ROOT.mkdir(parents=True, exist_ok=True)
    OUTSIDE.mkdir(parents=True, exist_ok=True)
    print(f"[open_blend] bridge_port={PORT} web_port={WEB_PORT} root={ROOT}", flush=True)

    # 先摆成干净状态：filepath 为空、dirty=False
    fake = start_fake_bridge()
    try:
        asyncio.run(with_server(["--allow-save-root", str(ROOT)], stage_whitelist_and_dirty))
        asyncio.run(with_server(["--allow-save-root", str(ROOT)], stage_dirty_gate))
        asyncio.run(with_server(["--allow-save-root", str(ROOT)], stage_rejections))
        asyncio.run(with_server(["--allow-save-root", str(ROOT)], stage_paused))
        asyncio.run(with_server(["--allow-save-root", str(ROOT)], stage_human_gate))
    finally:
        fake.terminate()
        try:
            fake.wait(timeout=5)
        except subprocess.TimeoutExpired:
            fake.kill()

    if FAILURES:
        print(json.dumps({"failures": FAILURES}, ensure_ascii=False, indent=2))
        print("OPEN_BLEND FAIL")
        return 1
    print("OPEN_BLEND OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
