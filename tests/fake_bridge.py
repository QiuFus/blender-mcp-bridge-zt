"""假的 Blender 端：不启动 Blender 也能测 MCP Server。

用法：
    python tests/fake_bridge.py --port 8799
就绪时打印 `READY <端口>`（给定端口被占用会自动顺延，实际端口看这一行），
然后一直服务到被 Ctrl+C 或父进程杀掉。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sys
import time

# 1x1 的合法 JPEG，仅用于验证 base64 编解码与内容类型，不校验画面。
TINY_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQEAYABgAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRof"
    "Hh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAAB"
    "AAAAAAAAAAAAAAAAAAAACv/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AVN//2Q=="
)


FAKE_VERSION = "0.9.3"


def scene_state() -> dict:
    return {
        "file": FILE_STATE["filepath"] or "//fake.blend",
        "filepath": FILE_STATE["filepath"],
        "dirty": bool(FILE_STATE["dirty"]),
        "frame": 1,
        "frame_range": [1, 250],
        "fps": 24,
        "engine": "BLENDER_EEVEE",
        "camera": "Camera",
        "object_count": int(FILE_STATE["object_count"]),
        "selected": ["Cube"],
        "active": "Cube",
        "mode": "OBJECT",
        "unit_scale": 1.0,
        "collections": [{"name": "Collection", "objects": 2}],
        "pause": pause_state(),
        "addon_version": FAKE_VERSION,
        "blender_version": "5.3.1",
    }


def pause_state() -> dict:
    return {
        "phase": PAUSE["phase"],
        "status": PAUSE["phase"],
        "pause_requested": PAUSE["phase"] in ("PAUSE_REQUESTED", "PAUSED"),
        "paused": PAUSE["phase"] == "PAUSED",
        "pause_requested_at": None,
        "paused_at": None,
        "resumed_at": None,
        "inflight": PAUSE["inflight"],
        "inflight_ops": [],
        "writes_applied": PAUSE["writes_applied"],
        "writes_rejected": PAUSE["writes_rejected"],
        "last_write": PAUSE["last_write"],
        "last_agent_object": None,
        "clients": 1,
        "frames_sent": 0,
    }


# 假桥接里的「材质数据块库」：按名字复用，模拟真实侧 bpy.data.materials 的行为
MATERIALS: dict = {}


# 测试用可控相位：mcp 冒烟通过 _test_set_phase 直接摆位
PAUSE = {    "phase": "RUNNING",
    "inflight": 0,
    "writes_applied": 0,
    "writes_rejected": 0,
    "last_write": None,
}


def write_result(params: dict) -> dict:
    if PAUSE["phase"] in ("PAUSE_REQUESTED", "PAUSED"):
        PAUSE["writes_rejected"] += 1
        return {"ok": False, "error": {"code": "AI_PAUSED",
                                       "message": "用户已请求暂停：暂停期间不接受写操作"}}
    if params.get("rotation_deg") is not None and params.get("rotation_euler") is not None:
        return {"ok": False, "error": {
            "code": "BAD_REQUEST",
            "message": "rotation_euler 与 rotation_deg 只能给一个（弧度或度）"}}
    PAUSE["writes_applied"] += 1
    PAUSE["last_write"] = {"op": "set_object_transform", "ok": True, "applied": True}
    rotation_input = "none"
    if params.get("rotation_deg") is not None:
        rotation_input = "deg"
    elif params.get("rotation_euler") is not None:
        rotation_input = "rad"
    return {"ok": True, "result": {
        "object": params.get("name"),
        "applied": True,
        "relative": bool(params.get("relative", False)),
        "rotation_input": rotation_input,
        "rolled_back": False,
        "atomic": True,
        "before": {"location": [0, 0, 0]},
        "after": {"location": params.get("location") or [0, 0, 0]},
        "scene": {"changed": True, "before": "aaa", "after": "bbb"},
    }}


def code_result(params: dict) -> dict:
    code = params.get("code") or ""
    if PAUSE["phase"] in ("PAUSE_REQUESTED", "PAUSED"):
        PAUSE["writes_rejected"] += 1
        return {"ok": False, "error": {"code": "AI_PAUSED",
                                       "message": "用户已请求暂停：暂停期间不接受写操作"}}
    if "raise" in code:
        PAUSE["last_write"] = {"op": "execute_code", "ok": False, "applied": False}
        return {"ok": False, "error": {
            "code": "EXECUTE_FAILED",
            "message": "RuntimeError: fake",
            "applied": False,
            "rolled_back": False,
            "atomic": False,
            "undo_attempted": True,
            "scene": {"changed": True, "before": "aaa", "after": "bbb"},
        }}
    PAUSE["writes_applied"] += 1
    PAUSE["last_write"] = {"op": "execute_code", "ok": True, "applied": True}
    return {"ok": True, "result": {
        "applied": True,
        "rolled_back": False,
        "atomic": True,
        "result": "2",
        "output": "hi\n",
        "scene": {"changed": False, "before": "aaa", "after": "aaa"},
    }}


OBJECTS = [
    {"name": "Camera", "type": "CAMERA", "location": [0, -5, 2], "dimensions": [0, 0, 0],
     "hide_viewport": False, "hide_render": False, "visible": True, "modifiers": []},
    {"name": "Cube", "type": "MESH", "location": [0, 0, 0], "dimensions": [2, 2, 2],
     "hide_viewport": False, "hide_render": False, "visible": True, "modifiers": []},
]

PRIMITIVE_TYPES = ("cube", "sphere", "cylinder", "plane", "cone", "icosphere", "circle")
MODIFIER_TYPES = ("SUBSURF", "MIRROR", "ARRAY", "DECIMATE", "BEVEL", "BOOLEAN")
MODIFIER_KEYS = {
    "SUBSURF": ("levels", "render_levels", "quality", "use_limit_surface"),
    "MIRROR": ("use_axis", "use_bisect_axis", "merge_threshold", "use_clip"),
    "ARRAY": ("count", "use_relative_offset", "relative_offset_displace",
              "use_constant_offset", "constant_offset_displace"),
    "DECIMATE": ("ratio", "decimate_type"),
    "BEVEL": ("width", "segments", "limit_method", "angle_limit"),
    "BOOLEAN": ("operation", "solver", "object", "use_self", "use_hole_tolerant"),
}


def paused() -> bool:
    return PAUSE["phase"] in ("PAUSE_REQUESTED", "PAUSED")


def rejected(op: str) -> dict:
    PAUSE["writes_rejected"] += 1
    PAUSE["last_write"] = {"op": op, "ok": False, "applied": False, "rejected": True}
    return {"ok": False, "error": {"code": "AI_PAUSED",
                                   "message": "用户已请求暂停：暂停期间不接受写操作"}}


def find_object(name) -> dict | None:
    return next((item for item in OBJECTS if item["name"] == name), None)


def created_result(params: dict) -> dict:
    if paused():
        return rejected("create_primitive")
    kind = str(params.get("type") or "").lower()
    name = params.get("name")
    if kind not in PRIMITIVE_TYPES:
        return {"ok": False, "error": {"code": "BAD_REQUEST", "message": f"type 不支持：{kind}"}}
    if not name:
        return {"ok": False, "error": {"code": "BAD_REQUEST", "message": "create_primitive 需要 name"}}
    if find_object(name) is not None:
        return {"ok": False, "error": {"code": "NAME_EXISTS", "message": f"场景里已经有 {name}"}}
    scale = params.get("scale") or [1, 1, 1]
    if any(abs(float(v)) < 1e-9 for v in scale):
        return {"ok": False, "error": {"code": "BAD_REQUEST", "message": "scale 不能为 0"}}
    OBJECTS.append({"name": name, "type": "MESH", "location": params.get("location") or [0, 0, 0],
                    "dimensions": [2, 2, 2], "hide_viewport": False, "hide_render": False,
                    "visible": True, "modifiers": []})
    PAUSE["writes_applied"] += 1
    PAUSE["last_write"] = {"op": "create_primitive", "ok": True, "applied": True}
    return {"ok": True, "result": {
        "object": name, "type": "MESH", "primitive": kind, "applied": True,
        "rolled_back": False, "atomic": True,
        "location": params.get("location") or [0, 0, 0],
        "rotation_euler": params.get("rotation") or [0, 0, 0],
        "scale": scale,
        "vertices": 8, "edges": 12, "faces": 6,
        "params": params.get("params") or {},
        "scene": {"changed": True, "before": "aaa", "after": "bbb"},
    }}


def deleted_result(params: dict) -> dict:
    if paused():
        return rejected("delete_object")
    if params.get("names") is not None:
        raw = params.get("names")
        if not isinstance(raw, list) or not raw:
            return {"ok": False, "error": {"code": "BAD_REQUEST", "message": "names 必须是非空数组"}}
        if len(raw) > 500:
            return {"ok": False, "error": {"code": "BAD_REQUEST", "message": "names 一次最多 500 条",
                                            "received": len(raw), "limit": 500}}
        deleted, missing = [], []
        for name in raw:
            obj = find_object(name)
            if obj is None:
                missing.append(name)
            else:
                OBJECTS.remove(obj)
                deleted.append(name)
        if not deleted:
            return {"ok": False, "error": {"code": "NOT_FOUND", "message": "都不存在",
                                            "not_found": missing}}
        PAUSE["writes_applied"] += 1
        PAUSE["last_write"] = {"op": "delete_object", "ok": True, "applied": True}
        return {"ok": True, "result": {
            "deleted": deleted, "not_found": missing, "count": len(deleted),
            "remaining": len(OBJECTS), "applied": True, "rolled_back": False, "atomic": True,
            "scene": {"changed": True, "before": "aaa", "after": "bbb"},
        }}
    obj = find_object(params.get("name"))
    if obj is None:
        return {"ok": False, "error": {"code": "NOT_FOUND",
                                       "message": f"场景里没有名为 {params.get('name')} 的对象"}}
    if obj["type"] in ("CAMERA", "LIGHT") and not params.get("force"):
        return {"ok": False, "error": {"code": "REQUIRES_FORCE",
                                        "message": f"{obj['name']} 是 {obj['type']}，需要 force=true"}}
    OBJECTS.remove(obj)
    PAUSE["writes_applied"] += 1
    PAUSE["last_write"] = {"op": "delete_object", "ok": True, "applied": True}
    return {"ok": True, "result": {
        "object": obj["name"], "type": obj["type"], "applied": True, "deleted": True,
        "rolled_back": False, "atomic": True,
        "scene": {"changed": True, "before": "aaa", "after": "bbb"},
    }}


def material_result(params: dict) -> dict:
    if paused():
        return rejected("set_material_color")
    obj = find_object(params.get("name"))
    if obj is None:
        return {"ok": False, "error": {"code": "NOT_FOUND", "message": f"场景里没有 {params.get('name')}"}}
    if obj["type"] != "MESH":
        return {"ok": False, "error": {"code": "BAD_REQUEST",
                                        "message": f"{obj['type']} 没有材质槽"}}
    color = params.get("color")
    if not isinstance(color, (list, tuple)) or len(color) not in (3, 4):
        return {"ok": False, "error": {"code": "BAD_REQUEST", "message": "color 必须是 3 或 4 个数字"}}
    PAUSE["writes_applied"] += 1
    PAUSE["last_write"] = {"op": "set_material_color", "ok": True, "applied": True}
    # 真实桥接按名字复用材质数据块（否则每次都多一个 .001），假桥接照样模拟
    wanted = params.get("material") or f"{obj['name']}_Material"
    reused = wanted in MATERIALS
    if not reused:
        MATERIALS[wanted] = [0.8, 0.8, 0.8, 1.0]
    before = list(MATERIALS[wanted])
    MATERIALS[wanted] = [round(float(v), 6) for v in list(color)] + ([1.0] if len(color) == 3 else [])
    return {"ok": True, "result": {
        "object": obj["name"], "material": wanted,
        "created": not reused, "reused": reused, "rebound_to_slot": False,
        "applied": True, "rolled_back": False, "atomic": True,
        "before": {"diffuse_color": before},
        "after": {"diffuse_color": MATERIALS[wanted]},
        "scene": {"changed": False, "before": "aaa", "after": "aaa"},
    }}


def modifier_result(params: dict) -> dict:
    if paused():
        return rejected("add_modifier")
    obj = find_object(params.get("name"))
    if obj is None:
        return {"ok": False, "error": {"code": "NOT_FOUND", "message": f"场景里没有 {params.get('name')}"}}
    native = str(params.get("type") or "").upper()
    if native not in MODIFIER_TYPES:
        return {"ok": False, "error": {"code": "BAD_REQUEST",
                                        "message": f"只支持 {list(MODIFIER_TYPES)}"}}
    mod_name = params.get("modifier_name") or native.title()
    if any(item["name"] == mod_name for item in obj["modifiers"]):
        return {"ok": False, "error": {"code": "MODIFIER_EXISTS", "message": f"已有 {mod_name}"}}
    obj["modifiers"].append({"name": mod_name, "type": native})
    PAUSE["writes_applied"] += 1
    PAUSE["last_write"] = {"op": "add_modifier", "ok": True, "applied": True}
    return {"ok": True, "result": {
        "object": obj["name"], "modifier": mod_name, "type": native, "applied": True,
        "rolled_back": False, "atomic": True, "params": params.get("params") or {},
        "scene": {"changed": False, "before": "aaa", "after": "aaa"},
    }}


def remove_modifier_result(params: dict) -> dict:
    if paused():
        return rejected("remove_modifier")
    obj = find_object(params.get("name"))
    if obj is None:
        return {"ok": False, "error": {"code": "NOT_FOUND",
                                        "message": f"场景里没有 {params.get('name')}"}}
    modifier_name = params.get("modifier")
    mod = next((item for item in obj["modifiers"] if item["name"] == modifier_name), None)
    if mod is None:
        existing = [item["name"] for item in obj["modifiers"]]
        return {"ok": False, "error": {"code": "NOT_FOUND",
                                        "message": f"没有名为 {modifier_name} 的修改器",
                                        "modifiers": existing}}
    mod_type = mod["type"]
    obj["modifiers"].remove(mod)
    PAUSE["writes_applied"] += 1
    PAUSE["last_write"] = {"op": "remove_modifier", "ok": True, "applied": True}
    remaining = [{"name": item["name"], "type": item["type"],
                  "show_viewport": bool(item.get("show_viewport", True)),
                  "show_render": bool(item.get("show_render", True))}
                 for item in obj["modifiers"]]
    return {"ok": True, "result": {
        "object": obj["name"], "modifier": modifier_name, "type": mod_type,
        "remaining": remaining, "remaining_count": len(remaining),
        "applied": True, "rolled_back": False, "atomic": True,
        "scene": {"changed": True, "before": "aaa", "after": "bbb"},
    }}


def modifier_param_result(params: dict) -> dict:
    if paused():
        return rejected("set_modifier_param")
    obj = find_object(params.get("name"))
    if obj is None:
        return {"ok": False, "error": {"code": "NOT_FOUND", "message": f"场景里没有 {params.get('name')}"}}
    mod = next((item for item in obj["modifiers"] if item["name"] == params.get("modifier")), None)
    if mod is None:
        return {"ok": False, "error": {"code": "NOT_FOUND",
                                        "message": f"没有名为 {params.get('modifier')} 的修改器"}}
    raw = params.get("params")
    if not isinstance(raw, dict) or not raw:
        return {"ok": False, "error": {"code": "BAD_REQUEST", "message": "params 必须是非空对象"}}
    allowed = tuple(MODIFIER_KEYS[mod["type"]]) + ("show_viewport", "show_render")
    unknown = [key for key in raw if key not in allowed]
    if unknown:
        return {"ok": False, "error": {"code": "BAD_REQUEST",
                                        "message": f"{mod['type']} 不支持这些参数：{unknown}",
                                        "supported": list(allowed)}}
    for key in ("show_viewport", "show_render"):
        if key in raw:
            if not isinstance(raw[key], bool):
                return {"ok": False, "error": {"code": "BAD_REQUEST",
                                                "message": f"{key} 必须是布尔值"}}
            mod[key] = raw[key]
    PAUSE["writes_applied"] += 1
    PAUSE["last_write"] = {"op": "set_modifier_param", "ok": True, "applied": True}
    return {"ok": True, "result": {
        "object": obj["name"], "modifier": mod["name"], "type": mod["type"], "applied": True,
        "rolled_back": False, "atomic": True, "before": {}, "after": raw,
        "show_viewport": bool(mod.get("show_viewport", True)),
        "show_render": bool(mod.get("show_render", True)),
        "scene": {"changed": False, "before": "aaa", "after": "aaa"},
    }}

def shading_result(params: dict) -> dict:
    if paused():
        return rejected("set_shading")
    obj = find_object(params.get("name"))
    if obj is None:
        return {"ok": False, "error": {"code": "NOT_FOUND", "message": f"场景里没有 {params.get('name')}"}}
    if obj["type"] != "MESH":
        return {"ok": False, "error": {"code": "BAD_REQUEST",
                                        "message": f"{obj['type']} 不能改着色"}}
    mode = str(params.get("mode") or "smooth").lower()
    if mode not in ("smooth", "flat"):
        return {"ok": False, "error": {"code": "BAD_REQUEST", "message": "mode 必须是 smooth/flat"}}
    angle = params.get("auto_smooth_angle")
    if angle is not None and mode == "flat":
        return {"ok": False, "error": {"code": "BAD_REQUEST",
                                        "message": "mode=flat 与 auto_smooth_angle 互斥"}}
    auto = {"method": "none", "angle_deg": None}
    if angle is not None:
        # 真桥接里自动平滑会落一个 Smooth by Angle（NODES）修改器，假桥接照样模拟
        mod = next((item for item in obj["modifiers"]
                    if item["name"] == "Smooth by Angle"), None)
        if mod is None:
            mod = {"name": "Smooth by Angle", "type": "NODES",
                   "node_group": "Smooth by Angle"}
            obj["modifiers"].append(mod)
        auto = {"method": "modifier", "modifier": "Smooth by Angle",
                "modifier_type": "NODES", "node_group": "Smooth by Angle",
                "angle_deg": float(angle)}
    PAUSE["writes_applied"] += 1
    PAUSE["last_write"] = {"op": "set_shading", "ok": True, "applied": True}
    return {"ok": True, "result": {
        "object": obj["name"], "mode": mode, "auto_smooth": auto,
        "modifiers": list(obj["modifiers"]), "applied": True,
        "rolled_back": False, "atomic": True,
        "polygons_smooth": 6 if mode == "smooth" else 0, "polygons_total": 6,
        "vertices": 8, "faces": 6,
        "scene": {"changed": True, "before": "aaa", "after": "bbb"},
    }}


def duplicate_result(params: dict) -> dict:
    if paused():
        return rejected("duplicate_object")
    obj = find_object(params.get("name"))
    if obj is None:
        return {"ok": False, "error": {"code": "NOT_FOUND", "message": f"场景里没有 {params.get('name')}"}}
    new_name = params.get("new_name")
    if not new_name:
        return {"ok": False, "error": {"code": "BAD_REQUEST", "message": "需要 new_name"}}
    if find_object(new_name) is not None:
        return {"ok": False, "error": {"code": "NAME_EXISTS", "message": f"已有 {new_name}"}}
    copy = dict(obj)
    copy["name"] = new_name
    for key in ("location", "rotation", "scale"):
        if params.get(key) is not None:
            copy["location" if key != "rotation" else "rotation_euler"] = params[key]
    OBJECTS.append(copy)
    PAUSE["writes_applied"] += 1
    PAUSE["last_write"] = {"op": "duplicate_object", "ok": True, "applied": True}
    return {"ok": True, "result": {
        "name": new_name, "object": new_name, "source": obj["name"],
        "type": "MESH", "linked": bool(params.get("linked")),
        "location": params.get("location") or [0, 0, 0],
        "mesh": {"vertices": 8, "polygons": 6, "materials": []},
        "applied": True, "rolled_back": False, "atomic": True,
        "scene": {"changed": True, "before": "aaa", "after": "bbb"},
    }}


def rename_result(params: dict) -> dict:
    if paused():
        return rejected("rename_object")
    obj = find_object(params.get("old_name"))
    if obj is None:
        return {"ok": False, "error": {"code": "NOT_FOUND", "message": "旧名不存在"}}
    new_name = params.get("new_name")
    if not new_name:
        return {"ok": False, "error": {"code": "BAD_REQUEST", "message": "需要 new_name"}}
    if find_object(new_name) is not None and new_name != params.get("old_name"):
        return {"ok": False, "error": {"code": "NAME_EXISTS", "message": f"已有 {new_name}"}}
    obj["name"] = new_name
    PAUSE["writes_applied"] += 1
    PAUSE["last_write"] = {"op": "rename_object", "ok": True, "applied": True}
    return {"ok": True, "result": {
        "object": new_name, "old_name": params.get("old_name"), "new_name": new_name,
        "changed": True, "applied": True, "rolled_back": False, "atomic": True,
        "scene": {"changed": True, "before": "aaa", "after": "bbb"},
    }}


def select_result(params: dict) -> dict:
    if paused():
        return rejected("select_objects")
    names = params.get("names")
    if not isinstance(names, list) or not names:
        return {"ok": False, "error": {"code": "BAD_REQUEST", "message": "names 必须是非空数组"}}
    mode = str(params.get("mode") or "replace").lower()
    if mode not in ("replace", "add"):
        return {"ok": False, "error": {"code": "BAD_REQUEST", "message": "mode 不合法"}}
    found = [name for name in names if find_object(name) is not None]
    missing = [name for name in names if find_object(name) is None]
    PAUSE["writes_applied"] += 1
    PAUSE["last_write"] = {"op": "select_objects", "ok": True, "applied": True}
    return {"ok": True, "result": {
        "selected": found, "not_found": missing, "count": len(found), "mode": mode,
        "active": found[-1] if found else None,
        "applied": True, "rolled_back": False, "atomic": True,
        "scene": {"changed": False, "before": "aaa", "after": "aaa"},
    }}


def parent_result(params: dict) -> dict:
    if paused():
        return rejected("set_parent")
    child = find_object(params.get("child"))
    if child is None:
        return {"ok": False, "error": {"code": "NOT_FOUND", "message": "child 不存在"}}
    parent_name = params.get("parent")
    parent = find_object(parent_name) if parent_name else None
    if parent_name and parent is None:
        return {"ok": False, "error": {"code": "NOT_FOUND", "message": "parent 不存在"}}
    PAUSE["writes_applied"] += 1
    PAUSE["last_write"] = {"op": "set_parent", "ok": True, "applied": True}
    return {"ok": True, "result": {
        "child": child["name"], "parent": parent["name"] if parent else None,
        "keep_transform": bool(params.get("keep_transform", True)),
        "world_before": [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1],
        "world_after": [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1],
        "applied": True, "rolled_back": False, "atomic": True,
        "scene": {"changed": False, "before": "aaa", "after": "aaa"},
    }}


def visibility_result(params: dict) -> dict:
    if paused():
        return rejected("set_visibility")
    name = params.get("name")
    names = params.get("names")
    if name and names:
        return {"ok": False, "error": {"code": "BAD_REQUEST",
                                        "message": "name 与 names 只能给一个"}}
    if names is not None:
        if not isinstance(names, list) or not names:
            return {"ok": False, "error": {"code": "BAD_REQUEST",
                                            "message": "names 必须是非空数组"}}
        if len(names) > 500:
            return {"ok": False, "error": {"code": "BAD_REQUEST",
                                            "message": f"names 最多 500 条（收到 {len(names)}）"}}
        targets = list(names)
    else:
        targets = [name]
    hide_viewport = params.get("hide_viewport")
    hide_render = params.get("hide_render")
    if hide_viewport is None and hide_render is None:
        return {"ok": False, "error": {"code": "BAD_REQUEST",
                                        "message": "hide_viewport 与 hide_render 至少给一个"}}
    changed, missing = [], []
    for target in targets:
        obj = find_object(target)
        if obj is None:
            missing.append(target)
            continue
        if hide_viewport is not None:
            obj["hide_viewport"] = bool(hide_viewport)
        if hide_render is not None:
            obj["hide_render"] = bool(hide_render)
        changed.append({"name": obj["name"], "hide_viewport": bool(obj["hide_viewport"]),
                        "hide_render": bool(obj["hide_render"])})
    if not changed:
        return {"ok": False, "error": {"code": "NOT_FOUND", "message": "都不存在",
                                        "not_found": missing}}
    PAUSE["writes_applied"] += 1
    PAUSE["last_write"] = {"op": "set_visibility", "ok": True, "applied": True}
    return {"ok": True, "result": {
        "objects": changed, "changed": [item["name"] for item in changed],
        "not_found": missing, "count": len(changed),
        "applied": True, "rolled_back": False, "atomic": True,
        "scene": {"changed": False, "before": "aaa", "after": "aaa"},
    }}


def view_result(params: dict) -> dict:
    preset = str(params.get("preset") or "").lower()
    axes = {"front": "FRONT", "back": "BACK", "left": "LEFT", "right": "RIGHT",
            "top": "TOP", "bottom": "BOTTOM"}
    free_keys = ("azimuth", "elevation", "distance", "target")
    free_given = [key for key in free_keys if params.get(key) is not None]
    if preset and free_given:
        return {"ok": False, "error": {"code": "BAD_REQUEST",
                                        "message": "preset 与自由机位参数互斥"}}
    if preset:
        if preset not in axes:
            return {"ok": False, "error": {"code": "BAD_REQUEST",
                                            "message": f"preset 不合法：{preset}",
                                            "received": params.get("preset")}}
        return {"ok": True, "result": {
            "mode": "preset", "preset": preset, "axis": axes[preset],
            "frame_all": bool(params.get("frame_all", True)),
            "region": {"width": 640, "height": 480},
        }}
    missing = [key for key in ("azimuth", "elevation", "distance")
               if params.get(key) is None]
    if missing:
        return {"ok": False, "error": {"code": "BAD_REQUEST",
                                        "message": f"自由机位需要 {missing}"}}
    target = params.get("target")
    if isinstance(target, str) and find_object(target) is None:
        return {"ok": False, "error": {"code": "NOT_FOUND",
                                        "message": f"target 对象不存在：{target}"}}
    return {"ok": True, "result": {
        "mode": "free", "azimuth": float(params["azimuth"]),
        "elevation": float(params["elevation"]), "distance": float(params["distance"]),
        "target": target if isinstance(target, list) else [0.0, 0.0, 0.0],
        "target_name": target if isinstance(target, str) else None,
        "view_distance": float(params["distance"]), "frame_all": False,
        "region": {"width": 640, "height": 480},
    }}


def viewport_shading_result(params: dict) -> dict:
    keys = ("light", "color_type", "show_cavity", "show_shadows", "show_specular_highlight")
    given = [key for key in keys if params.get(key) is not None]
    if not given:
        return {"ok": False, "error": {"code": "BAD_REQUEST",
                                        "message": "至少要给一个视口 shading 参数"}}
    allowed = {"light": ("STUDIO", "MATCAP", "FLAT"),
               "color_type": ("MATERIAL", "OBJECT", "RANDOM", "VERTEX", "TEXTURE", "SINGLE")}
    for key in ("light", "color_type"):
        raw = params.get(key)
        if raw is not None and str(raw).upper() not in allowed[key]:
            return {"ok": False, "error": {"code": "BAD_REQUEST",
                                            "message": f"{key} 不合法：{raw}",
                                            "received": raw}}
    before = {key: ("STUDIO" if key == "light" else "MATERIAL" if key == "color_type"
                    else False) for key in keys}
    after = dict(before)
    for key in given:
        after[key] = str(params[key]).upper() if key in ("light", "color_type") else params[key]
    return {"ok": True, "result": {
        "before": before, "after": after, "changed": sorted(given),
        "applied": True, "rolled_back": False, "atomic": True,
        "region": {"width": 640, "height": 480},
    }}


# --frame-bytes 设成大于 0 时，把帧填充到这个体量，用来压 StreamReader 的行上限。
FRAME_PAYLOAD = TINY_JPEG


def snapshot(params: dict) -> dict:
    width = int(params.get("width") or 640)
    height = int(params.get("height") or 480)
    return {
        "format": "jpeg",
        "width": width,
        "height": height,
        "bytes": len(FRAME_PAYLOAD),
        "capture_ms": 12.5,
        "captured_at": time.time(),
        "image": base64.b64encode(FRAME_PAYLOAD).decode("ascii"),
    }


async def push_frames(writer: asyncio.StreamWriter) -> None:
    for seq in range(1, 4):
        await asyncio.sleep(0.05)
        message = {
            "event": "frame",
            "seq": seq,
            "data": snapshot({"width": 320, "height": 240}),
            "pause": pause_state(),
        }
        writer.write(json.dumps(message).encode("utf-8") + b"\n")
        await writer.drain()


def output_result(params: dict, suffix: str, op: str) -> dict:
    """模拟 save_blend / export_glb：白名单规则跟真插件一致，只是不真写文件。"""
    if paused():
        return rejected(op)
    roots = params.get("roots") or []
    if not roots:
        return {"ok": False, "error": {"code": "BAD_REQUEST", "message": "没有配置保存白名单"}}
    path = str(params.get("path") or "")
    if not path:
        return {"ok": False, "error": {"code": "BAD_REQUEST", "message": "path 必须是非空字符串"}}
    if ".." in path.replace("\\", "/").split("/"):
        return {"ok": False, "error": {"code": "BAD_REQUEST", "message": f"path 里不允许出现 ..（{path}）"}}
    if not path.lower().endswith(suffix):
        return {"ok": False, "error": {"code": "BAD_REQUEST", "message": f"path 必须以 {suffix} 结尾（{path}）"}}
    lowered = os.path.normcase(os.path.abspath(path))
    if not any(lowered.startswith(os.path.normcase(os.path.abspath(r))) for r in roots):
        return {"ok": False, "error": {"code": "PATH_NOT_ALLOWED",
                                       "message": f"{path} 不在保存白名单里：{roots}"}}
    PAUSE["writes_applied"] += 1
    PAUSE["last_write"] = {"op": op, "ok": True, "applied": True}
    return {"ok": True, "result": {
        "path": path, "bytes": 4096, "size": "4.0 KB", "applied": True,
        "rolled_back": False, "atomic": True,
        "selection": bool(params.get("selection")),
        "scene": {"changed": False, "before": "aaa", "after": "aaa"},
    }}


# 假桥接眼里的「当前文件」：open_blend 会把这三个字段换掉，真插件也一样
FILE_STATE = {"filepath": "", "dirty": False, "object_count": len(OBJECTS)}
# open_blend 成功后「装载进来」的对象数，与默认场景（len(OBJECTS)）不同，好让测试看出换了内容
LOADED_OBJECT_COUNT = 9


def open_result(params: dict) -> dict:
    """模拟 open_blend：白名单 + 存在性 + dirty 闸，规则跟真插件 paths.validate_load_path 一致。"""
    if paused():
        return rejected("open_blend")
    roots = params.get("roots") or []
    if not roots:
        return {"ok": False, "error": {"code": "BAD_REQUEST", "message": "没有配置白名单"}}
    path = str(params.get("path") or "")
    if not os.path.isabs(path):
        return {"ok": False, "error": {"code": "BAD_REQUEST",
                                       "message": f"path 必须是绝对路径（{path}）"}}
    if ".." in path.replace("\\", "/").split("/"):
        return {"ok": False, "error": {"code": "BAD_REQUEST", "message": f"path 里不允许出现 ..（{path}）"}}
    if not path.lower().endswith(".blend"):
        return {"ok": False, "error": {"code": "BAD_REQUEST", "message": f"path 必须以 .blend 结尾（{path}）"}}
    if not os.path.isfile(path):
        return {"ok": False, "error": {"code": "NOT_FOUND", "message": f"文件不存在：{path}"}}
    lowered = os.path.normcase(os.path.abspath(path))
    if not any(lowered.startswith(os.path.normcase(os.path.abspath(r))) for r in roots):
        return {"ok": False, "error": {"code": "PATH_NOT_ALLOWED",
                                       "message": f"{path} 不在白名单里：{roots}"}}
    if FILE_STATE["dirty"] and not params.get("force"):
        return {"ok": False, "error": {
            "code": "DIRTY_FILE",
            "message": "当前场景有未保存的修改；确认要丢掉就传 force=True",
            "applied": False,
            "is_dirty": True,
            "dirty_source": "is_dirty",
            "dirty_since_save": False,
            "filepath": FILE_STATE["filepath"],
            "object_count": FILE_STATE["object_count"],
            "hint_force": True,
        }}
    previous = dict(FILE_STATE)
    FILE_STATE.update({"filepath": path, "dirty": False, "object_count": LOADED_OBJECT_COUNT})
    PAUSE["writes_applied"] += 1
    PAUSE["last_write"] = {"op": "open_blend", "ok": True, "applied": True}
    return {"ok": True, "result": {
        "path": path, "bytes": 4096, "size": "4.0 KB",
        "applied": True, "rolled_back": False, "atomic": False,
        "force": bool(params.get("force")),
        "previous_file": previous["filepath"],
        "previous_dirty": previous["dirty"],
        "previous_object_count": previous["object_count"],
        "filepath": path, "filepath_matches": True,
        "object_count": LOADED_OBJECT_COUNT,
        "objects": [f"Loaded_{i}" for i in range(LOADED_OBJECT_COUNT)],
        "objects_truncated": False,
        "dirty": False,
        "dirty_source": "none",
        "is_dirty": False,
        "dirty_since_save": False,
        "addon_version": FAKE_VERSION,
        "blender_version": "5.3.1",
        "pump": {"timer_registered": True, "timer_interval": 0.02, "server_running": True},
        "self_check": {"ok": True, "filepath_matches": True,
                       "objects_readable": LOADED_OBJECT_COUNT, "scenes_readable": 1,
                       "timer_registered": True, "addon_version": FAKE_VERSION},
    }}


async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        writer.write(
            json.dumps({"event": "hello", "addon": "blender_mcp_bridge", "version": FAKE_VERSION,
                        "protocol": 1}).encode("utf-8") + b"\n"
        )
        await writer.drain()
        while True:
            line = await reader.readline()
            if not line:
                break
            request = json.loads(line.decode("utf-8"))
            op = request.get("op")
            request_id = request.get("id")
            params = request.get("params") or {}

            if op == "subscribe":
                payload = {"id": request_id, "ok": True, "result": {"subscribed": True}}
                asyncio.create_task(push_frames(writer))
            elif op == "unsubscribe":
                payload = {"id": request_id, "ok": True, "result": {"subscribed": False}}
            elif op == "request_pause":
                PAUSE["phase"] = "PAUSE_REQUESTED" if PAUSE["inflight"] else "PAUSED"
                payload = {"id": request_id, "ok": True, "result": pause_state()}
            elif op == "_test_set_phase":
                # 测试专用：直接摆相位（inflight 用来制造 PAUSE_REQUESTED / PAUSED 的区别）
                PAUSE["phase"] = str(params.get("phase") or "RUNNING")
                PAUSE["inflight"] = int(params.get("inflight") or 0)
                payload = {"id": request_id, "ok": True, "result": pause_state()}
            elif op == "set_object_transform":
                payload = {"id": request_id, **write_result(params)}
            elif op == "execute_code":
                payload = {"id": request_id, **code_result(params)}
            elif op == "create_primitive":
                payload = {"id": request_id, **created_result(params)}
            elif op == "delete_object":
                payload = {"id": request_id, **deleted_result(params)}
            elif op == "duplicate_object":
                payload = {"id": request_id, **duplicate_result(params)}
            elif op == "rename_object":
                payload = {"id": request_id, **rename_result(params)}
            elif op == "select_objects":
                payload = {"id": request_id, **select_result(params)}
            elif op == "set_parent":
                payload = {"id": request_id, **parent_result(params)}
            elif op == "set_visibility":
                payload = {"id": request_id, **visibility_result(params)}
            elif op == "set_view":
                payload = {"id": request_id, **view_result(params)}
            elif op == "set_viewport_shading":
                payload = {"id": request_id, **viewport_shading_result(params)}
            elif op == "set_material_color":
                payload = {"id": request_id, **material_result(params)}
            elif op == "add_modifier":
                payload = {"id": request_id, **modifier_result(params)}
            elif op == "set_modifier_param":
                payload = {"id": request_id, **modifier_param_result(params)}
            elif op == "remove_modifier":
                payload = {"id": request_id, **remove_modifier_result(params)}
            elif op == "set_shading":
                payload = {"id": request_id, **shading_result(params)}
            elif op == "save_blend":
                payload = {"id": request_id, **output_result(params, ".blend", "save_blend")}
            elif op == "export_glb":
                payload = {"id": request_id, **output_result(params, ".glb", "export_glb")}
            elif op == "open_blend":
                payload = {"id": request_id, **open_result(params)}
            elif op == "_test_set_file":
                # 测试专用：直接摆当前文件状态（filepath / dirty / object_count）
                FILE_STATE["filepath"] = str(params.get("filepath") or "")
                FILE_STATE["dirty"] = bool(params.get("dirty"))
                if params.get("object_count") is not None:
                    FILE_STATE["object_count"] = int(params["object_count"])
                payload = {"id": request_id, "ok": True, "result": dict(FILE_STATE)}
            elif op == "get_scene_state":
                payload = {"id": request_id, "ok": True, "result": scene_state()}
            elif op == "get_pause_state":
                payload = {"id": request_id, "ok": True, "result": pause_state()}
            elif op == "list_objects":
                payload = {"id": request_id, "ok": True,
                           "result": {"total": len(OBJECTS), "returned": len(OBJECTS), "objects": OBJECTS}}
            elif op == "get_object":
                name = params.get("name")
                if name == "Cube":
                    payload = {"id": request_id, "ok": True, "result": {
                        "name": "Cube", "type": "MESH", "location": [0, 0, 0],
                        "rotation_mode": "XYZ", "rotation_euler": [0, 0, 0], "scale": [1, 1, 1],
                        "dimensions": [2, 2, 2], "parent": None, "collections": ["Collection"],
                        "materials": [], "modifiers": [], "hide_viewport": False,
                        "hide_render": False, "data": "Cube",
                        "mesh": {"vertices": 8, "polygons": 6, "materials": []},
                    }}
                else:
                    payload = {"id": request_id, "ok": False,
                               "error": {"code": "NOT_FOUND", "message": f"场景里没有名为 {name} 的对象"}}
            elif op == "snapshot":
                payload = {"id": request_id, "ok": True, "result": snapshot(params)}
            else:
                payload = {"id": request_id, "ok": False,
                           "error": {"code": "UNKNOWN_OP", "message": f"未知操作：{op}"}}
            writer.write(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
            await writer.drain()
    except (ConnectionResetError, BrokenPipeError):
        pass
    finally:
        try:
            writer.close()
        except OSError:
            pass


async def main(port: int, span: int = 20) -> int:
    """先试给定端口，被占用就顺延；stdout 只打印 `READY <实际端口>`。"""
    last_error: Exception | None = None
    for candidate in range(port, port + span):
        try:
            server = await asyncio.start_server(handle, "127.0.0.1", candidate)
        except OSError as exc:
            last_error = exc
            if candidate == port:
                print(f"端口 {port} 被占用（{exc}），尝试顺延", file=sys.stderr, flush=True)
            continue
        if candidate != port:
            print(f"已顺延到 {candidate}", file=sys.stderr, flush=True)
        print(f"READY {candidate}", flush=True)
        async with server:
            await server.serve_forever()
        return 0
    print(f"FAIL {port}..{port + span - 1} 全部被占用（{last_error}）", flush=True)
    return 2


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8799)
    parser.add_argument(
        "--port-span",
        type=int,
        default=20,
        help="端口被占用时向后顺延的次数",
    )
    parser.add_argument(
        "--frame-bytes",
        type=int,
        default=0,
        help="把每帧填充到约这么多字节（>0 时用于压测行上限）",
    )
    parser.add_argument(
        "--phase",
        default="RUNNING",
        choices=["RUNNING", "PAUSE_REQUESTED", "PAUSED"],
        help="启动时的暂停相位，用来复现「新起 server 首调 bridge_status 报错相位」",
    )
    parser.add_argument(
        "--extra-object",
        default="",
        help="再挂一个该名字的 MESH 对象（用来验证中文对象名经 stdio 往返不乱码）",
    )
    args = parser.parse_args()
    PAUSE["phase"] = args.phase
    if args.extra_object:
        OBJECTS.append({
            "name": args.extra_object,
            "type": "MESH",
            "location": [3.0, 0.0, 0.0],
            "dimensions": [1.0, 1.0, 1.0],
            "hide_viewport": False,
            "hide_render": False,
            "visible": True,
        })
    if args.frame_bytes > len(TINY_JPEG):
        FRAME_PAYLOAD = TINY_JPEG + b"\x00" * (args.frame_bytes - len(TINY_JPEG))
    sys.exit(asyncio.run(main(args.port, args.port_span)))
