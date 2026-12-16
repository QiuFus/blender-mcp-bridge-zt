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


class BLMCP_OT_RequestPause(bpy.types.Operator):
    bl_idname = "blmcp.request_pause"
    bl_label = "请求暂停"
    bl_description = "让 Agent 停下：正在跑的那次调用会跑完，之后不再接受新的写操作"

    def execute(self, context):
        snapshot = state.request_pause()
        self.report({"INFO"}, f"已请求暂停（{snapshot['phase']}）")
        return {"FINISHED"}


class BLMCP_OT_Resume(bpy.types.Operator):
    bl_idname = "blmcp.resume"
    bl_label = "恢复"
    bl_description = "解除暂停。只有人能点这个按钮，Agent 侧没有任何协议能恢复"

    def execute(self, context):
        snapshot = state.resume()
        self.report({"INFO"}, f"已恢复（{snapshot['phase']}）")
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
        handles = layout.box()
        handles.label(text="暂停交接", icon="HAND")
        if pause["phase"] == state.PHASE_PAUSED:
            handles.label(text="已暂停：Agent 的写操作会被拒绝", icon="PAUSE")
        elif pause["phase"] == state.PHASE_PAUSE_REQUESTED:
            handles.label(
                text=f"等手上的写操作跑完（{pause['inflight']} 个）", icon="SORTTIME"
            )
        else:
            handles.label(text="Agent 可写", icon="CHECKMARK")
        if pause["pause_requested"]:
            handles.operator("blmcp.resume", icon="PLAY")
        else:
            handles.operator("blmcp.request_pause", icon="PAUSE")
        if pause["last_write"]:
            last = pause["last_write"]
            verdict = "已应用" if last.get("ok") else f"未应用（{last.get('code') or '失败'}）"
            handles.label(text=f"最近写：{last.get('op')} / {verdict}")

        layout.separator()
        col = layout.column(align=True)
        col.label(text=f"最后被改对象：{pause['last_agent_object'] or '—'}")
        col.label(text="宿主页面默认端口 8766，由 MCP Server 提供")


CLASSES = (
    BLMCP_OT_Start,
    BLMCP_OT_Stop,
    BLMCP_OT_RequestPause,
    BLMCP_OT_Resume,
    BLMCP_PT_Panel,
)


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
