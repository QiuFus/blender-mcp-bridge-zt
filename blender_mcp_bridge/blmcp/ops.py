"""插件侧的操作实现：全部在主线程执行，只读为主。

OPS 里的函数签名统一为 fn(params: dict) -> Any，异常用 BridgeError 表达。
"""

from __future__ import annotations

import base64
import contextlib
import io
import math
import os
import time
from typing import Any, Callable

import bpy
from mathutils import Vector

from . import capture, fingerprint, paths, protocol, state

ADDON_VERSION = "0.9.4"

# ---- dirty 的两本账 -------------------------------------------------------
# 所有写操作走 bmesh / 属性直赋，**绕过 undo 系统**，所以 `bpy.data.is_dirty` 一直是 False
# （真机实测：bmesh 建完对象 + view_layer.update() 之后仍 False，只有 ed.undo_push 之后才 True）。
# 只信 is_dirty 会有两个后果：agent 建的东西能被 open_blend 静默丢掉；用户的 Ctrl+Z 也撤不回来。
# 因此：①写成功必须进 undo 栈；②另记一本自己的账，dirty = is_dirty or dirty_since_save。
_DIRTY = {"since_save": False}


def _mark_dirty() -> None:
    _DIRTY["since_save"] = True


def _clear_dirty() -> None:
    _DIRTY["since_save"] = False


def dirty_facts() -> dict:
    """dirty 的四个事实：合起来的判断、来源、以及两本账各自的值。

    `dirty_source`：`own`（只有自记账）/ `is_dirty`（只有 Blender 的旗标）/
    `both` / `none`。分开报是为了下次出问题能一眼判是「is_dirty 没刷新」还是「我们的账没记」。
    """
    ui_dirty = bool(bpy.data.is_dirty)
    own = bool(_DIRTY["since_save"])
    if own and ui_dirty:
        source = "both"
    elif own:
        source = "own"
    elif ui_dirty:
        source = "is_dirty"
    else:
        source = "none"
    return {
        "dirty": ui_dirty or own,
        "dirty_source": source,
        "is_dirty": ui_dirty,
        "dirty_since_save": own,
    }


def _write_epilogue() -> dict:
    """写成功后的统一收尾：把这一步推进 undo 栈（用户的 Ctrl+Z 才撤得回），再记自己的账。

    push 失败**不影响主结果**，只把 `undo_pushed=false` 报出去 —— 场景确实改了，
    不能因为进不了 undo 栈就说这次写失败。
    """
    pushed = _undo_push()
    _mark_dirty()
    return {"undo_pushed": pushed}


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
        "filepath": bpy.data.filepath,
        **dirty_facts(),
        "frame": int(scene.frame_current),
        "frame_range": [int(scene.frame_start), int(scene.frame_end)],
        "fps": int(scene.render.fps),
        "engine": scene.render.engine,
        "camera": scene.camera.name if scene.camera else None,
        "object_count": len(bpy.data.objects),
        "selected": [obj.name for obj in view_layer.objects.selected] if view_layer else [],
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


def _object_summary(obj) -> dict:
    """一个对象的完整摘要（get_object 与 duplicate_object 共用同一口径）。"""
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


def op_get_object(params: dict) -> dict:
    name = params.get("name")
    if not name:
        raise protocol.BridgeError("BAD_REQUEST", "get_object 需要 name 参数")
    obj = bpy.data.objects.get(name)
    if obj is None:
        raise protocol.BridgeError("NOT_FOUND", f"场景里没有名为 {name} 的对象")
    return _object_summary(obj)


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
    """只读状态；正常情况下由桥接服务线程直接回答，这里保留给内部调用。"""
    payload = state.snapshot()
    payload["addon_version"] = ADDON_VERSION
    return payload


# ---- 写操作 -------------------------------------------------------------
TRANSFORM_KEYS = ("location", "rotation_euler", "scale")
MAX_CODE_BYTES = 200_000
MAX_OUTPUT_CHARS = 8_000


def _read_triplet(params: dict, key: str) -> tuple[float, float, float] | None:
    if key not in params or params[key] is None:
        return None
    raw = params[key]
    if not isinstance(raw, (list, tuple)) or len(raw) != 3:
        raise protocol.BridgeError("BAD_REQUEST", f"{key} 必须是 3 个数字")
    try:
        return (float(raw[0]), float(raw[1]), float(raw[2]))
    except (TypeError, ValueError) as exc:
        raise protocol.BridgeError("BAD_REQUEST", f"{key} 里有非数字：{exc}") from exc


def op_set_object_transform(params: dict) -> dict:
    """结构化写：要么整组变换都改上去，要么一个都没动。

    能保证原子性是因为：先把三类参数全部解析校验完，再逐项赋值；赋值阶段若抛异常，
    用事先存下的旧值整体还原。整个过程在主线程一口气跑完，中途不可能被暂停打断。

    旋转口径统一：`rotation_euler` 始终是 Blender 原生**弧度**；要按度给就用 `rotation_deg`，
    内部换算成弧度后与 `rotation_euler` 走同一条路径。两个都给直接 `BAD_REQUEST`。
    绝对/相对都适用。返回里的 `rotation_input` 标明本次用的是 `deg` / `rad` / `none`。

    `relative=True` 时是增量语义：location 是当前位置加上该向量；rotation 是**对象局部轴**
    上的欧拉增量（弧度，与绝对对齐），不是世界轴；scale 是逐轴相乘。默认 `False` 保持旧的绝对行为。
    """
    name = params.get("name")
    if not name:
        raise protocol.BridgeError("BAD_REQUEST", "set_object_transform 需要 name 参数")
    obj = bpy.data.objects.get(name)
    if obj is None:
        raise protocol.BridgeError("NOT_FOUND", f"场景里没有名为 {name} 的对象")

    relative = bool(params.get("relative"))
    has_deg = params.get("rotation_deg") is not None
    has_rad = params.get("rotation_euler") is not None
    if has_deg and has_rad:
        raise protocol.BridgeError(
            "BAD_REQUEST", "rotation_euler 与 rotation_deg 只能给一个（弧度或度）"
        )
    rotation_input = "deg" if has_deg else ("rad" if has_rad else "none")
    targets = {}
    for key in TRANSFORM_KEYS:
        value = _read_triplet(params, key)
        if value is not None:
            targets[key] = value
    if has_deg:
        degrees = _read_triplet(params, "rotation_deg")
        if degrees is not None:
            targets["rotation_euler"] = tuple(math.radians(v) for v in degrees)
    if not targets:
        raise protocol.BridgeError(
            "BAD_REQUEST", "至少给 location / rotation_euler / rotation_deg / scale 之一"
        )

    before = {key: tuple(float(v) for v in getattr(obj, key)) for key in targets}
    before_fp = fingerprint.scene_fingerprint()
    try:
        if relative:
            from mathutils import Euler, Vector

            if "location" in targets:
                obj.location = Vector(obj.location) + Vector(targets["location"])
            if "rotation_euler" in targets:
                # 局部轴增量：q_new = q_old @ q_delta。rotation_euler 已是弧度，
                # 欧拉增量直接用 Euler(..., "XYZ") 构造，不再做度→弧度换算。
                delta = Euler(tuple(targets["rotation_euler"]), "XYZ")
                composed = obj.rotation_euler.to_quaternion() @ delta.to_quaternion()
                obj.rotation_euler = composed.to_euler("XYZ")
            if "scale" in targets:
                obj.scale = tuple(
                    float(current) * float(delta_value)
                    for current, delta_value in zip(obj.scale, targets["scale"])
                )
        else:
            for key, value in targets.items():
                setattr(obj, key, value)
        bpy.context.view_layer.update()
    except Exception as exc:  # noqa: BLE001 - 逐项还原后原样上报
        restored = True
        for key, value in before.items():
            try:
                setattr(obj, key, value)
            except Exception:  # noqa: BLE001
                restored = False
        try:
            bpy.context.view_layer.update()
        except Exception:  # noqa: BLE001
            restored = False
        raise protocol.BridgeError(
            "WRITE_FAILED",
            f"{type(exc).__name__}: {exc}",
            applied=False,
            rolled_back=restored,
            atomic=restored,
            scene=fingerprint.diff(before_fp, fingerprint.scene_fingerprint()),
        ) from exc

    state.set_last_agent_object(obj.name)
    after = {key: tuple(float(v) for v in getattr(obj, key)) for key in targets}
    return {
        "object": obj.name,
        "applied": True,
        "rolled_back": False,
        "atomic": True,
        "relative": relative,
        "rotation_input": rotation_input,
        "before": {key: list(value) for key, value in before.items()},
        "after": {key: list(value) for key, value in after.items()},
        **_write_epilogue(),
        "scene": fingerprint.diff(before_fp, fingerprint.scene_fingerprint()),
    }


# ---- 建模写操作（阶段 4）------------------------------------------------
# 这些 op 全部登记在 protocol.WRITE_OPS 里：暂停期间被拒、不设超时、进主线程队列。
# 每个都是「先全量校验 → 再落地 → 失败按旧值/新对象还原 → 指纹验收」，不留半截。

PRIMITIVES = ("cube", "sphere", "cylinder", "plane", "cone", "icosphere", "circle")

# 每种图元开放哪些参数（键用 bmesh 的原生参数名），以及不传时的默认值。
# **默认值必须等于 0.7.1 的硬编码值**：不传 params 的旧调用结果逐字节可比。
PRIMITIVE_PARAMS: dict[str, dict[str, str]] = {
    "cube": {"size": "float_positive"},
    "sphere": {"segments": "int", "rings": "int", "radius": "float_positive"},
    "cylinder": {"vertices": "int", "radius": "float_positive", "depth": "float_positive"},
    "plane": {"x_segments": "int", "y_segments": "int", "size": "float_positive"},
    "cone": {"vertices": "int", "radius1": "float_positive",
             "radius2": "float_nonneg", "depth": "float_positive"},
    "icosphere": {"subdivisions": "int", "radius": "float_positive"},
    "circle": {"vertices": "int", "radius": "float_positive", "fill": "bool"},
}

PRIMITIVE_DEFAULTS: dict[str, dict[str, Any]] = {
    "cube": {"size": 2.0},
    "sphere": {"segments": 32, "rings": 16, "radius": 1.0},
    "cylinder": {"vertices": 32, "radius": 1.0, "depth": 2.0},
    "plane": {"x_segments": 1, "y_segments": 1, "size": 1.0},
    "cone": {"vertices": 32, "radius1": 1.0, "radius2": 0.0, "depth": 2.0},
    "icosphere": {"subdivisions": 2, "radius": 1.0},
    "circle": {"vertices": 32, "radius": 1.0, "fill": True},
}

# 计数类参数的硬边界（越界拒绝并回显收到的值，不静默夹到边界）。
PRIMITIVE_RANGES: dict[str, tuple[int, int]] = {
    "vertices": (3, 256),
    "segments": (3, 256),
    "rings": (2, 128),
    "subdivisions": (1, 6),
    "x_segments": (1, 256),
    "y_segments": (1, 256),
}

MODIFIER_TYPES = {
    "subsurf": "SUBSURF",
    "subdivision": "SUBSURF",
    "mirror": "MIRROR",
    "array": "ARRAY",
    "decimate": "DECIMATE",
    "bevel": "BEVEL",
    "boolean": "BOOLEAN",
}

# 只开放这几个修改器里真正常用的原生属性名，键名就是 Blender 的 property 名。
# 白名单式写法不变：不开放任意属性透传，那等于把整张 modifier 面暴露给模型。
MODIFIER_PARAMS: dict[str, dict[str, str]] = {
    "SUBSURF": {
        "levels": "int",
        "render_levels": "int",
        "quality": "int",
        "use_limit_surface": "bool",
    },
    "MIRROR": {
        "use_axis": "vec3bool",
        "use_bisect_axis": "vec3bool",
        "merge_threshold": "float",
        "use_clip": "bool",
    },
    "ARRAY": {
        "count": "int",
        "use_relative_offset": "bool",
        "relative_offset_displace": "vec3",
        "use_constant_offset": "bool",
        "constant_offset_displace": "vec3",
    },
    "DECIMATE": {
        "ratio": "ratio",
        "decimate_type": "enum",
    },
    "BEVEL": {
        "width": "float_positive",
        "segments": "int",
        "limit_method": "enum",
        "angle_limit": "angle_deg",
    },
    "BOOLEAN": {
        "operation": "enum",
        "solver": "enum",
        "object": "object_name",
        "use_self": "bool",
        "use_hole_tolerant": "bool",
    },
}

# 枚举参数的可选值全部按 Blender 5.3.1 的实测取值写死。
MODIFIER_ENUMS: dict[str, tuple[str, ...]] = {
    "decimate_type": ("COLLAPSE", "UNSUBDIV", "DISSOLVE"),
    "limit_method": ("NONE", "ANGLE", "WEIGHT", "VGROUP"),
    "operation": ("DIFFERENCE", "UNION", "INTERSECT"),
    # 5.3.1 原生 solver 是 FLOAT / EXACT / MANIFOLD，没有 FAST；
    # 对外按习惯收 EXACT / FAST，FAST 在别名表里映射到原生 FLOAT。
    "solver": ("EXACT", "FAST"),
}

# 上游习惯叫法与 5.3.1 原生取值不一致的，在这里做别名映射（对外仍报原生值）。
# PLANAR 是 4.x 的旧名，5.3.1 的 dissolve 就是它；VCOORD 同理对应现在的 VGROUP。
# FAST 是 4.x 的习惯名，5.3.1 的 boolean solver 里叫 FLOAT。
MODIFIER_ENUM_ALIASES: dict[str, dict[str, str]] = {
    "decimate_type": {"PLANAR": "DISSOLVE"},
    "limit_method": {"VCOORD": "VGROUP"},
    "solver": {"FAST": "FLOAT"},
}



def _require_object(params: dict, op: str):
    name = params.get("name")
    if not name:
        raise protocol.BridgeError("BAD_REQUEST", f"{op} 需要 name 参数")
    obj = bpy.data.objects.get(name)
    if obj is None:
        raise protocol.BridgeError("NOT_FOUND", f"场景里没有名为 {name} 的对象")
    return obj


def _remove_object_quietly(obj) -> bool:
    """删对象连同它的 mesh 数据块，保证失败回滚后场景里不留孤儿数据。"""
    try:
        mesh = obj.data if obj.type == "MESH" else None
        bpy.data.objects.remove(obj, do_unlink=True)
        if mesh is not None and getattr(mesh, "users", 0) == 0:
            bpy.data.meshes.remove(mesh)
        return True
    except Exception:  # noqa: BLE001
        return False


def _range_text(key: str, low: float, high: float) -> str:
    return f"要求 ≥ {low} 且 ≤ {high}"


def _number(key: str, raw: Any, *, positive: bool, nonneg: bool = False) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise protocol.BridgeError(
            "BAD_REQUEST", f"{key} 必须是数字（收到 {raw!r}）", parameter=key, received=raw
        )
    value = float(raw)
    if not math.isfinite(value):
        raise protocol.BridgeError(
            "BAD_REQUEST", f"{key} 必须是有限数字（收到 {raw!r}）", parameter=key, received=raw
        )
    if positive and value <= 0:
        raise protocol.BridgeError(
            "BAD_REQUEST", f"{key} 必须 > 0（收到 {raw!r}）", parameter=key, received=raw
        )
    if nonneg and value < 0:
        raise protocol.BridgeError(
            "BAD_REQUEST", f"{key} 必须 ≥ 0（收到 {raw!r}）", parameter=key, received=raw
        )
    return value


def _integer(key: str, raw: Any, low: int, high: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise protocol.BridgeError(
            "BAD_REQUEST", f"{key} 必须是整数（收到 {raw!r}）", parameter=key, received=raw
        )
    value = float(raw)
    if not math.isfinite(value) or not value.is_integer():
        raise protocol.BridgeError(
            "BAD_REQUEST", f"{key} 必须是整数（收到 {raw!r}）", parameter=key, received=raw
        )
    integer = int(value)
    if not low <= integer <= high:
        raise protocol.BridgeError(
            "BAD_REQUEST", f"{key} 超出范围（收到 {raw!r}；{_range_text(key, low, high)}）",
            parameter=key, received=raw,
        )
    return integer


def _read_primitive_params(kind: str, raw: Any) -> dict:
    """校验并补全图元参数；返回的 dict 键齐全，直接交给 bmesh 用。

    未知键直接拒绝（不猜、不透传）；越界一律 BAD_REQUEST 并回显实际收到的值。
    """
    specs = PRIMITIVE_PARAMS[kind]
    defaults = PRIMITIVE_DEFAULTS[kind]
    if raw is None:
        return dict(defaults)
    if not isinstance(raw, dict):
        raise protocol.BridgeError("BAD_REQUEST", "params 必须是对象（键用参数名）")
    unknown = [key for key in raw if key not in specs]
    if unknown:
        raise protocol.BridgeError(
            "BAD_REQUEST",
            f"{kind} 不支持这些参数：{unknown}；可用：{sorted(specs)}",
            parameter=unknown[0], received=raw[unknown[0]], supported=sorted(specs),
        )
    result = {}
    for key, default in defaults.items():
        value = raw.get(key, default)
        spec = specs[key]
        if spec == "bool":
            if not isinstance(value, bool):
                raise protocol.BridgeError(
                    "BAD_REQUEST", f"{key} 必须是 true/false（收到 {value!r}）",
                    parameter=key, received=value,
                )
            result[key] = value
        elif spec == "int":
            low, high = PRIMITIVE_RANGES[key]
            result[key] = _integer(key, value, low, high)
        elif spec in ("float_positive", "float_nonneg"):
            result[key] = _number(key, value, positive=spec == "float_positive",
                                  nonneg=spec == "float_nonneg")
    return result


def _build_primitive_mesh(kind: str, name: str, spec: dict):
    """用 bmesh 建几何体，**不走 bpy.ops**。

    实测：`bpy.ops.mesh.primitive_*_add` 在后台模式（`blender -b`）里会卡住不返回，
    自检第 5 步因此在 create_primitive 上 20 秒超时。bmesh 是纯数据操作，
    没有算子上下文依赖，GUI 与后台两种模式行为一致。
    """
    import bmesh

    mesh = bpy.data.meshes.new(name)
    bm = bmesh.new()
    try:
        if kind == "cube":
            bmesh.ops.create_cube(bm, size=spec["size"])
        elif kind == "sphere":
            bmesh.ops.create_uvsphere(bm, u_segments=spec["segments"],
                                     v_segments=spec["rings"], radius=spec["radius"])
        elif kind == "cylinder":
            # 沿用 0.7.1：上下同径的圆柱 = 两端封盖、封盖用 n-gon。
            bmesh.ops.create_cone(bm, cap_ends=True, cap_tris=False,
                                  segments=spec["vertices"], radius1=spec["radius"],
                                  radius2=spec["radius"], depth=spec["depth"])
        elif kind == "plane":
            bmesh.ops.create_grid(bm, x_segments=spec["x_segments"],
                                  y_segments=spec["y_segments"], size=spec["size"])
        elif kind == "cone":
            bmesh.ops.create_cone(bm, cap_ends=True, cap_tris=False,
                                  segments=spec["vertices"], radius1=spec["radius1"],
                                  radius2=spec["radius2"], depth=spec["depth"])
        elif kind == "icosphere":
            bmesh.ops.create_icosphere(bm, subdivisions=spec["subdivisions"],
                                       radius=spec["radius"])
        elif kind == "circle":
            bmesh.ops.create_circle(bm, cap_ends=spec["fill"], cap_tris=False,
                                    segments=spec["vertices"], radius=spec["radius"])
        else:  # 理论上到不了，PRIMITIVES 已经校验过
            raise ValueError(f"未知几何体：{kind}")
        bm.to_mesh(mesh)
    finally:
        bm.free()
    mesh.validate()
    return mesh


def op_create_primitive(params: dict) -> dict:
    """新建一个基础几何体。重名直接拒绝 —— Blender 会悄悄改名成 `.001`，那比报错更难查。

    原子性：类型/名字/参数全部校验完才动手；建出来之后任何一步失败都把新对象删掉。
    """
    kind = str(params.get("type") or "").lower()
    if kind not in PRIMITIVES:
        raise protocol.BridgeError(
            "BAD_REQUEST",
            f"type 必须是 {list(PRIMITIVES)} 之一，收到 {params.get('type')!r}",
        )
    name = params.get("name")
    if not name:
        raise protocol.BridgeError("BAD_REQUEST", "create_primitive 需要 name 参数")
    existing = bpy.data.objects.get(name)
    if existing is not None:
        raise protocol.BridgeError(
            "NAME_EXISTS",
            f"场景里已经有名为 {name} 的对象（{existing.type}），换个名字或先删掉它",
            name=name,
            existing_type=existing.type,
        )

    location = _read_triplet(params, "location") or (0.0, 0.0, 0.0)
    rotation = _read_triplet(params, "rotation")
    if rotation is None:
        rotation = _read_triplet(params, "rotation_euler") or (0.0, 0.0, 0.0)
    scale = _read_triplet(params, "scale") or (1.0, 1.0, 1.0)
    if any(abs(v) < 1e-9 for v in scale):
        raise protocol.BridgeError("BAD_REQUEST", "scale 的任一分量不能为 0，否则物体被压成零厚度")
    spec = _read_primitive_params(kind, params.get("params"))

    before_fp = fingerprint.scene_fingerprint()
    obj = None
    try:
        mesh = _build_primitive_mesh(kind, name, spec)
        obj = bpy.data.objects.new(name, mesh)
        bpy.context.scene.collection.objects.link(obj)
        obj.location = location
        obj.rotation_euler = rotation
        obj.scale = scale
        if obj.name != name:
            raise protocol.BridgeError(
                "NAME_EXISTS",
                f"名字 {name} 被占用（Blender 自动改名成 {obj.name}），已撤销本次创建",
                name=name,
            )
        view_layer = bpy.context.view_layer
        if view_layer is not None:
            view_layer.objects.active = obj
            obj.select_set(True)
        _refresh_view()
    except BaseException as exc:  # noqa: BLE001 - 包括 BridgeError 与 bmesh 抛错
        restored = _remove_object_quietly(obj) if obj is not None else True
        code = exc.code if isinstance(exc, protocol.BridgeError) else "WRITE_FAILED"
        message = exc.message if isinstance(exc, protocol.BridgeError) else f"{type(exc).__name__}: {exc}"
        _fail_write(code, message, before_fp, restored, object=obj.name if obj else name)

    state.set_last_agent_object(obj.name)
    return {
        "object": obj.name,
        "type": obj.type,
        "primitive": kind,
        "applied": True,
        "rolled_back": False,
        "atomic": True,
        "location": _vec(obj.location),
        "rotation_euler": _vec(obj.rotation_euler),
        "scale": _vec(obj.scale),
        "dimensions": _vec(obj.dimensions),
        "vertices": len(obj.data.vertices) if getattr(obj, "data", None) else 0,
        "edges": len(obj.data.edges) if getattr(obj, "data", None) else 0,
        "faces": len(obj.data.polygons) if getattr(obj, "data", None) else 0,
        "params": spec,
        **_write_epilogue(),
        "scene": fingerprint.diff(before_fp, fingerprint.scene_fingerprint()),
    }


def _fail_write(code: str, message: str, before_fp: dict, restored: bool, **extra: Any):
    """写失败时统一出口：带回「这次到底改了没有」的证据，不靠调用方猜。"""
    _refresh_view()
    scene = fingerprint.diff(before_fp, fingerprint.scene_fingerprint())
    if scene.get("changed") is False:
        restored = True  # 指纹说了算：场景确实回到调用前
    raise protocol.BridgeError(
        code,
        message,
        applied=False,
        rolled_back=bool(restored),
        atomic=bool(restored),
        scene=scene,
        **extra,
    )


MAX_DELETE_BATCH = 500
MAX_SELECT_BATCH = 500


def _read_name_list(params: dict, key: str, limit: int, op: str) -> list[str]:
    raw = params.get(key)
    if not isinstance(raw, (list, tuple)):
        raise protocol.BridgeError("BAD_REQUEST", f"{op} 的 {key} 必须是名字数组")
    names = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise protocol.BridgeError(
                "BAD_REQUEST", f"{key} 里每一项都必须是非空字符串（收到 {item!r}）"
            )
        if item not in names:
            names.append(item)
    if not names:
        raise protocol.BridgeError("BAD_REQUEST", f"{key} 至少要有一个名字")
    if len(names) > limit:
        raise protocol.BridgeError(
            "BAD_REQUEST",
            f"{key} 一次最多 {limit} 条（收到 {len(names)} 条）",
            received=len(names), limit=limit,
        )
    return names


def _delete_batch(params: dict, names: list[str]) -> dict:
    """批量删除：逐个删，不存在的记进 not_found，不做整体回滚。

    一次调用只压一次 undo（不然 103 个对象就是 103 步，用户按 Ctrl+Z 得按到手软）。
    """
    force = bool(params.get("force"))
    blocked = []
    for name in names:
        obj = bpy.data.objects.get(name)
        if obj is not None and obj.type in ("CAMERA", "LIGHT") and not force:
            blocked.append({"name": obj.name, "type": obj.type})
    if blocked:
        raise protocol.BridgeError(
            "REQUIRES_FORCE",
            f"这批里有相机/灯光：{[item['name'] for item in blocked]}；确认要删请传 force=true",
            objects=blocked,
        )

    before_fp = fingerprint.scene_fingerprint()
    deleted: list[str] = []
    not_found: list[str] = []
    try:
        for name in names:
            obj = bpy.data.objects.get(name)
            if obj is None:
                not_found.append(name)
                continue
            bpy.data.objects.remove(obj, do_unlink=True)
            deleted.append(name)
        _refresh_view()
    except Exception as exc:  # noqa: BLE001 - 批量不整体回滚，如实报 partial
        _fail_write(
            "WRITE_FAILED", f"{type(exc).__name__}: {exc}", before_fp, False,
            deleted=deleted, not_found=not_found, count=len(deleted),
            remaining=len(bpy.data.objects),
        )

    if not deleted:
        raise protocol.BridgeError(
            "NOT_FOUND", f"这些名字在场景里都不存在：{not_found}",
            not_found=not_found, count=0, remaining=len(bpy.data.objects),
        )
    if deleted:
        state.set_last_agent_object(deleted[-1])
    return {
        "deleted": deleted,
        "not_found": not_found,
        "count": len(deleted),
        "remaining": len(bpy.data.objects),
        "applied": True,
        "rolled_back": False,
        "atomic": True,
        **_write_epilogue(),
        "scene": fingerprint.diff(before_fp, fingerprint.scene_fingerprint()),
    }


def op_delete_object(params: dict) -> dict:
    """按名字删对象；也可以一次删一批（`names`）。

    相机与灯光是「看不见但一切依赖它」的东西，删它们必须显式 force=true。
    `names` 批量：1–500 条，逐个删，不存在的进 `not_found` 不整体失败；全部不存在才报 NOT_FOUND；
    一次调用只压一次 undo。不做通配 / 正则 / 「删全部」。
    """
    name = params.get("name")
    names = params.get("names")
    if name and names:
        raise protocol.BridgeError("BAD_REQUEST", "name 与 names 只能给一个")
    if names is not None:
        batch = _read_name_list(params, "names", MAX_DELETE_BATCH, "delete_object")
        return _delete_batch(params, batch)
    obj = _require_object(params, "delete_object")
    force = bool(params.get("force"))
    if obj.type in ("CAMERA", "LIGHT") and not force:
        raise protocol.BridgeError(
            "REQUIRES_FORCE",
            f"{obj.name} 是 {obj.type}，删掉可能让渲染/抓帧直接失效；确认要删请传 force=true",
            name=obj.name,
            type=obj.type,
        )

    before_fp = fingerprint.scene_fingerprint()
    info = {"object": obj.name, "type": obj.type}
    try:
        bpy.data.objects.remove(obj, do_unlink=True)
        _refresh_view()
    except Exception as exc:  # noqa: BLE001
        _fail_write("WRITE_FAILED", f"{type(exc).__name__}: {exc}", before_fp, False, **info)

    state.set_last_agent_object(info["object"])
    return {
        **info,
        "applied": True,
        "deleted": True,
        "count": 1,
        "remaining": len(bpy.data.objects),
        "rolled_back": False,
        "atomic": True,
        **_write_epilogue(),
        "scene": fingerprint.diff(before_fp, fingerprint.scene_fingerprint()),
    }


def _read_color(raw: Any) -> tuple[float, float, float, float]:
    if not isinstance(raw, (list, tuple)) or len(raw) not in (3, 4):
        raise protocol.BridgeError("BAD_REQUEST", "color 必须是 [r, g, b] 或 [r, g, b, a]")
    try:
        values = [float(v) for v in raw]
    except (TypeError, ValueError) as exc:
        raise protocol.BridgeError("BAD_REQUEST", f"color 里有非数字：{exc}") from exc
    if len(values) == 3:
        values.append(1.0)
    if any(v < 0.0 or v > 1.0 for v in values):
        raise protocol.BridgeError("BAD_REQUEST", "color 分量必须在 0..1 之间")
    return (values[0], values[1], values[2], values[3])


def _bind_first_material_slot(obj, material):
    """把 material 绑到对象的第一个材质槽，返回这个槽原来绑的材质（没有则 None）。"""
    previous = None
    for slot in obj.material_slots:
        previous = slot.material
        slot.material = material
        return previous
    obj.data.materials.append(material)
    return None


def op_set_material_color(params: dict) -> dict:
    """给对象建/改材质并设 `diffuse_color`。

    注意：Solid 模式视口显示颜色读的是 `material.diffuse_color`，**不是**节点里的
    Base Color。只改节点颜色在 Solid 模式下看不到任何变化（这个坑踩过）。

    材质按名字复用：`bpy.data.materials.new()` 遇到已存在的名字会**悄悄建一个
    `xxx.001`**，反复调用就会在场景里堆一串垃圾数据块。所以这里先按名字查
    `bpy.data.materials`，有就复用（必要时重新绑到槽上），没有才新建。
    """
    obj = _require_object(params, "set_material_color")
    data = getattr(obj, "data", None)
    if data is None or not hasattr(data, "materials"):
        raise protocol.BridgeError(
            "BAD_REQUEST", f"{obj.name}（{obj.type}）没有材质槽，改不了颜色", name=obj.name
        )
    color = _read_color(params.get("color"))
    wanted_name = params.get("material")

    before_fp = fingerprint.scene_fingerprint()
    slot_material = next((slot.material for slot in obj.material_slots if slot.material), None)
    created = False
    reused = False
    rebound = False
    material = slot_material

    if wanted_name:
        existing = bpy.data.materials.get(wanted_name)
        if existing is not None:
            material = existing
            reused = True
            if slot_material != existing:
                _bind_first_material_slot(obj, existing)
                rebound = True
        elif slot_material is None:
            material = bpy.data.materials.new(wanted_name)
            obj.data.materials.append(material)
            created = True
        # 槽里有材质、但想要的名字不存在 → 沿用槽里的材质，下面改名
    elif slot_material is None:
        material = bpy.data.materials.new(f"{obj.name}_Material")
        obj.data.materials.append(material)
        created = True

    old_color = tuple(float(v) for v in material.diffuse_color)
    old_name = material.name
    try:
        material.diffuse_color = color
        if wanted_name and material.name != wanted_name:
            material.name = wanted_name  # 允许重命名；重名时 Blender 会自动加后缀，不视为失败
        _refresh_view()
    except Exception as exc:  # noqa: BLE001
        restored = True
        try:
            material.diffuse_color = old_color
            material.name = old_name
            if created:
                for index, existing_slot in enumerate(obj.material_slots):
                    if existing_slot.material == material:
                        obj.data.materials.pop(index=index)
                        break
                bpy.data.materials.remove(material)
            elif rebound:
                _bind_first_material_slot(obj, slot_material)
        except Exception:  # noqa: BLE001
            restored = False
        _fail_write("WRITE_FAILED", f"{type(exc).__name__}: {exc}", before_fp, restored, object=obj.name)

    state.set_last_agent_object(obj.name)
    return {
        "object": obj.name,
        "material": material.name,
        "created": created,
        "reused": reused,
        "rebound_to_slot": rebound,
        "applied": True,
        "rolled_back": False,
        "atomic": True,
        "before": {"diffuse_color": list(old_color)},
        "after": {"diffuse_color": [round(v, 6) for v in material.diffuse_color]},
        **_write_epilogue(),
        "scene": fingerprint.diff(before_fp, fingerprint.scene_fingerprint()),
    }


def _resolve_modifier_type(raw: Any) -> str:
    key = str(raw or "").lower()
    native = MODIFIER_TYPES.get(key, key.upper())
    if native not in MODIFIER_PARAMS:
        raise protocol.BridgeError(
            "BAD_REQUEST",
            f"只支持 {sorted(MODIFIER_PARAMS)}（细分/镜像/阵列/减面/倒角/布尔），收到 {raw!r}",
        )
    return native


def _modifier_params_snapshot(mod) -> dict:
    """把该类型开放的那几个原生属性读出来，方便调用方知道当前值。

    角度类（`angle_limit`）的属性是弧度，对外一律报度；其余按属性原样。
    """
    specs = MODIFIER_PARAMS.get(mod.type, {})
    result = {}
    for key, kind in specs.items():
        try:
            value = getattr(mod, key)
        except AttributeError:
            continue
        if kind == "object_name":
            result[key] = value.name if value is not None else None
        elif kind == "angle_deg":
            result[key] = round(math.degrees(float(value)), 4)
        elif hasattr(value, "__len__") and not isinstance(value, str):
            result[key] = [bool(v) if isinstance(v, bool) else round(float(v), 6) for v in value]
        elif isinstance(value, bool):
            result[key] = value
        else:
            result[key] = round(float(value), 6) if isinstance(value, float) else value
    return result


def _boolean_operand(owner, raw: Any):
    """解析并校验 boolean 的操作数；返回 Object。"""
    if not raw:
        raise protocol.BridgeError("NOT_FOUND", "boolean 需要 object（操作数对象名）")
    operand = bpy.data.objects.get(str(raw))
    if operand is None:
        raise protocol.BridgeError("NOT_FOUND", f"boolean 的操作数对象不存在：{raw!r}")
    if operand.type != "MESH":
        raise protocol.BridgeError(
            "BAD_REQUEST",
            f"boolean 操作数 {operand.name} 是 {operand.type}，只有 MESH 能参与布尔",
        )
    if operand is owner or operand.name == getattr(owner, "name", None):
        raise protocol.BridgeError(
            "BAD_REQUEST", f"boolean 操作数不能是主对象自己（{owner.name}）"
        )
    return operand


def op_add_modifier(params: dict) -> dict:
    """给对象加一个修改器（细分 / 镜像 / 阵列 / 减面 / 倒角 / 布尔），可选给一组初始参数。"""
    obj = _require_object(params, "add_modifier")
    if obj.type != "MESH":
        raise protocol.BridgeError("BAD_REQUEST", f"{obj.name} 是 {obj.type}，只有 MESH 能加这些修改器")
    native = _resolve_modifier_type(params.get("type"))
    modifier_name = params.get("modifier_name") or native.title()
    for mod in obj.modifiers:
        if mod.name == modifier_name:
            raise protocol.BridgeError(
                "MODIFIER_EXISTS", f"{obj.name} 上已经有名为 {modifier_name} 的修改器，换个名字"
            )
    initial = params.get("params") or {}
    if not isinstance(initial, dict):
        raise protocol.BridgeError("BAD_REQUEST", "params 必须是对象（键用 Blender 原生属性名）")
    # boolean 的操作数先校验，确保失败时一个修改器都还没建。
    if native == "BOOLEAN":
        _boolean_operand(obj, initial.get("object"))

    before_fp = fingerprint.scene_fingerprint()
    mod = None
    try:
        mod = obj.modifiers.new(name=modifier_name, type=native)
        if mod is None:
            raise RuntimeError("modifiers.new 没有返回修改器")
        if initial:
            _apply_modifier_params(mod, initial, owner=obj)
        _refresh_view()
    except BaseException as exc:  # noqa: BLE001
        restored = True
        if mod is not None:
            try:
                obj.modifiers.remove(mod)
            except Exception:  # noqa: BLE001
                restored = False
        code = exc.code if isinstance(exc, protocol.BridgeError) else "WRITE_FAILED"
        message = exc.message if isinstance(exc, protocol.BridgeError) else f"{type(exc).__name__}: {exc}"
        details = dict(exc.extra) if isinstance(exc, protocol.BridgeError) else {}
        _fail_write(code, message, before_fp, restored, object=obj.name, **details)

    state.set_last_agent_object(obj.name)
    return {
        "object": obj.name,
        "modifier": mod.name,
        "type": mod.type,
        "applied": True,
        "rolled_back": False,
        "atomic": True,
        "params": _modifier_params_snapshot(mod),
        **_write_epilogue(),
        "scene": fingerprint.diff(before_fp, fingerprint.scene_fingerprint()),
    }


def _cast_param(mod_type: str, key: str, kind: str, raw: Any):
    if kind == "bool":
        return bool(raw)
    if kind == "int":
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise protocol.BridgeError(
                "BAD_REQUEST", f"{key} 必须是整数（收到 {raw!r}）", parameter=key, received=raw
            )
        if not math.isfinite(float(raw)) or not float(raw).is_integer():
            raise protocol.BridgeError(
                "BAD_REQUEST", f"{key} 必须是整数（收到 {raw!r}）", parameter=key, received=raw
            )
        value = int(raw)
        if key == "segments" and not 1 <= value <= 1000:
            raise protocol.BridgeError(
                "BAD_REQUEST", f"segments 超出范围（收到 {raw!r}；{_range_text(key, 1, 1000)}）",
                parameter=key, received=raw,
            )
        return value
    if kind == "float":
        return float(raw)
    if kind in ("float_positive", "ratio", "angle_deg"):
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise protocol.BridgeError(
                "BAD_REQUEST", f"{key} 必须是数字（收到 {raw!r}）", parameter=key, received=raw
            )
        value = float(raw)
        if kind == "float_positive" and value <= 0:
            raise protocol.BridgeError(
                "BAD_REQUEST", f"{key} 必须 > 0（收到 {raw!r}）", parameter=key, received=raw
            )
        if kind == "ratio" and not 0 < value <= 1:
            raise protocol.BridgeError(
                "BAD_REQUEST", f"ratio 超出范围（收到 {raw!r}；要求 0 < ratio ≤ 1）",
                parameter=key, received=raw,
            )
        if kind == "angle_deg":
            if not 0 < value <= 180:
                raise protocol.BridgeError(
                    "BAD_REQUEST", f"angle_limit 超出范围（收到 {raw!r}；要求 0 < angle ≤ 180 度）",
                    parameter=key, received=raw,
                )
            return math.radians(value)
        return value
    if kind == "enum":
        allowed = MODIFIER_ENUMS[key]
        text = str(raw or "").strip().upper()
        native = MODIFIER_ENUM_ALIASES.get(key, {}).get(text, text)
        # 别名展开后可能落到原生值（如 FAST→FLOAT、PLANAR→DISSOLVE），
        # 因此“对外值”或“原生值”有一个在允许表里就算通过；返回一律是原生值。
        if text not in allowed and native not in allowed:
            raise protocol.BridgeError(
                "BAD_REQUEST",
                f"{key} 必须是 {list(allowed)} 之一（收到 {raw!r}）",
                parameter=key, received=raw,
            )
        return native
    if kind in ("vec3", "vec3bool"):
        if not isinstance(raw, (list, tuple)) or len(raw) != 3:
            raise protocol.BridgeError("BAD_REQUEST", f"{key} 必须是 3 个元素的数组")
        if kind == "vec3":
            return tuple(float(v) for v in raw)
        return tuple(bool(v) for v in raw)
    raise protocol.BridgeError("BAD_REQUEST", f"内部错误：未知参数类型 {kind}")


def _apply_modifier_params(mod, params: dict, owner=None) -> dict:
    """按原生属性名写值；返回旧值，供失败时还原。未知键直接拒绝，不做猜测。

    `show_viewport` / `show_render` 是所有修改器都有的原生开关，不在各类型的
    `MODIFIER_PARAMS` 里登记，这里单独拦截并做 bool 校验。
    """
    specs = MODIFIER_PARAMS.get(mod.type, {})
    toggles = ("show_viewport", "show_render")
    unknown = [key for key in params if key not in specs and key not in toggles]
    if unknown:
        raise protocol.BridgeError(
            "BAD_REQUEST",
            f"{mod.type} 不支持这些参数：{unknown}；可用：{sorted(specs) + list(toggles)}",
            parameter=unknown[0], received=params[unknown[0]],
            supported=sorted(specs) + list(toggles),
        )
    before = {}
    for key, raw in params.items():
        if key in toggles:
            if not isinstance(raw, bool):
                raise protocol.BridgeError(
                    "BAD_REQUEST", f"{key} 必须是布尔值（收到 {raw!r}）",
                    parameter=key, received=raw,
                )
            before[key] = bool(getattr(mod, key))
            setattr(mod, key, raw)
            continue
        kind = specs[key]
        if kind == "object_name":
            operand = _boolean_operand(owner, raw)
            current = getattr(mod, key, None)
            before[key] = current.name if current is not None else None
            setattr(mod, key, operand)
            continue
        value = _cast_param(mod.type, key, kind, raw)
        current = getattr(mod, key)
        before[key] = (
            [bool(v) if isinstance(v, bool) else float(v) for v in current]
            if hasattr(current, "__len__") and not isinstance(current, str)
            else current
        )
        setattr(mod, key, value)
    return before


def op_set_modifier_param(params: dict) -> dict:
    """改修改器参数。键名用 Blender 原生名（如 `levels` / `count` / `use_axis`）。"""
    obj = _require_object(params, "set_modifier_param")
    modifier_name = params.get("modifier")
    if not modifier_name:
        raise protocol.BridgeError("BAD_REQUEST", "set_modifier_param 需要 modifier（修改器名）")
    mod = next((item for item in obj.modifiers if item.name == modifier_name), None)
    if mod is None:
        existing = [item.name for item in obj.modifiers]
        raise protocol.BridgeError(
            "NOT_FOUND", f"{obj.name} 上没有名为 {modifier_name} 的修改器（现有：{existing}）"
        )
    raw_params = params.get("params")
    if not isinstance(raw_params, dict) or not raw_params:
        raise protocol.BridgeError("BAD_REQUEST", "params 必须是非空对象（键用 Blender 原生属性名）")

    before_fp = fingerprint.scene_fingerprint()
    before = {}
    try:
        before = _apply_modifier_params(mod, raw_params, owner=obj)
        _refresh_view()
    except BaseException as exc:  # noqa: BLE001
        restored = True
        for key, value in before.items():
            try:
                if key == "object":
                    setattr(mod, key, bpy.data.objects.get(value) if value else None)
                else:
                    setattr(mod, key, value)
            except Exception:  # noqa: BLE001
                restored = False
        code = exc.code if isinstance(exc, protocol.BridgeError) else "WRITE_FAILED"
        message = exc.message if isinstance(exc, protocol.BridgeError) else f"{type(exc).__name__}: {exc}"
        details = dict(exc.extra) if isinstance(exc, protocol.BridgeError) else {}
        _fail_write(code, message, before_fp, restored, object=obj.name, modifier=mod.name, **details)

    state.set_last_agent_object(obj.name)
    return {
        "object": obj.name,
        "modifier": mod.name,
        "type": mod.type,
        "applied": True,
        "rolled_back": False,
        "atomic": True,
        "before": before,
        "after": _modifier_params_snapshot(mod),
        "show_viewport": bool(mod.show_viewport),
        "show_render": bool(mod.show_render),
        **_write_epilogue(),
        "scene": fingerprint.diff(before_fp, fingerprint.scene_fingerprint()),
    }


def _modifiers_snapshot(obj) -> list[dict]:
    """对象修改器列表的实况（名字/类型/是否启用），让调用方看见自动平滑落了什么。"""
    result = []
    for mod in obj.modifiers:
        item = {"name": mod.name, "type": mod.type,
                "show_viewport": bool(mod.show_viewport),
                "show_render": bool(mod.show_render)}
        node_group = getattr(mod, "node_group", None)
        if node_group is not None:
            item["node_group"] = node_group.name
        result.append(item)
    return result


def op_remove_modifier(params: dict) -> dict:
    """删掉对象上的一个修改器；不做 apply，也不替调用方排序。

    主对象或修改器名不存在都报 NOT_FOUND；修改器名不存在时 extra 回显现有名字列表。
    删除成功走 `_write_epilogue()`（一次 undo + 置脏），返回剩余修改器快照。
    """
    obj = _require_object(params, "remove_modifier")
    modifier_name = params.get("modifier")
    if not modifier_name:
        raise protocol.BridgeError("BAD_REQUEST", "remove_modifier 需要 modifier（修改器名）")
    mod = next((item for item in obj.modifiers if item.name == modifier_name), None)
    if mod is None:
        existing = [item.name for item in obj.modifiers]
        raise protocol.BridgeError(
            "NOT_FOUND",
            f"{obj.name} 上没有名为 {modifier_name} 的修改器（现有：{existing}）",
            modifiers=existing,
        )

    mod_type = mod.type
    before_fp = fingerprint.scene_fingerprint()
    try:
        obj.modifiers.remove(mod)
        _refresh_view()
    except Exception as exc:  # noqa: BLE001
        _fail_write(
            "WRITE_FAILED", f"{type(exc).__name__}: {exc}", before_fp, False,
            object=obj.name, modifier=modifier_name,
        )

    state.set_last_agent_object(obj.name)
    remaining = _modifiers_snapshot(obj)
    return {
        "object": obj.name,
        "modifier": modifier_name,
        "type": mod_type,
        "remaining": remaining,
        "remaining_count": len(remaining),
        "applied": True,
        "rolled_back": False,
        "atomic": True,
        **_write_epilogue(),
        "scene": fingerprint.diff(before_fp, fingerprint.scene_fingerprint()),
    }


def _select_only(obj) -> None:
    """把选择集清干净只留目标并设为 active —— 给需要上下文的着色算子用。"""
    view_layer = bpy.context.view_layer
    if view_layer is None:
        return
    for other in view_layer.objects:
        other.select_set(False)
    obj.select_set(True)
    view_layer.objects.active = obj


def op_set_shading(params: dict) -> dict:
    """切 smooth/flat；给了 auto_smooth_angle 就上自动平滑。

    实测（5.3.1）：自动平滑**不是算子标记，而是一个 `Smooth by Angle`（NODES）修改器**。
    `bpy.ops.object.shade_auto_smooth(angle=…)` 会把它加到对象修改器列表里（重复调用复用同一个），
    角度存在 node_group 的 `Input_1` 上；`shade_smooth_by_angle` 则是把角度烘进 mesh 的
    sharp_edge 属性、不落修改器 —— 所以这里走前者，并在返回里如实列出修改器。
    """
    obj = _require_object(params, "set_shading")
    if obj.type != "MESH":
        raise protocol.BridgeError("BAD_REQUEST", f"{obj.name} 是 {obj.type}，只有 MESH 能改着色")
    raw_mode = params.get("mode", "smooth")
    mode = str(raw_mode or "").strip().lower()
    if mode not in ("smooth", "flat"):
        raise protocol.BridgeError("BAD_REQUEST", f"mode 必须是 smooth 或 flat，收到 {raw_mode!r}")
    angle = params.get("auto_smooth_angle")
    if angle is not None:
        if mode == "flat":
            raise protocol.BridgeError(
                "BAD_REQUEST", "mode=flat 与 auto_smooth_angle 互斥：自动平滑只对 smooth 有意义"
            )
        if isinstance(angle, bool) or not isinstance(angle, (int, float)):
            raise protocol.BridgeError(
                "BAD_REQUEST", f"auto_smooth_angle 必须是数字（收到 {angle!r}）",
                parameter="auto_smooth_angle", received=angle,
            )
        angle = float(angle)
        if not 0 < angle <= 180:
            raise protocol.BridgeError(
                "BAD_REQUEST",
                f"auto_smooth_angle 超出范围（收到 {angle!r}；要求 0 < 角度 ≤ 180 度）",
                parameter="auto_smooth_angle", received=angle,
            )

    mesh = obj.data
    before_fp = fingerprint.scene_fingerprint()
    old_smooth = [bool(poly.use_smooth) for poly in mesh.polygons]
    old_modifiers = [mod.name for mod in obj.modifiers]
    auto_info = {"method": "none", "angle_deg": None}
    try:
        mesh.polygons.foreach_set("use_smooth", [mode == "smooth"] * len(mesh.polygons))
        mesh.update()
        if angle is not None:
            _select_only(obj)
            result = bpy.ops.object.shade_auto_smooth(angle=math.radians(angle))
            if "FINISHED" not in result:
                raise protocol.BridgeError(
                    "WRITE_FAILED", f"shade_auto_smooth 没有成功（返回 {result}）"
                )
            mod = next((item for item in obj.modifiers
                        if item.name == "Smooth by Angle" and item.type == "NODES"), None)
            if mod is None:
                raise protocol.BridgeError(
                    "WRITE_FAILED",
                    f"shade_auto_smooth 返回成功，但 {obj.name} 上没有 Smooth by Angle 修改器",
                    modifiers=[item.name for item in obj.modifiers],
                )
            auto_info = {
                "method": "modifier",
                "modifier": mod.name,
                "modifier_type": mod.type,
                "node_group": getattr(getattr(mod, "node_group", None), "name", None),
                "angle_deg": round(angle, 4),
            }
        _refresh_view()
    except BaseException as exc:  # noqa: BLE001
        restored = True
        try:
            mesh.polygons.foreach_set("use_smooth", old_smooth)
            mesh.update()
            for mod in [item for item in obj.modifiers if item.name not in old_modifiers]:
                obj.modifiers.remove(mod)
            _refresh_view()
        except Exception:  # noqa: BLE001
            restored = False
        code = exc.code if isinstance(exc, protocol.BridgeError) else "WRITE_FAILED"
        message = exc.message if isinstance(exc, protocol.BridgeError) else f"{type(exc).__name__}: {exc}"
        details = dict(exc.extra) if isinstance(exc, protocol.BridgeError) else {}
        _fail_write(code, message, before_fp, restored, object=obj.name, **details)

    state.set_last_agent_object(obj.name)
    smooth_count = sum(1 for poly in mesh.polygons if poly.use_smooth)
    return {
        "object": obj.name,
        "mode": mode,
        "auto_smooth": auto_info,
        "modifiers": _modifiers_snapshot(obj),
        "polygons_smooth": smooth_count,
        "polygons_total": len(mesh.polygons),
        "vertices": len(mesh.vertices),
        "faces": len(mesh.polygons),
        "applied": True,
        "rolled_back": False,
        "atomic": True,
        **_write_epilogue(),
        "scene": fingerprint.diff(before_fp, fingerprint.scene_fingerprint()),
    }


def _link_like(obj, new_obj) -> None:
    """把新对象放进源对象所在的 collection（没有就放场景根 collection）。"""
    collection = obj.users_collection[0] if obj.users_collection else bpy.context.scene.collection
    collection.objects.link(new_obj)


def _matrix_list(matrix) -> list[float]:
    return [round(float(matrix[row][col]), 6) for row in range(4) for col in range(4)]


def op_duplicate_object(params: dict) -> dict:
    """复制一个对象（连同修改器与父级）；`linked=False` 时 mesh 数据也独立复制。

    `new_name` 已存在就报 NAME_EXISTS，不复制。给的 location / rotation / scale 直接**覆盖**
    新对象对应的局部值（不是偏移语义）。返回与 get_object 同口径的摘要。
    """
    obj = _require_object(params, "duplicate_object")
    new_name = params.get("new_name")
    if not new_name or not isinstance(new_name, str):
        raise protocol.BridgeError("BAD_REQUEST", "duplicate_object 需要 new_name 参数")
    if bpy.data.objects.get(new_name) is not None:
        raise protocol.BridgeError(
            "NAME_EXISTS", f"场景里已经有名为 {new_name} 的对象，换个名字", name=new_name
        )
    linked = bool(params.get("linked"))
    overrides = {}
    for key in ("location", "rotation", "rotation_euler", "scale"):
        value = _read_triplet(params, key)
        if value is not None:
            overrides["rotation_euler" if key == "rotation" else key] = value

    before_fp = fingerprint.scene_fingerprint()
    new_obj = None
    copied_data = None
    try:
        new_obj = obj.copy()
        if not linked and getattr(obj, "data", None) is not None:
            copied_data = obj.data.copy()
            new_obj.data = copied_data
        new_obj.parent = obj.parent
        if obj.parent is not None:
            new_obj.matrix_parent_inverse = obj.matrix_parent_inverse.copy()
        _link_like(obj, new_obj)
        new_obj.name = new_name
        if new_obj.name != new_name:
            raise protocol.BridgeError(
                "NAME_EXISTS", f"名字 {new_name} 被占用（Blender 自动改名成 {new_obj.name}）",
                name=new_name,
            )
        for key, value in overrides.items():
            setattr(new_obj, key, value)
        view_layer = bpy.context.view_layer
        if view_layer is not None:
            view_layer.objects.active = new_obj
            new_obj.select_set(True)
        _refresh_view()
    except BaseException as exc:  # noqa: BLE001
        restored = True
        if new_obj is not None:
            try:
                bpy.data.objects.remove(new_obj, do_unlink=True)
            except Exception:  # noqa: BLE001
                restored = False
        if copied_data is not None and getattr(copied_data, "users", 0) == 0:
            try:
                bpy.data.meshes.remove(copied_data)
            except Exception:  # noqa: BLE001
                restored = False
        code = exc.code if isinstance(exc, protocol.BridgeError) else "WRITE_FAILED"
        message = exc.message if isinstance(exc, protocol.BridgeError) else f"{type(exc).__name__}: {exc}"
        details = dict(exc.extra) if isinstance(exc, protocol.BridgeError) else {}
        _fail_write(code, message, before_fp, restored, source=obj.name, **details)

    state.set_last_agent_object(new_obj.name)
    summary = _object_summary(new_obj)
    summary.update({
        "object": new_obj.name,
        "source": obj.name,
        "linked": linked,
        "applied": True,
        "rolled_back": False,
        "atomic": True,
        **_write_epilogue(),
        "scene": fingerprint.diff(before_fp, fingerprint.scene_fingerprint()),
    })
    return summary


def op_rename_object(params: dict) -> dict:
    """只改对象名；材质与 mesh 数据块的名字不跟改（它们可能被别的对象共用）。"""
    old_name = params.get("old_name")
    if not old_name:
        raise protocol.BridgeError("BAD_REQUEST", "rename_object 需要 old_name")
    obj = bpy.data.objects.get(old_name)
    if obj is None:
        raise protocol.BridgeError("NOT_FOUND", f"场景里没有名为 {old_name} 的对象")
    new_name = params.get("new_name")
    if not new_name or not isinstance(new_name, str):
        raise protocol.BridgeError("BAD_REQUEST", "rename_object 需要 new_name")
    existing = bpy.data.objects.get(new_name)
    if existing is not None and existing != obj:
        raise protocol.BridgeError(
            "NAME_EXISTS", f"场景里已经有名为 {new_name} 的对象，换个名字", name=new_name
        )

    before_fp = fingerprint.scene_fingerprint()
    if obj.name == new_name:
        return {
            "object": new_name, "old_name": old_name, "new_name": new_name,
            "changed": False, "applied": True, "rolled_back": False, "atomic": True,
            **_write_epilogue(),
            "scene": fingerprint.diff(before_fp, fingerprint.scene_fingerprint()),
        }
    try:
        obj.name = new_name
        if obj.name != new_name:
            raise protocol.BridgeError(
                "NAME_EXISTS", f"名字 {new_name} 被占用（Blender 自动改名成 {obj.name}）",
                name=new_name,
            )
    except BaseException as exc:  # noqa: BLE001
        restored = True
        try:
            obj.name = old_name
        except Exception:  # noqa: BLE001
            restored = False
        code = exc.code if isinstance(exc, protocol.BridgeError) else "WRITE_FAILED"
        message = exc.message if isinstance(exc, protocol.BridgeError) else f"{type(exc).__name__}: {exc}"
        details = dict(exc.extra) if isinstance(exc, protocol.BridgeError) else {}
        _fail_write(code, message, before_fp, restored, object=old_name, **details)

    state.set_last_agent_object(new_name)
    return {
        "object": new_name,
        "old_name": old_name,
        "new_name": new_name,
        "changed": True,
        "data_name": getattr(obj.data, "name", None) if getattr(obj, "data", None) else None,
        "materials": [slot.material.name if slot.material else None for slot in obj.material_slots],
        "applied": True,
        "rolled_back": False,
        "atomic": True,
        **_write_epilogue(),
        "scene": fingerprint.diff(before_fp, fingerprint.scene_fingerprint()),
    }


def op_select_objects(params: dict) -> dict:
    """按名字设选择集：`mode=replace` 先清空再选，`add` 追加；最后一个找到的对象设为 active。"""
    names = _read_name_list(params, "names", MAX_SELECT_BATCH, "select_objects")
    mode = str(params.get("mode") or "replace").strip().lower()
    if mode not in ("replace", "add"):
        raise protocol.BridgeError("BAD_REQUEST", f"mode 必须是 replace 或 add，收到 {mode!r}")
    view_layer = bpy.context.view_layer
    if view_layer is None:
        raise protocol.BridgeError("WRITE_FAILED", "拿不到 view_layer")

    before_fp = fingerprint.scene_fingerprint()
    if mode == "replace":
        for obj in view_layer.objects:
            obj.select_set(False)
    selected: list[str] = []
    not_found: list[str] = []
    last = None
    for name in names:
        obj = bpy.data.objects.get(name)
        if obj is None:
            not_found.append(name)
            continue
        obj.select_set(True)
        selected.append(obj.name)
        last = obj
    if last is not None:
        view_layer.objects.active = last
        state.set_last_agent_object(last.name)
    return {
        "selected": selected,
        "not_found": not_found,
        "count": len(selected),
        "mode": mode,
        "active": last.name if last else None,
        "applied": True,
        "rolled_back": False,
        "atomic": True,
        **_write_epilogue(),
        "scene": fingerprint.diff(before_fp, fingerprint.scene_fingerprint()),
    }


def _world_delta(before, after) -> float:
    return max(abs(float(a) - float(b)) for a, b in zip(_matrix_list(before), _matrix_list(after)))


def op_set_parent(params: dict) -> dict:
    """给对象设父级；`parent=None` 表示解父。不做 join（合并对象另说，且不可逆）。

    `keep_transform=True` 用 `matrix_parent_inverse` 保住世界位置：父子建立后 child 的
    世界矩阵不变（实测容差 1e-4，超了回滚并报 WRITE_FAILED）。
    """
    child_name = params.get("child")
    if not child_name:
        raise protocol.BridgeError("BAD_REQUEST", "set_parent 需要 child")
    child = bpy.data.objects.get(child_name)
    if child is None:
        raise protocol.BridgeError("NOT_FOUND", f"场景里没有名为 {child_name} 的对象")
    parent_name = params.get("parent")
    parent = None
    if parent_name not in (None, ""):
        parent = bpy.data.objects.get(parent_name)
        if parent is None:
            raise protocol.BridgeError("NOT_FOUND", f"场景里没有名为 {parent_name} 的对象")
        if parent == child:
            raise protocol.BridgeError("BAD_REQUEST", "对象不能把自己设成父级")
        ancestor = parent.parent
        while ancestor is not None:
            if ancestor == child:
                raise protocol.BridgeError(
                    "BAD_REQUEST", f"不能把 {child_name} 设成 {parent_name} 的父级：会形成循环"
                )
            ancestor = ancestor.parent
    keep_transform = params.get("keep_transform")
    keep_transform = True if keep_transform is None else bool(keep_transform)

    _refresh_view()
    world_before = child.matrix_world.copy()
    before_fp = fingerprint.scene_fingerprint()
    try:
        child.parent = parent
        if parent is not None:
            child.matrix_parent_inverse = parent.matrix_world.inverted()
        if keep_transform:
            child.matrix_world = world_before
        _refresh_view()
        world_after = child.matrix_world.copy()
        if keep_transform and _world_delta(world_before, world_after) > 1e-4:
            raise protocol.BridgeError(
                "WRITE_FAILED",
                f"保世界位置失败：矩阵偏差 {_world_delta(world_before, world_after):.6f} > 1e-4",
                world_before=_matrix_list(world_before),
                world_after=_matrix_list(world_after),
            )
    except BaseException as exc:  # noqa: BLE001
        restored = True
        try:
            child.parent = None
            child.matrix_world = world_before
            _refresh_view()
        except Exception:  # noqa: BLE001
            restored = False
        code = exc.code if isinstance(exc, protocol.BridgeError) else "WRITE_FAILED"
        message = exc.message if isinstance(exc, protocol.BridgeError) else f"{type(exc).__name__}: {exc}"
        details = dict(exc.extra) if isinstance(exc, protocol.BridgeError) else {}
        _fail_write(code, message, before_fp, restored, child=child_name, **details)

    state.set_last_agent_object(child.name)
    return {
        "child": child.name,
        "parent": parent.name if parent else None,
        "keep_transform": keep_transform,
        "world_before": _matrix_list(world_before),
        "world_after": _matrix_list(world_after),
        "applied": True,
        "rolled_back": False,
        "atomic": True,
        **_write_epilogue(),
        "scene": fingerprint.diff(before_fp, fingerprint.scene_fingerprint()),
    }


VIEW_PRESETS = {
    "front": "FRONT",
    "back": "BACK",
    "left": "LEFT",
    "right": "RIGHT",
    "top": "TOP",
    "bottom": "BOTTOM",
}


def _read_optional_bool(params: dict, key: str) -> bool | None:
    if key not in params or params[key] is None:
        return None
    value = params[key]
    if not isinstance(value, bool):
        raise protocol.BridgeError(
            "BAD_REQUEST", f"{key} 必须是布尔值（收到 {value!r}）",
            parameter=key, received=value,
        )
    return value


def op_set_visibility(params: dict) -> dict:
    """改对象的视口/渲染可见性（原生 hide_viewport / hide_render）。

    `name` 与 `names` 二选一；批量 1–500 条，部分不存在进 `not_found`，全部不存在才报
    NOT_FOUND。`hide_viewport` / `hide_render` 至少给一个。**不用** `obj.hide_set()`：
    那个是绑选择集的视口算子，语义不是持久可见性。
    """
    name = params.get("name")
    names = params.get("names")
    if name and names:
        raise protocol.BridgeError("BAD_REQUEST", "name 与 names 只能给一个")
    hide_viewport = _read_optional_bool(params, "hide_viewport")
    hide_render = _read_optional_bool(params, "hide_render")
    if hide_viewport is None and hide_render is None:
        raise protocol.BridgeError(
            "BAD_REQUEST", "hide_viewport 与 hide_render 至少给一个"
        )

    if names is not None:
        targets = _read_name_list(params, "names", MAX_DELETE_BATCH, "set_visibility")
    else:
        obj = _require_object(params, "set_visibility")
        targets = [obj.name]

    before_fp = fingerprint.scene_fingerprint()
    changed: list[dict] = []
    not_found: list[str] = []
    try:
        for target_name in targets:
            obj = bpy.data.objects.get(target_name)
            if obj is None:
                not_found.append(target_name)
                continue
            if hide_viewport is not None:
                obj.hide_viewport = hide_viewport
            if hide_render is not None:
                obj.hide_render = hide_render
            changed.append({
                "name": obj.name,
                "hide_viewport": bool(obj.hide_viewport),
                "hide_render": bool(obj.hide_render),
            })
        _refresh_view()
    except Exception as exc:  # noqa: BLE001
        _fail_write(
            "WRITE_FAILED", f"{type(exc).__name__}: {exc}", before_fp, False,
            changed=changed, not_found=not_found, count=len(changed),
        )

    if not changed:
        raise protocol.BridgeError(
            "NOT_FOUND", f"这些名字在场景里都不存在：{not_found}",
            not_found=not_found, count=0,
        )
    state.set_last_agent_object(changed[-1]["name"])
    return {
        "objects": changed,
        "changed": [item["name"] for item in changed],
        "not_found": not_found,
        "count": len(changed),
        "applied": True,
        "rolled_back": False,
        "atomic": True,
        **_write_epilogue(),
        "scene": fingerprint.diff(before_fp, fingerprint.scene_fingerprint()),
    }


VIEW_SHADING_ENUMS = {
    "light": ("STUDIO", "MATCAP", "FLAT"),
    "color_type": ("MATERIAL", "OBJECT", "RANDOM", "VERTEX", "TEXTURE", "SINGLE"),
}


def _bbox_center(objects) -> Vector:
    """返回一组对象世界坐标包围盒的中心；没有可用对象时报 BAD_REQUEST。"""
    points = []
    for obj in objects:
        corners = getattr(obj, "bound_box", None)
        if not corners:
            continue
        for corner in corners:
            points.append(obj.matrix_world @ Vector(corner))
    if not points:
        raise protocol.BridgeError("BAD_REQUEST", "场景里没有可用的 MESH 包围盒")
    low = Vector((min(p.x for p in points), min(p.y for p in points), min(p.z for p in points)))
    high = Vector((max(p.x for p in points), max(p.y for p in points), max(p.z for p in points)))
    return (low + high) * 0.5


def _free_view_target(raw) -> tuple[Vector, str | None]:
    """解析 target：None=全场景 MESH，字符串=对象，三元素数组=直接坐标。"""
    if raw is None:
        meshes = [obj for obj in bpy.context.scene.objects if obj.type == "MESH"]
        if not meshes:
            raise protocol.BridgeError("BAD_REQUEST", "target 缺省时需要场景里有 MESH 对象")
        return _bbox_center(meshes), None
    if isinstance(raw, str):
        obj = bpy.data.objects.get(raw)
        if obj is None:
            raise protocol.BridgeError("NOT_FOUND", f"target 对象不存在：{raw!r}")
        return _bbox_center([obj]), obj.name
    if isinstance(raw, (list, tuple)):
        if len(raw) != 3:
            raise protocol.BridgeError(
                "BAD_REQUEST", f"target 坐标必须是 3 个数字（收到 {raw!r}）",
                received=raw,
            )
        try:
            values = [float(v) for v in raw]
        except (TypeError, ValueError) as exc:
            raise protocol.BridgeError(
                "BAD_REQUEST", f"target 坐标必须是 3 个数字（收到 {raw!r}）",
                received=raw,
            ) from exc
        if not all(math.isfinite(v) for v in values):
            raise protocol.BridgeError(
                "BAD_REQUEST", f"target 坐标不能含 NaN/Inf（收到 {raw!r}）",
                received=raw,
            )
        return Vector(values), None
    raise protocol.BridgeError(
        "BAD_REQUEST", f"target 只能是对象名或 [x, y, z]（收到 {raw!r}）",
        received=raw,
    )


def op_set_view(params: dict) -> dict:
    """调整当前 3D 视口：标准 preset，或任意球面机位（读操作，不置脏）。

    角度约定（自由机位）：
      `azimuth=0` 朝 -Y（角色正面）；绕 Z 轴、从 +Z 俯视逆时针为正。
      `elevation=0` 水平视线；正值抬高俯视，负值压低仰视。
    `target` 缺省 = 场景全部 MESH 的包围盒中心；字符串取该对象世界包围盒中心；
    三元素数组直接用。`preset` 与自由机位参数（azimuth/elevation/distance/target）互斥。
    自由机位要求 azimuth / elevation / distance 三个都给；`frame_all` 只在 preset 模式生效。
    后台模式（`blender -b`）没有 3D 视口，统一报 NO_VIEWPORT。不建临时相机。
    """
    preset_raw = params.get("preset")
    preset = str(preset_raw or "").strip().lower()
    free_keys = ("azimuth", "elevation", "distance", "target")
    free_given = [key for key in free_keys if params.get(key) is not None]
    if preset_raw and free_given:
        raise protocol.BridgeError(
            "BAD_REQUEST",
            f"preset 与自由机位参数互斥；同时收到 preset={preset_raw!r} 和 {free_given}",
        )

    if preset_raw:
        axis = VIEW_PRESETS.get(preset)
        if axis is None:
            raise protocol.BridgeError(
                "BAD_REQUEST",
                f"preset 必须是 {sorted(VIEW_PRESETS)} 之一（收到 {preset_raw!r}）",
                received=preset_raw,
            )
        frame_all = bool(params.get("frame_all", True))
        if bpy.app.background:
            raise protocol.BridgeError(
                "NO_VIEWPORT", "当前没有 3D 视口：后台模式（blender -b）无法调整视图"
            )
        found = capture._find_view3d()
        if found is None:
            raise protocol.BridgeError(
                "NO_VIEWPORT", "当前没有 3D 视口：后台模式（blender -b）无法调整视图"
            )
        window, area, region = found
        with bpy.context.temp_override(window=window, area=area, region=region):
            bpy.ops.view3d.view_axis(type=axis)
            if frame_all:
                bpy.ops.view3d.view_all()
        return {
            "mode": "preset",
            "preset": preset,
            "axis": axis,
            "frame_all": frame_all,
            "region": {"width": region.width, "height": region.height},
        }

    if not free_given:
        raise protocol.BridgeError(
            "BAD_REQUEST", "需要 preset，或 azimuth / elevation / distance 自由机位参数"
        )
    missing = [key for key in ("azimuth", "elevation", "distance")
               if params.get(key) is None]
    if missing:
        raise protocol.BridgeError(
            "BAD_REQUEST", f"自由机位需要这些参数：{missing}",
            missing=missing,
        )
    try:
        azimuth = float(params["azimuth"])
        elevation = float(params["elevation"])
        distance = float(params["distance"])
    except (TypeError, ValueError) as exc:
        raise protocol.BridgeError(
            "BAD_REQUEST", "azimuth / elevation / distance 必须是数字"
        ) from exc
    if not all(math.isfinite(v) for v in (azimuth, elevation, distance)):
        raise protocol.BridgeError("BAD_REQUEST", "角度与距离不能是 NaN/Inf")
    if distance <= 0:
        raise protocol.BridgeError(
            "BAD_REQUEST", f"distance 必须 > 0（收到 {distance!r}）",
            received=params["distance"],
        )
    target, target_name = _free_view_target(params.get("target"))

    if bpy.app.background:
        raise protocol.BridgeError(
            "NO_VIEWPORT", "当前没有 3D 视口：后台模式（blender -b）无法调整视图"
        )
    found = capture._find_view3d()
    if found is None:
        raise protocol.BridgeError(
            "NO_VIEWPORT", "当前没有 3D 视口：后台模式（blender -b）无法调整视图"
        )
    _window, _area, region = found
    az = math.radians(azimuth)
    el = math.radians(elevation)
    offset = Vector((
        distance * math.cos(el) * math.sin(az),
        -distance * math.cos(el) * math.cos(az),
        distance * math.sin(el),
    ))
    view_location = target + offset
    region_3d = region.data
    region_3d.view_location = view_location
    region_3d.view_rotation = (target - view_location).to_track_quat("-Z", "Y")
    region_3d.view_distance = distance
    return {
        "mode": "free",
        "azimuth": azimuth,
        "elevation": elevation,
        "distance": distance,
        "target": [round(v, 6) for v in target],
        "target_name": target_name,
        "view_location": [round(v, 6) for v in view_location],
        "view_distance": distance,
        "frame_all": False,
        "region": {"width": region.width, "height": region.height},
    }


def op_set_viewport_shading(params: dict) -> dict:
    """改当前 3D 视口的显示 shading（读操作：不改对象/材质，不置脏）。

    `light` ∈ STUDIO / MATCAP / FLAT；`color_type` ∈ MATERIAL / OBJECT / RANDOM / VERTEX /
    TEXTURE / SINGLE；`show_cavity` / `show_shadows` / `show_specular_highlight` 为 bool。
    至少给一个。只改视口显示：材质 roughness / specular 与最终静帧渲染不归本工具
    （Solid 模式不渲染材质高光）；后台模式统一报 NO_VIEWPORT。
    """
    keys = ("light", "color_type", "show_cavity", "show_shadows", "show_specular_highlight")
    given = [key for key in keys if params.get(key) is not None]
    if not given:
        raise protocol.BridgeError("BAD_REQUEST", "至少要给一个视口 shading 参数")

    normalized = {}
    for key in ("light", "color_type"):
        raw = params.get(key)
        if raw is None:
            continue
        text = str(raw).strip().upper()
        allowed = VIEW_SHADING_ENUMS[key]
        if text not in allowed:
            raise protocol.BridgeError(
                "BAD_REQUEST",
                f"{key} 必须是 {list(allowed)} 之一（收到 {raw!r}）",
                parameter=key, received=raw,
            )
        normalized[key] = text
    for key in ("show_cavity", "show_shadows", "show_specular_highlight"):
        raw = params.get(key)
        if raw is None:
            continue
        if not isinstance(raw, bool):
            raise protocol.BridgeError(
                "BAD_REQUEST", f"{key} 必须是布尔值（收到 {raw!r}）",
                parameter=key, received=raw,
            )
        normalized[key] = raw

    if bpy.app.background:
        raise protocol.BridgeError(
            "NO_VIEWPORT", "当前没有 3D 视口：后台模式（blender -b）无法调整视口显示"
        )
    found = capture._find_view3d()
    if found is None:
        raise protocol.BridgeError(
            "NO_VIEWPORT", "当前没有 3D 视口：后台模式（blender -b）无法调整视口显示"
        )
    _window, area, _region = found
    shading = area.spaces.active.shading
    if shading is None:
        raise protocol.BridgeError("NO_VIEWPORT", "当前 3D 视口没有 shading 设置")
    before = {key: getattr(shading, key) for key in keys}
    for key, value in normalized.items():
        setattr(shading, key, value)
    after = {key: getattr(shading, key) for key in keys}
    return {
        "before": before,
        "after": after,
        "changed": sorted(normalized),
        "applied": True,
        "rolled_back": False,
        "atomic": True,
        "region": {"width": area.width, "height": area.height},
    }


def _undo_push() -> bool:
    try:
        bpy.ops.ed.undo_push(message="blmcp execute_code")
        return True
    except Exception:  # noqa: BLE001
        return False


def _undo_attempt() -> bool:
    """尽力撤销一步。

    注意：后台模式（-b）下 `bpy.ops.ed.undo.poll()` 恒为 False，但直接调用有时能成、
    有时抛 "context is incorrect"，而且成的那次究竟撤的是哪一步无法确认。
    所以这里只把返回值当参考，真正的结论由指纹验收给出。
    """
    try:
        bpy.ops.ed.undo()
        return True
    except Exception:  # noqa: BLE001
        return False


def _refresh_view() -> None:
    try:
        bpy.context.view_layer.update()
    except Exception:  # noqa: BLE001
        pass


def op_execute_code(params: dict) -> dict:
    """执行任意 Python。风险等级与结构化写不同，MCP 侧单独开关、默认关。

    原子性说实话：任意代码没法通用地回滚。
      - 抛异常时尽力 undo 一步，然后**用场景指纹验收**：指纹回到调用前才算真的回滚了。
      - 回滚不成立就如实返回 rolled_back=False / atomic=False，并给出 scene.changed，
        让调用方自己判断场景到底动没动。
    """
    code = params.get("code")
    if not isinstance(code, str) or not code.strip():
        raise protocol.BridgeError("BAD_REQUEST", "execute_code 需要非空的 code 字符串")
    if len(code.encode("utf-8")) > MAX_CODE_BYTES:
        raise protocol.BridgeError("TOO_LARGE", f"代码超过 {MAX_CODE_BYTES} 字节")

    before_fp = fingerprint.scene_fingerprint()
    pushed = _undo_push()
    buffer = io.StringIO()
    namespace: dict[str, Any] = {
        "__name__": "__blmcp_exec__",
        "bpy": bpy,
        "context": bpy.context,
        "result": None,
    }
    started = time.perf_counter()
    try:
        with contextlib.redirect_stdout(buffer):
            exec(compile(code, "<blmcp>", "exec"), namespace)  # noqa: S102 - 这是本工具的功能
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        _refresh_view()
        _mark_dirty()  # 代码可能什么都没改，但没法判断，按「改过」记账（与 undo_push 同一口径）
        state.mark_activity()
        return {
            "applied": True,
            "rolled_back": False,
            "atomic": True,
            "error": None,
            "result": _safe_repr(namespace.get("result")),
            "output": buffer.getvalue()[:MAX_OUTPUT_CHARS],
            "elapsed_ms": elapsed_ms,
            "undo_pushed": pushed,
            "scene": fingerprint.diff(before_fp, fingerprint.scene_fingerprint()),
        }
    except BaseException as exc:  # noqa: BLE001 - 包括 SystemExit 之类
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        undo_attempted = _undo_attempt()
        _refresh_view()
        after_fp = fingerprint.scene_fingerprint()
        scene = fingerprint.diff(before_fp, after_fp)
        # 只有指纹确实回到调用前，才敢说「回滚了」
        rolled_back = bool(undo_attempted and scene.get("changed") is False)
        message = f"{type(exc).__name__}: {exc}"
        raise protocol.BridgeError(
            "EXECUTE_FAILED",
            message,
            applied=False,
            rolled_back=rolled_back,
            atomic=rolled_back,
            undo_attempted=undo_attempted,
            undo_pushed=pushed,
            error=message,
            output=buffer.getvalue()[:MAX_OUTPUT_CHARS],
            elapsed_ms=elapsed_ms,
            scene=scene,
        ) from exc


def _safe_repr(value: Any) -> str | None:
    if value is None:
        return None
    try:
        return repr(value)[:MAX_OUTPUT_CHARS]
    except Exception:  # noqa: BLE001
        return "<无法表示>"


def _file_facts(path: str) -> dict:
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0
    return {"path": path, "bytes": size, "size": _human_size(size)}


def _human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024.0 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{size} B"


def _validated_output(params: dict, suffix: str, op_name: str) -> str:
    """白名单校验：用 paths 模块做，报错码原样透出去。"""
    try:
        return paths.validate_output_path(params.get("path"), params.get("roots"), suffix)
    except paths.PathRejected as exc:
        raise protocol.BridgeError(exc.code, f"{op_name}: {exc.message}", **exc.extra) from exc


def _current_file_facts() -> dict:
    scene = bpy.context.scene
    return {
        "filepath": bpy.data.filepath,
        **dirty_facts(),
        "object_count": len(bpy.data.objects),
        "scene": scene.name if scene is not None else None,
    }


def op_open_blend(params: dict) -> dict:
    """把已有 .blend 装载到**当前**这个 Blender 实例里。

    几个刻意这么定的地方（改之前先读一遍）：

    1. 路径受**写出同一套白名单**约束（`--allow-save-root`）。能读全盘 = 把用户的机器摊开
       给模型看，装载不能当后门。
    2. **不预检文件头 magic**。`.blend` 的头部版本号编码规则不稳定，自己猜容易把好文件判坏、
       把坏文件判好。交给 `bpy.ops.wm.open_mainfile` 判，捕获异常把原始错误回显出去。
    3. **脏就拒**（`dirty`，即 `is_dirty or dirty_since_save`）且 `force=False`。GUI 下 Blender 会弹
       「保存修改？」，agent 拿不到弹窗，只能靠这道闸。**只看 `is_dirty` 不够**：本插件的写走
       bmesh / 属性直赋，绕过 undo 系统，`is_dirty` 会一直是 False（真机实测），agent 刚建的对象
       会在这里被静默丢掉。返回里带 `is_dirty` / `dirty_source` / 当前 filepath / 对象数。
    4. `open_mainfile` 换掉整个 `bpy.data`。实测（5.3.1）**原 timer 仍注册着**，但我们仍重新
       `ensure_pump()` 一次（幂等），并把 `timer_registered` 等事实回给调用方 —— 不许只说「已打开」。
       真正要防的是「socket 活着但没人取活」，所以证据里必须有 pump 的注册态。
    """
    try:
        target = paths.validate_load_path(params.get("path"), params.get("roots"), ".blend")
    except paths.PathRejected as exc:
        raise protocol.BridgeError(exc.code, f"open_blend: {exc.message}", **exc.extra) from exc

    force = bool(params.get("force"))
    before = _current_file_facts()
    if before["dirty"] and not force:
        raise protocol.BridgeError(
            "DIRTY_FILE",
            f"当前场景有未保存的修改（filepath={before['filepath'] or '（未保存到文件）'}，"
            f"{before['object_count']} 个对象，dirty_source={before['dirty_source']}）。"
            "打开新文件会丢掉这些修改；确认要丢掉就再调一次 open_blend 并传 force=True",
            applied=False,
            is_dirty=bool(before["is_dirty"]),
            dirty_source=before["dirty_source"],
            dirty_since_save=bool(before["dirty_since_save"]),
            filepath=before["filepath"],
            object_count=before["object_count"],
            hint_force=True,
        )

    try:
        bpy.ops.wm.open_mainfile(filepath=target)
    except BaseException as exc:  # noqa: BLE001 - 坏文件就坏在这里，原始错误要原样给出去
        raise protocol.BridgeError(
            "OPEN_FAILED",
            f"open_blend 失败（Blender 自己拒绝了 {target}）：{type(exc).__name__}: {exc}",
            applied=False,
            path=target,
            previous_file=before["filepath"],
            # 失败时 bpy.data 可能已经被换了一半，把现场一起给出去便于判断
            filepath=bpy.data.filepath,
            object_count=len(bpy.data.objects),
        ) from exc

    # 走到这里 bpy.data 已是新文件的；按 5.3.1 实测原 timer 仍注册着，但重注册是幂等的，
    # 不能指望它 —— 打开后 pump 停了的话 socket 活着也没人取活。
    from . import runtime  # 局部 import：runtime → bridge_server → ops 会成环

    pump = runtime.ensure_pump()
    _clear_dirty()  # 新文件按它自己的状态算脏，从磁盘装载的内容不算「未保存」
    landed = bpy.data.filepath
    same = os.path.normcase(os.path.abspath(landed or "")) == os.path.normcase(
        os.path.abspath(target)
    )
    objects = [obj.name for obj in bpy.data.objects]
    scene = bpy.context.scene
    facts = _file_facts(target)
    readback = {
        "filepath_matches": bool(same),
        "objects_readable": len(objects),
        "scenes_readable": len(bpy.data.scenes),
        "timer_registered": bool(pump.get("timer_registered")),
        "addon_version": ADDON_VERSION,
    }
    ok = bool(same and readback["scenes_readable"] > 0 and readback["timer_registered"])
    facts.update(
        {
            "applied": True,
            "rolled_back": False,
            "atomic": False,  # 换掉整个 bpy.data，没法回滚到上一个场景
            "force": force,
            "previous_file": before["filepath"],
            "previous_dirty": before["dirty"],
            "previous_object_count": before["object_count"],
            "filepath": landed,
            "filepath_matches": bool(same),
            "scene": scene.name if scene is not None else None,
            "object_count": len(objects),
            "objects": objects[:40],
            "objects_truncated": len(objects) > 40,
            **dirty_facts(),
            "addon_version": ADDON_VERSION,
            "blender_version": bpy.app.version_string,
            "pump": pump,
            "self_check": {"ok": ok, **readback},
        }
    )
    return facts


def op_save_blend(params: dict) -> dict:
    """把当前场景另存为 .blend。

    这是唯一会写磁盘的地方之一，所以路径必须落在白名单根目录内（`--allow-save-root`）。
    不做回滚：文件已经落盘就是落盘了，失败时只删掉这次写出的残文件，并在返回里说清。
    """
    target = _validated_output(params, ".blend", "save_blend")
    before_fp = fingerprint.scene_fingerprint()
    previous_file = bpy.data.filepath
    try:
        bpy.ops.wm.save_as_mainfile(filepath=target, copy=False)
    except BaseException as exc:  # noqa: BLE001
        with contextlib.suppress(OSError):
            if os.path.exists(target):
                os.remove(target)
        message = f"{type(exc).__name__}: {exc}"
        raise protocol.BridgeError(
            "SAVE_FAILED",
            f"save_blend 失败：{message}",
            applied=False,
            rolled_back=False,
            atomic=False,
            path=target,
            scene=fingerprint.diff(before_fp, fingerprint.scene_fingerprint()),
        ) from exc
    if not os.path.exists(target):
        raise protocol.BridgeError(
            "SAVE_FAILED", f"save_as_mainfile 返回了但目标文件不存在：{target}", path=target
        )
    facts = _file_facts(target)
    _clear_dirty()  # 落盘了：自记账清掉（is_dirty 也由 Blender 自己清了）
    facts.update(
        {
            "applied": True,
            "rolled_back": False,
            "atomic": True,
            "previous_file": previous_file,
            **dirty_facts(),
            "scene": fingerprint.diff(before_fp, fingerprint.scene_fingerprint()),
        }
    )
    return facts


def op_export_glb(params: dict) -> dict:
    """导出一个 .glb（给非 Blender 的人看成果用）。

    `selection=True` 只导选中对象，否则导整个场景。同样受白名单约束。
    导出算子没生成文件就报错，生成了但中途抛错把残文件删掉，不留半截 glb。
    """
    target = _validated_output(params, ".glb", "export_glb")
    use_selection = bool(params.get("selection"))
    if use_selection:
        selected = [obj for obj in bpy.context.scene.objects if obj.select_get()]
        if not selected:
            raise protocol.BridgeError(
                "BAD_REQUEST", "selection=true 但当前没有选中的对象；先选中再导，或改用 selection=false"
            )
    before_fp = fingerprint.scene_fingerprint()
    try:
        bpy.ops.export_scene.gltf(filepath=target, export_format="GLB", use_selection=use_selection)
    except BaseException as exc:  # noqa: BLE001
        with contextlib.suppress(OSError):
            if os.path.exists(target):
                os.remove(target)
        raise protocol.BridgeError(
            "EXPORT_FAILED",
            f"export_glb 失败：{type(exc).__name__}: {exc}",
            applied=False,
            rolled_back=False,
            atomic=False,
            path=target,
            scene=fingerprint.diff(before_fp, fingerprint.scene_fingerprint()),
        ) from exc
    if not os.path.exists(target):
        raise protocol.BridgeError(
            "EXPORT_FAILED",
            f"glTF 导出算子返回了但目标文件不存在：{target}（检查场景里是否真的有待导出对象）",
            path=target,
        )
    facts = _file_facts(target)
    facts.update(
        {
            "applied": True,
            "rolled_back": False,
            "atomic": True,
            "selection": use_selection,
            "scene": fingerprint.diff(before_fp, fingerprint.scene_fingerprint()),
        }
    )
    return facts


OPS: dict[str, Callable[[dict], Any]] = {
    protocol.OP_HELLO: op_hello,
    protocol.OP_PING: op_ping,
    protocol.OP_GET_SCENE_STATE: op_get_scene_state,
    protocol.OP_LIST_OBJECTS: op_list_objects,
    protocol.OP_GET_OBJECT: op_get_object,
    protocol.OP_SNAPSHOT: op_snapshot,
    protocol.OP_GET_PAUSE_STATE: op_get_pause_state,
    protocol.OP_SET_OBJECT_TRANSFORM: op_set_object_transform,
    protocol.OP_EXECUTE_CODE: op_execute_code,
    protocol.OP_CREATE_PRIMITIVE: op_create_primitive,
    protocol.OP_DELETE_OBJECT: op_delete_object,
    protocol.OP_DUPLICATE_OBJECT: op_duplicate_object,
    protocol.OP_RENAME_OBJECT: op_rename_object,
    protocol.OP_SELECT_OBJECTS: op_select_objects,
    protocol.OP_SET_PARENT: op_set_parent,
    protocol.OP_SET_VISIBILITY: op_set_visibility,
    protocol.OP_SET_VIEW: op_set_view,
    protocol.OP_SET_MATERIAL_COLOR: op_set_material_color,
    protocol.OP_ADD_MODIFIER: op_add_modifier,
    protocol.OP_SET_MODIFIER_PARAM: op_set_modifier_param,
    protocol.OP_REMOVE_MODIFIER: op_remove_modifier,
    protocol.OP_SET_VIEWPORT_SHADING: op_set_viewport_shading,
    protocol.OP_SET_SHADING: op_set_shading,
    protocol.OP_SAVE_BLEND: op_save_blend,
    protocol.OP_EXPORT_GLB: op_export_glb,
    protocol.OP_OPEN_BLEND: op_open_blend,
}
