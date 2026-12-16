"""MCP Server：把 Blender 桥接能力暴露成 MCP 工具。

传输走 stdio；同时可选地在本地起一个最小宿主页面（默认 8766）看实时视口。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import sys
from dataclasses import dataclass

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .client import BridgeCallError, BridgeClient, BridgeUnavailable
from .host_web import HostWeb
from .state_machine import PauseGate


@dataclass
class Config:
    host: str = "127.0.0.1"
    bridge_port: int = 8765
    web_port: int = 8766
    enable_web: bool = True
    fps: float = 5.0
    width: int = 640
    height: int = 480
    request_timeout: float = 30.0


CONFIG = Config()
BRIDGE = BridgeClient(CONFIG.host, CONFIG.bridge_port, request_timeout=CONFIG.request_timeout)
HOST_WEB = HostWeb(CONFIG.web_port)
GATE = PauseGate()

mcp = MCPServer("blender-mcp-bridge", version="0.1.0")


def _dumps(payload) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


async def _call(op: str, params: dict | None = None, timeout: float | None = None):
    try:
        return await BRIDGE.request(op, params or {}, timeout=timeout)
    except BridgeCallError as exc:
        raise ToolError(f"{exc.code}: {exc.message}") from exc
    except BridgeUnavailable as exc:
        raise ToolError(f"BRIDGE_UNAVAILABLE: {exc}") from exc


@mcp.tool()
async def bridge_status() -> str:
    """查询 Blender 桥接连接状态：是否连上、端口、插件版本、暂停相位、宿主页面端口。"""
    addon_payload: dict | None = None
    addon_error: str | None = None
    try:
        addon_payload = await _call("get_pause_state", timeout=5)
    except ToolError as exc:
        addon_error = str(exc)

    payload = {
        "address": BRIDGE.address,
        "connected": BRIDGE.connected,
        "subscribed": BRIDGE.subscribed,
        "server": BRIDGE.server_info,
        "frames_received": BRIDGE.frame_count,
        "gate": GATE.describe(),
        "host_page": f"http://127.0.0.1:{HOST_WEB.port}/" if HOST_WEB.running else None,
        "host_clients": HOST_WEB.clients,
        "addon": addon_payload,
        "addon_error": addon_error,
    }
    return _dumps(payload)


@mcp.tool()
async def scene_sync() -> str:
    """读取场景完整状态。暂停恢复后必须先调用一次，再基于新状态继续规划。"""
    state = await _call("get_scene_state")
    pause = state.get("pause") or {}
    GATE.observe(pause)
    GATE.clear_sync_requirement()
    return _dumps(state)


@mcp.tool()
async def list_objects(type: str = "", limit: int = 100, include_hidden: bool = True) -> str:
    """列出场景对象。type 可填 MESH/CAMERA/LIGHT 等（空表示全部）。"""
    params = {"type": type, "limit": limit, "include_hidden": include_hidden}
    return _dumps(await _call("list_objects", params))


@mcp.tool()
async def get_object(name: str) -> str:
    """读取单个对象的变换、材质、修改器、网格统计。"""
    return _dumps(await _call("get_object", {"name": name}))


@mcp.tool()
async def get_viewport_snapshot(width: int = 960, height: int = 540) -> Image:
    """按需抓一张当前视口的高分辨率快照（JPEG）。实时预览请开宿主页面。"""
    data = await _call("snapshot", {"width": width, "height": height, "timeout": 20})
    return Image(data=base64.b64decode(data["image"]), format="jpeg")


@mcp.tool()
async def get_pause_state() -> str:
    """查询暂停相位（IDLE / RUNNING / PAUSE_REQUESTED / PAUSED）与相关计数。"""
    addon = await _call("get_pause_state")
    GATE.observe(addon)
    return _dumps({"gate": GATE.describe(), "addon": addon})


@mcp.tool()
async def get_human_instructions() -> str:
    """取走用户在宿主页面输入的补充指令（取走即清空）。恢复后下一次规划前调用。"""
    items = HOST_WEB.drain_inbox()
    return _dumps({"count": len(items), "items": items})


async def _on_stream_wanted(wanted: bool) -> None:
    """宿主页面有人打开就开始推流，没人就停，省掉空转的视口渲染。"""
    try:
        if wanted:
            if not BRIDGE.subscribed:
                await BRIDGE.subscribe(fps=CONFIG.fps, width=CONFIG.width, height=CONFIG.height)
        else:
            await BRIDGE.unsubscribe()
    except Exception as exc:  # noqa: BLE001 - 推流失败不该拖垮宿主
        HOST_WEB.publish_state({"error": str(exc)})


def _parse_args(argv: list[str] | None = None) -> Config:
    parser = argparse.ArgumentParser(prog="blender-mcp-bridge")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--bridge-port", type=int, default=8765)
    parser.add_argument("--web-port", type=int, default=8766)
    parser.add_argument("--no-web", action="store_true", help="不起宿主页面，只做 MCP 工具通道")
    parser.add_argument("--fps", type=float, default=5.0)
    parser.add_argument("--width", type=int, default=640)
    parser.add_argument("--height", type=int, default=480)
    args = parser.parse_args(argv)
    return Config(
        host=args.host,
        bridge_port=args.bridge_port,
        web_port=args.web_port,
        enable_web=not args.no_web,
        fps=args.fps,
        width=args.width,
        height=args.height,
    )


def log(message: str) -> None:
    """只能在 stderr 上说话：stdout 是 JSON-RPC 独占的，混一行进去客户端就解析失败。"""
    print(message, file=sys.stderr, flush=True)


async def _run() -> None:
    loop = asyncio.get_running_loop()
    if CONFIG.enable_web:
        HOST_WEB.on_stream_wanted = _on_stream_wanted
        try:
            HOST_WEB.start(loop)
        except OSError as exc:
            log(f"[blender-mcp-bridge] 宿主页面端口 {CONFIG.web_port} 起不来：{exc}")
    log(
        f"[blender-mcp-bridge] bridge={BRIDGE.address} web="
        f"{'http://127.0.0.1:%d/' % CONFIG.web_port if HOST_WEB.running else 'off'}"
    )
    try:
        await mcp.run_stdio_async()
    finally:
        await BRIDGE.close()
        HOST_WEB.stop()


def main(argv: list[str] | None = None) -> None:
    global CONFIG, BRIDGE
    CONFIG = _parse_args(argv)
    BRIDGE = BridgeClient(CONFIG.host, CONFIG.bridge_port, request_timeout=CONFIG.request_timeout)
    BRIDGE.set_frame_callback(HOST_WEB.publish_frame)
    asyncio.run(_run())


if __name__ == "__main__":
    main()
