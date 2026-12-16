"""插件侧的操作实现：全部在主线程执行，只读为主。

OPS 里的函数签名统一为 fn(params: dict) -> Any，异常用 BridgeError 表达。
"""

from __future__ import annotations

import base64
import time
from typing import Any, Callable

import bpy

from . import capture, protocol, state

ADDON_VERSION = "0.1.0"


def _scene():
    return bpy.context.scene


def _vec(value) -> list[float]:
    return [round(float(v), 6) for v in value]


def op_hello(params: dict) -> dict:
    return {
        "addon": "blender_mcp_bridge",
        "version": ADDON_VERSION,
        "protocol": protocol.PROTOCOL_VERSION,
        "blender": bpy.app.version_string,
        "background": bpy.app.background,
        "pid": __import__("os").getpid(),
    }


def op_ping(params: dict) -> dict:
    return {"pong": True, "time": time.time()}


def op_get_scene_state(params: dict) -> dict:
    scene = _scene()
    view_layer = bpy.context.view_layer
    active = view_layer.objects.active if view_layer else None
    return {
        "file": bpy.data.filepath,
        "dirty": bool(bpy.data.is_dirty),
        "frame": int(scene.frame_current),
        "frame_range": [int(scene.frame_start), int(scene.frame_end)],
        "fps": int(scene.render.fps),
        "engine": scene.render.engine,
        "camera": scene.camera.name if scene.camera else None,
        "object_count": len(bpy.data.objects),
        "selected": [obj.name for obj in bpy.context.selected_objects],
        "active": active.name if active else None,
        "mode": bpy.context.mode,
        "unit_scale": float(scene.unit_settings.scale_length),
        "collections": [
            {"name": child.name, "objects": len(child.objects)}
            for child in scene.collection.children
        ],
        "pause": state.snapshot(),
        "addon_version": ADDON_VERSION,
        "blender_version": bpy.app.version_string,
    }


def op_list_objects(params: dict) -> dict:
    wanted_type = (params.get("type") or "").upper()
    limit = int(params.get("limit") or 200)
    include_hidden = bool(params.get("include_hidden", True))

    objects = list(bpy.data.objects)
    if wanted_type:
        objects = [obj for obj in objects if obj.type == wanted_type]
    if not include_hidden:
        objects = [obj for obj in objects if not obj.hide_viewport]
    objects.sort(key=lambda obj: obj.name)

    items = []
    for obj in objects[: max(1, limit)]:
        try:
            visible = bool(obj.visible_get())
        except (RuntimeError, ReferenceError):
            visible = not obj.hide_viewport
        items.append(
            {
                "name": obj.name,
                "type": obj.type,
                "location": _vec(obj.location),
                "dimensions": _vec(obj.dimensions),
                "hide_viewport": bool(obj.hide_viewport),
                "hide_render": bool(obj.hide_render),
                "visible": visible,
            }
        )
    return {"total": len(objects), "returned": len(items), "objects": items}


def op_get_object(params: dict) -> dict:
    name = params.get("name")
    if not name:
        raise protocol.BridgeError("BAD_REQUEST", "get_object 需要 name 参数")
    obj = bpy.data.objects.get(name)
    if obj is None:
        raise protocol.BridgeError("NOT_FOUND", f"场景里没有名为 {name} 的对象")

    info: dict[str, Any] = {
        "name": obj.name,
        "type": obj.type,
        "location": _vec(obj.location),
        "rotation_mode": obj.rotation_mode,
        "rotation_euler": _vec(obj.rotation_euler),
        "scale": _vec(obj.scale),
        "dimensions": _vec(obj.dimensions),
        "parent": obj.parent.name if obj.parent else None,
        "collections": [collection.name for collection in obj.users_collection],
        "materials": [
            slot.material.name if slot.material else None for slot in obj.material_slots
        ],
        "modifiers": [{"name": mod.name, "type": mod.type} for mod in obj.modifiers],
        "hide_viewport": bool(obj.hide_viewport),
        "hide_render": bool(obj.hide_render),
        "data": obj.data.name if getattr(obj, "data", None) else None,
    }
    if obj.type == "MESH" and obj.data is not None:
        info["mesh"] = {
            "vertices": len(obj.data.vertices),
            "polygons": len(obj.data.polygons),
            "materials": [mat.name if mat else None for mat in obj.data.materials],
        }
    return info


def op_snapshot(params: dict) -> dict:
    width = int(params.get("width") or 640)
    height = int(params.get("height") or 480)
    quality = int(params.get("quality") or 75)
    started = time.perf_counter()
    timings: dict = {}
    data, out_w, out_h = capture.capture_jpeg(width, height, quality, timings)
    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
    return {
        "format": "jpeg",
        "width": out_w,
        "height": out_h,
        "requested_width": width,
        "requested_height": height,
        "bytes": len(data),
        "capture_ms": elapsed_ms,
        "timings": timings,
        "captured_at": time.time(),
        "image": base64.b64encode(data).decode("ascii"),
    }


def op_get_pause_state(params: dict) -> dict:
    payload = state.snapshot()
    payload["blender_version"] = bpy.app.version_string
    return payload


OPS: dict[str, Callable[[dict], Any]] = {
    protocol.OP_HELLO: op_hello,
    protocol.OP_PING: op_ping,
    protocol.OP_GET_SCENE_STATE: op_get_scene_state,
    protocol.OP_LIST_OBJECTS: op_list_objects,
    protocol.OP_GET_OBJECT: op_get_object,
    protocol.OP_SNAPSHOT: op_snapshot,
    protocol.OP_GET_PAUSE_STATE: op_get_pause_state,
}
