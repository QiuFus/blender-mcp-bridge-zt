"""3D 视口侧边栏面板：启停桥接、看状态。"""

from __future__ import annotations

import bpy

from ..blmcp import runtime, state


class BLMCP_OT_Start(bpy.types.Operator):
    bl_idname = "blmcp.start"
    bl_label = "启动桥接"
    bl_description = "在本机监听端口，等待外部 MCP 服务连接"

    def execute(self, context):
        scene = context.scene
        ok, message = runtime.start(port=int(scene.blmcp_port))
        self.report({"INFO"} if ok else {"ERROR"}, message)
        return {"FINISHED"} if ok else {"CANCELLED"}


class BLMCP_OT_Stop(bpy.types.Operator):
    bl_idname = "blmcp.stop"
    bl_label = "停止桥接"
    bl_description = "关闭端口并断开所有外部连接"

    def execute(self, context):
        message = runtime.stop()
        self.report({"INFO"}, message)
        return {"FINISHED"}


class BLMCP_PT_Panel(bpy.types.Panel):
    bl_label = "MCP Bridge"
    bl_idname = "BLMCP_PT_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "MCP Bridge"

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        info = runtime.status()
        pause = info["pause"]

        box = layout.box()
        row = box.row()
        row.label(text="状态", icon="DOT")
        row.label(text=pause["status"])

        if info["running"]:
            box.label(text=f"监听：127.0.0.1:{info['port']}", icon="LINKED")
            box.label(text=f"连接：{info['clients']} 个  |  已推帧：{pause['frames_sent']}")
            box.operator("blmcp.stop", icon="PAUSE")
        else:
            box.label(text="未启动", icon="UNLINKED")
            box.prop(scene, "blmcp_port")
            box.operator("blmcp.start", icon="PLAY")

        layout.separator()
        col = layout.column(align=True)
        col.label(text=f"最后被改对象：{pause['last_agent_object'] or '—'}")
        col.label(text="宿主页面默认端口 8766，由 MCP Server 提供")


CLASSES = (BLMCP_OT_Start, BLMCP_OT_Stop, BLMCP_PT_Panel)


def register() -> None:
    for cls in CLASSES:
        bpy.utils.register_class(cls)


def unregister() -> None:
    for cls in reversed(CLASSES):
        try:
            bpy.utils.unregister_class(cls)
        except (RuntimeError, ValueError):
            # 已被注销（例如热重载或异常退出），忽略即可
            pass
