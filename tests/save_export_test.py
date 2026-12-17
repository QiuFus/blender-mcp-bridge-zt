"""阶段 4D：写文件白名单、导出、宿主页面端口冲突的自检（不需要 Blender）。

三条正向：
  - 白名单内 save_blend / export_glb 走通（真 server + 假桥接，验协议与返回字段）
  - `--no-web` 时不占 8766
  - `--web-port` 被别的实例占着时，`bridge_status` 的 `host_page_error` 必须说出来

三条负向（必须被拒）：
  - 白名单外的绝对路径 → PATH_NOT_ALLOWED
  - 路径里带 `..` → BAD_REQUEST
  - 后缀不是 .blend / .glb → BAD_REQUEST
另外验「没配白名单时工具直接报错并说明怎么配」。

    .venv\\Scripts\\python.exe tests\\save_export_test.py
成功打印 SAVE_EXPORT OK，失败非 0 退出。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

REPO = Path(__file__).resolve().parents[1]
MCP_ROOT = REPO / "mcp_server"
DEFAULT_PORT = 8812
PORT = DEFAULT_PORT
DEFAULT_WEB_PORT = 8813
WEB_PORT = DEFAULT_WEB_PORT
# 默认宿主端口：--no-web 时这里必须「前后一致」（没被新起的 server 占上）
BEHIND_WEB = 8766
FAILURES: list[str] = []

ROOT = Path(tempfile.gettempdir()) / "blmcp_save_export" / f"root_{os.getpid()}"
OUTSIDE = Path(tempfile.gettempdir()) / "blmcp_save_export" / f"outside_{os.getpid()}"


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


def port_listening(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        try:
            probe.connect(("127.0.0.1", port))
            return True
        except OSError:
            return False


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


def server_params(extra: list[str], web_port: int = WEB_PORT) -> StdioServerParameters:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(MCP_ROOT)
    env["PYTHONUNBUFFERED"] = "1"
    args = ["-m", "blender_mcp_bridge_mcp.server", "--bridge-port", str(PORT)]
    args += extra if any("--web-port" in item for item in extra) else ["--web-port", str(web_port), *extra]
    return StdioServerParameters(command=sys.executable, args=args, env=env)


async def with_server(extra: list[str], body, web_port: int = WEB_PORT) -> None:
    async with stdio_client(server_params(extra, web_port)) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            await body(session)

def load_guard():
    """直接按文件路径载入 paths.py，绕开插件包的 __init__（那里会 import bpy）。"""
    spec = importlib.util.spec_from_file_location(
        "blmcp_paths", REPO / "blender_mcp_bridge" / "blmcp" / "paths.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def stage_guard_unit() -> None:
    """纯路径校验，不碰 Blender、不碰 server —— 三条负向在这里先钉死。"""
    guard = load_guard()
    ROOT.mkdir(parents=True, exist_ok=True)
    OUTSIDE.mkdir(parents=True, exist_ok=True)
    inside = str(ROOT / "ok.blend")
    try:
        resolved = guard.validate_output_path(inside, [str(ROOT)], ".blend")
        check("guard_accepts_inside", os.path.samefile(os.path.dirname(resolved),
                                                      os.path.dirname(inside)),
              f"resolved={resolved}")
    except guard.PathRejected as exc:
        check("guard_accepts_inside", False, f"{exc.code}: {exc.message}")

    for name, path, suffix, expect in (
        ("guard_rejects_outside", str(OUTSIDE / "escape.blend"), ".blend", "PATH_NOT_ALLOWED"),
        ("guard_rejects_dotdot", str(ROOT / ".." / "escape.blend"), ".blend", "BAD_REQUEST"),
        ("guard_rejects_suffix", str(ROOT / "wrong.txt"), ".blend", "BAD_REQUEST"),
        ("guard_rejects_relative", "out/relative.blend", ".blend", "BAD_REQUEST"),
    ):
        try:
            guard.validate_output_path(path, [str(ROOT)], suffix)
            check(name, False, "居然通过了")
        except guard.PathRejected as exc:
            check(name, exc.code == expect, f"code={exc.code} message={exc.message[:80]}")

    try:
        guard.validate_output_path(str(ROOT / "x.blend"), [], ".blend")
        check("guard_rejects_no_roots", False, "没有白名单却通过了")
    except guard.PathRejected as exc:
        check("guard_rejects_no_roots", exc.code == "BAD_REQUEST" and "allow-save-root" in exc.message,
              exc.message[:100])


async def stage_tools_positive(session) -> None:
    blend = str(ROOT / "stage4d.blend")
    saved = await session.call_tool("save_blend", {"path": blend})
    payload = json.loads(text_of(saved)) if not is_error(saved) else {}
    check("save_blend_ok",
          payload.get("applied") is True and payload.get("path") == blend
          and int(payload.get("bytes") or 0) > 0,
          text_of(saved)[:160])

    glb = str(ROOT / "stage4d.glb")
    exported = await session.call_tool("export_glb", {"path": glb, "selection": False})
    glb_payload = json.loads(text_of(exported)) if not is_error(exported) else {}
    check("export_glb_ok",
          glb_payload.get("applied") is True and glb_payload.get("path") == glb
          and int(glb_payload.get("bytes") or 0) > 0,
          text_of(exported)[:160])

    outside = await session.call_tool("save_blend", {"path": str(OUTSIDE / "escape.blend")})
    check("save_outside_rejected",
          is_error(outside) and "PATH_NOT_ALLOWED" in text_of(outside), text_of(outside)[:160])

    dotdot = await session.call_tool("save_blend", {"path": str(ROOT / ".." / "escape.blend")})
    check("save_dotdot_rejected",
          is_error(dotdot) and "BAD_REQUEST" in text_of(dotdot) and ".." in text_of(dotdot),
          text_of(dotdot)[:160])

    wrong_suffix = await session.call_tool("export_glb", {"path": str(ROOT / "x.blend")})
    check("export_wrong_suffix_rejected",
          is_error(wrong_suffix) and "BAD_REQUEST" in text_of(wrong_suffix)
          and ".glb" in text_of(wrong_suffix),
          text_of(wrong_suffix)[:160])

    status_payload = json.loads(text_of(await session.call_tool("bridge_status", {})))
    check("save_roots_reported", status_payload.get("save_roots") == [str(ROOT)],
          json.dumps(status_payload.get("save_roots"), ensure_ascii=False))


async def stage_no_whitelist(session) -> None:
    result = await session.call_tool("save_blend", {"path": str(ROOT / "nope.blend")})
    detail = text_of(result)
    check("no_whitelist_error",
          is_error(result) and "NO_SAVE_ROOT" in detail and "allow-save-root" in detail,
          detail[:160])


async def stage_web_port(session) -> None:
    status = json.loads(text_of(await session.call_tool("bridge_status", {})))
    check("no_web_does_not_bind_8766", status.get("host_page") is None,
          json.dumps(status.get("host_page")))


async def stage_port_conflict(session) -> None:
    """端口被另一个实例占着：工具返回里必须看得见，不能只在 stderr 打一行。"""
    status = json.loads(text_of(await session.call_tool("bridge_status", {})))
    error = status.get("host_page_error") or ""
    check("web_port_conflict_surfaced",
          status.get("host_page") is None and "绑定失败" in error and str(WEB_PORT) in error,
          f"error={error[:120]}")
    check("web_port_conflict_names_port", str(WEB_PORT) in error, error[:120])


def main() -> int:
    global PORT, WEB_PORT
    PORT = find_free_port(DEFAULT_PORT)
    WEB_PORT = find_free_port(DEFAULT_WEB_PORT)
    print(f"[save_export] bridge_port={PORT} web_port={WEB_PORT} root={ROOT}", flush=True)

    stage_guard_unit()

    fake = start_fake_bridge()
    try:
        asyncio.run(with_server(["--no-web", "--allow-save-root", str(ROOT)], stage_tools_positive,
                                web_port=find_free_port(WEB_PORT + 1)))
        before = port_listening(BEHIND_WEB)
        asyncio.run(with_server(["--no-web"], stage_web_port, web_port=find_free_port(WEB_PORT + 2)))
        after = port_listening(BEHIND_WEB)
        check("no_web_keeps_8766_untouched", before == after, f"before={before} after={after}")

        asyncio.run(with_server([], stage_no_whitelist, web_port=find_free_port(WEB_PORT + 3)))

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
            blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            blocker.bind(("127.0.0.1", WEB_PORT))
            blocker.listen(1)
            asyncio.run(with_server(["--allow-save-root", str(ROOT)], stage_port_conflict,
                                    web_port=WEB_PORT))
    finally:
        fake.terminate()
        try:
            fake.wait(timeout=5)
        except subprocess.TimeoutExpired:
            fake.kill()

    if FAILURES:
        print(json.dumps({"failures": FAILURES}, ensure_ascii=False, indent=2))
        print("SAVE_EXPORT FAIL")
        return 1
    print("SAVE_EXPORT OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
