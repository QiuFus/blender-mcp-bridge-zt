"""阶段 6 冷启动验收：`open_blender(file=…)` 起来就是那个场景。

会**弹 Blender 窗口**，所以不进 check.ps1，手工跑：

    .venv\\Scripts\\python.exe tests\\open_blender_file_test.py --file "<某个 .blend 的绝对路径>"

端口用 8816 / 8817，避开用户自己 Blender 的 8765 / 8766。脚本结束会关掉**它自己拉起来的**
那个实例（按端口找 pid）；`open_blender` 本身永远不关 Blender，这只是测试清理。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import subprocess
import sys
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

REPO = Path(__file__).resolve().parents[1]
MCP_ROOT = REPO / "mcp_server"
BRIDGE_PORT = 8816
WEB_PORT = 8817
FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'ok' if ok else 'FAIL'}] {name}{'' if ok else ' ' + detail}")
    if not ok:
        FAILURES.append(f"{name}: {detail}")


def text_of(result) -> str:
    return "".join(getattr(item, "text", "") for item in (getattr(result, "content", None) or []))


def is_error(result) -> bool:
    return bool(getattr(result, "isError", getattr(result, "is_error", False)))


def port_owners(port: int) -> list[int]:
    try:
        out = subprocess.run(["netstat", "-ano"], capture_output=True, text=True, timeout=20).stdout
    except OSError:
        return []
    pids = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].upper() == "TCP" and parts[1].endswith(f":{port}") \
                and parts[3].upper() == "LISTENING":
            try:
                pids.append(int(parts[-1]))
            except ValueError:
                continue
    return pids


def kill_instance() -> str:
    targets = port_owners(BRIDGE_PORT)
    if not targets:
        return "没有需要关闭的实例（端口已释放）"
    messages = []
    for pid in targets:
        proc = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                              capture_output=True, text=True, timeout=20)
        first = (proc.stdout or proc.stderr or "").strip().splitlines()
        messages.append(f"pid {pid}: {first[0][:60] if first else 'ok'}")
    return " / ".join(messages)


async def run(target: str) -> int:
    root = str(Path(target).parent)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(MCP_ROOT)
    env["PYTHONUNBUFFERED"] = "1"
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "blender_mcp_bridge_mcp.server",
              "--bridge-port", str(BRIDGE_PORT), "--web-port", str(WEB_PORT),
              "--allow-save-root", root],
        env=env,
    )
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            opened = await session.call_tool("open_blender", {"timeout": 150, "file": target})
            if is_error(opened):
                check("open_blender_file", False, text_of(opened)[:500])
                return 1
            payload = json.loads(text_of(opened))
            print(json.dumps({k: payload.get(k) for k in
                              ("reused", "launched", "requested_file", "addon_version", "pid")},
                             ensure_ascii=False))
            check("cold_start_with_file", payload.get("launched") is True
                  and payload.get("reused") is False
                  and payload.get("requested_file") == str(Path(target).resolve()),
                  json.dumps(payload, ensure_ascii=False)[:400])

            inner = payload.get("open_blend") or {}
            check("cold_start_open_ok", inner.get("ok") is True
                  and inner.get("matches_request") is True,
                  json.dumps(inner, ensure_ascii=False)[:300])
            check("cold_start_object_count", int(inner.get("object_count") or 0) > 0,
                  f"object_count={inner.get('object_count')}")

            status = json.loads(text_of(await session.call_tool("bridge_status", {})))
            current = status.get("current_file") or {}
            same = os.path.normcase(os.path.abspath(current.get("filepath") or "")) \
                == os.path.normcase(os.path.abspath(target))
            check("bridge_status_connected", status.get("connected") is True,
                  f"connected={status.get('connected')} error={status.get('current_file')}")
            check("bridge_status_current_file", same and current.get("dirty") is False,
                  json.dumps(current, ensure_ascii=False)[:260])
            addon_v = (status.get("addon") or {}).get("addon_version") \
                or (status.get("addon") or {}).get("version")
            server_v = (status.get("server") or {}).get("version")
            check("versions_agree", addon_v == server_v and addon_v == "0.9.3",
                  f"addon={addon_v} server={server_v}")

            listing = json.loads(text_of(await session.call_tool("list_objects", {"limit": 500})))
            names = [item.get("name") for item in listing.get("objects", [])]
            check("list_matches_file", len(names) == int(current.get("object_count") or -1),
                  f"listed={len(names)} state={current.get('object_count')}")

            shot = await session.call_tool("get_viewport_snapshot", {"width": 640, "height": 480})
            shot_payload: dict = {}
            shot_text = text_of(shot).strip()
            if not is_error(shot) and shot_text.startswith("{"):
                shot_payload = json.loads(shot_text)
            image_bytes = 0
            for item in (getattr(shot, "content", None) or []):
                data = getattr(item, "data", None)
                if data:
                    image_bytes = max(image_bytes, len(base64.b64decode(data)))
            check("snapshot_after_cold_open", not is_error(shot) and image_bytes > 1000,
                  f"image_bytes={image_bytes} text={shot_text[:120]}")

            created = await session.call_tool(
                "create_primitive", {"type": "cube", "name": "ColdOpenProbe", "location": [3, 0, 0]}
            )
            check("write_after_cold_open", not is_error(created),
                  text_of(created)[:200])

    return 0 if not FAILURES else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", default=os.environ.get("BLMCP_SAMPLE_BLEND", ""))
    args = parser.parse_args()
    if not args.file or not os.path.isfile(args.file) or not args.file.lower().endswith(".blend"):
        print("需要一个真实的 .blend：--file <绝对路径> 或 BLMCP_SAMPLE_BLEND")
        return 2
    try:
        code = asyncio.run(run(args.file))
    finally:
        print("\n=== 清理 ===")
        print(kill_instance())
    print("\nOPEN_BLENDER_FILE OK" if code == 0 else "\nOPEN_BLENDER_FILE FAIL")
    for item in FAILURES:
        print("  -", item)
    return code


if __name__ == "__main__":
    sys.exit(main())
