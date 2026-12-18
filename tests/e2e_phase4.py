"""真机验收（阶段 4）：自己拉 Blender，跑一遍 建模 → 修改器 → 材质 → 抓帧，落一张图。

这是**会弹窗**的用例，不进 check.ps1；手工跑：
    .venv\\Scripts\\python.exe tests\\e2e_phase4.py
产物：acceptance\\phase4_e2e_*.jpg 与 acceptance\\phase4_e2e_result.json（都在工作区仓）。

注意两件事：
- 用 8767 / 8768，避开用户自己 Blender 的 8765 与宿主页面 8766。
- 脚本结束会关掉**它自己拉起来的那个实例**（记 pid）。这是测试的清理，不是工具行为：
  `open_blender` 本身永远不关 Blender。
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

REPO = Path(__file__).resolve().parents[1]
MCP_ROOT = REPO / "mcp_server"
BRIDGE_PORT = 8767
WEB_PORT = 8768
ACCEPTANCE = Path(r"C:\Dpan\Qiufus_studio\plugins\acceptance")
FAILURES: list[str] = []
RESULT: dict = {}


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'ok' if ok else 'FAIL'}] {name}{'' if ok else ' ' + detail}")
    if not ok:
        FAILURES.append(f"{name}: {detail}")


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
        args=["-m", "blender_mcp_bridge_mcp.server",
              "--bridge-port", str(BRIDGE_PORT), "--web-port", str(WEB_PORT)],
        env=env,
    )


def port_owners(port: int) -> list[int]:
    """谁在听这个端口。Blender 5.x 的 blender.exe 可能是启动器，记录的 pid 会先退出，
    真正持有窗口的是子进程 —— 所以清理按「谁在听端口」来找，别只信 pid。"""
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


def kill_instance(pid: int) -> str:
    """关掉测试自己拉起的实例（清理，不是工具行为）。先按端口找，再按记录 pid 兜底。"""
    messages = []
    targets = port_owners(BRIDGE_PORT)
    if pid and pid not in targets:
        targets.append(pid)  # 端口可能已经释放，再按 pid 兜一次
    if not targets:
        return "没有需要关闭的实例（端口已释放）"
    for candidate in targets:
        try:
            proc = subprocess.run(["taskkill", "/PID", str(candidate), "/T", "/F"],
                                  capture_output=True, text=True, timeout=20)
            first = (proc.stdout or proc.stderr or "").strip().splitlines()
            messages.append(f"pid {candidate}: {first[0][:60] if first else 'ok'}")
        except OSError as exc:
            messages.append(f"pid {candidate} 清理失败：{exc}")
    return " / ".join(messages)


async def run() -> int:
    pid = None
    async with stdio_client(server_params()) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            opened = await session.call_tool("open_blender", {"timeout": 150})
            if is_error(opened):
                check("open_blender", False, text_of(opened)[:400])
                return 1
            opened_payload = json.loads(text_of(opened))
            pid = opened_payload.get("pid")
            RESULT["open_blender"] = opened_payload
            check("open_blender",
                  opened_payload.get("launched") is True
                  and opened_payload.get("addon_version") == "0.8.0",
                  json.dumps({k: opened_payload.get(k) for k in
                              ("launched", "reused", "addon_version", "elapsed_ms", "pid")},
                             ensure_ascii=False))

            status = json.loads(text_of(await session.call_tool("bridge_status", {})))
            check("bridge_status_connected", status.get("connected") is True,
                  f"connected={status.get('connected')} from_exe={opened_payload.get('blender')}")
            RESULT["connected_via"] = {"open_blender": True, "bridge_status": status.get("connected")}

            created = await session.call_tool(
                "create_primitive",
                {"type": "cube", "name": "E2E_Cube", "location": [0, 0, 1], "scale": [1, 1, 1]},
            )
            if is_error(created):
                check("create_primitive", False, text_of(created)[:300])
                return 1
            created_payload = json.loads(text_of(created))
            check("create_primitive", created_payload.get("applied") is True, text_of(created)[:200])
            RESULT["create_primitive"] = created_payload

            modifier = await session.call_tool(
                "add_modifier", {"name": "E2E_Cube", "type": "subsurf", "params": {"levels": 3}}
            )
            modifier_payload = {} if is_error(modifier) else json.loads(text_of(modifier))
            check("add_modifier",
                  modifier_payload.get("applied") is True and modifier_payload.get("type") == "SUBSURF",
                  text_of(modifier)[:200])
            RESULT["add_modifier"] = modifier_payload

            param = await session.call_tool(
                "set_modifier_param",
                {"name": "E2E_Cube", "modifier": modifier_payload.get("modifier") or "Subsurf",
                 "params": {"levels": 2}},
            )
            param_payload = {} if is_error(param) else json.loads(text_of(param))
            check("set_modifier_param",
                  param_payload.get("after", {}).get("levels") == 2, text_of(param)[:200])
            RESULT["set_modifier_param"] = param_payload

            material = await session.call_tool(
                "set_material_color",
                {"name": "E2E_Cube", "color": [0.9, 0.45, 0.1], "material": "E2E_Orange"},
            )
            material_payload = {} if is_error(material) else json.loads(text_of(material))
            check("set_material_color",
                  material_payload.get("applied") is True
                  and material_payload.get("after", {}).get("diffuse_color", [0])[:3] == [0.9, 0.45, 0.1],
                  text_of(material)[:200])
            RESULT["set_material_color"] = material_payload

            snapshot = await session.call_tool("get_viewport_snapshot", {"width": 960, "height": 540})
            image_item = next((item for item in (snapshot.content or [])
                               if getattr(item, "type", "") == "image"), None)
            if image_item is None:
                check("snapshot", False, text_of(snapshot)[:300])
                return 1
            data = image_item.data
            raw = base64.b64decode(data) if isinstance(data, str) else bytes(data)
            ACCEPTANCE.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d_%H%M%S")
            image_path = ACCEPTANCE / f"phase4_e2e_{stamp}.jpg"
            image_path.write_bytes(raw)
            check("snapshot", len(raw) > 10_000 and raw[:2] == b"\xff\xd8",
                  f"{image_path.name} {len(raw)} 字节")
            RESULT["snapshot"] = {"path": str(image_path), "bytes": len(raw)}

    if pid:
        RESULT["cleanup"] = kill_instance(int(pid))
        print(f"  [note] 已关掉本次拉起的实例：{RESULT['cleanup']}")

    ACCEPTANCE.mkdir(parents=True, exist_ok=True)
    record_path = ACCEPTANCE / "phase4_e2e_result.json"
    RESULT["failures"] = FAILURES
    RESULT["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    record_path.write_text(json.dumps(RESULT, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"failures": FAILURES}, ensure_ascii=False))
    print("E2E OK" if not FAILURES else "E2E FAIL")
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
