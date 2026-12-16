"""Blender MCP Bridge：让外部 AI Agent 实时看到视口，并可控地交接控制权。

阶段 2：暂停状态机、写操作门控、结构化写与 execute_code。
"""

from __future__ import annotations

import bpy
from bpy.props import IntProperty

from .blmcp import ops, runtime, state
from .ui import panel

ADDON_VERSION = ops.ADDON_VERSION


def _register_props() -> None:
    if not hasattr(bpy.types.Scene, "blmcp_port"):
        bpy.types.Scene.blmcp_port = IntProperty(
            name="端口",
            description="桥接服务监听端口（仅本机 127.0.0.1）",
            default=8765,
            min=1024,
            max=65535,
        )


def _unregister_props() -> None:
    if hasattr(bpy.types.Scene, "blmcp_port"):
        del bpy.types.Scene.blmcp_port


def register() -> None:
    _register_props()
    panel.register()
    print(f"[blender_mcp_bridge] 已注册 v{ADDON_VERSION}")


def unregister() -> None:
    panel.unregister()
    runtime.shutdown()
    _unregister_props()
    print("[blender_mcp_bridge] 已注销")


# 供测试与外部脚本直接调用
def start_server(port: int = 8765) -> tuple[bool, str]:
    return runtime.start(port)


def stop_server() -> str:
    return runtime.stop()


def server_status() -> dict:
    return runtime.status()


def pump() -> int:
    return runtime.pump()


def request_pause() -> dict:
    """等价于侧边栏「请求暂停」按钮。"""
    return state.request_pause()


def resume() -> dict:
    """等价于侧边栏「恢复」按钮。协议里没有这个操作，Agent 调不到。"""
    return state.resume()


__all__ = [
    "ADDON_VERSION",
    "register",
    "unregister",
    "start_server",
    "stop_server",
    "server_status",
    "pump",
    "request_pause",
    "resume",
    "state",
]
