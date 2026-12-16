"""插件侧的操作实现：全部在主线程执行，只读为主。

OPS 里的函数签名统一为 fn(params: dict) -> Any，异常用 BridgeError 表达。
"""

from __future__ import annotations

import base64
import contextlib
import io
import time
from typing import Any, Callable

import bpy

from . import capture, fingerprint, protocol, state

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
    """
    name = params.get("name")
    if not name:
        raise protocol.BridgeError("BAD_REQUEST", "set_object_transform 需要 name 参数")
    obj = bpy.data.objects.get(name)
    if obj is None:
        raise protocol.BridgeError("NOT_FOUND", f"场景里没有名为 {name} 的对象")

    targets = {}
    for key in TRANSFORM_KEYS:
        value = _read_triplet(params, key)
        if value is not None:
            targets[key] = value
    if not targets:
        raise protocol.BridgeError(
            "BAD_REQUEST", "至少给 location / rotation_euler / scale 之一"
        )

    before = {key: tuple(float(v) for v in getattr(obj, key)) for key in targets}
    before_fp = fingerprint.scene_fingerprint()
    try:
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
        "before": {key: list(value) for key, value in before.items()},
        "after": {key: list(value) for key, value in after.items()},
        "scene": fingerprint.diff(before_fp, fingerprint.scene_fingerprint()),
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
}
