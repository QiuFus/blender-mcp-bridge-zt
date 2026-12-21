"""阶段 7 批 C（0.9.3 / 0.9.4）：remove_modifier / mute 开关 / 自由机位 / 视口 shading。

    blender -b --factory-startup --python-exit-code 1 --python tests/phase7d_test.py

后台模式没有 3D 视口：set_view 自由机位与 set_viewport_shading 都必须走 NO_VIEWPORT；
合法 shading 的 after 快照由 tests/gui_093.py 在 GUI 里断言。
"""

from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import bpy  # noqa: E402

from blender_mcp_bridge.blmcp import ops, protocol  # noqa: E402

RESULT: dict = {"checks": [], "failures": []}


def record(name: str, ok: bool, detail: str = "") -> None:
    RESULT["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
    if not ok:
        RESULT["failures"].append(f"{name}: {detail}")


def reset_scene() -> None:
    bpy.ops.wm.read_factory_settings(use_empty=True)
    ops._clear_dirty()


def expect_error(fn, payload: dict) -> dict:
    try:
        fn(payload)
    except protocol.BridgeError as exc:
        return {"code": exc.code, "message": exc.message, "extra": exc.extra}
    return {"code": "NO_ERROR"}


def evaluated_counts(obj) -> tuple[int, int]:
    depsgraph = bpy.context.evaluated_depsgraph_get()
    depsgraph.update()
    evaluated = obj.evaluated_get(depsgraph)
    mesh = evaluated.to_mesh()
    try:
        return len(mesh.vertices), len(mesh.polygons)
    finally:
        evaluated.to_mesh_clear()


def stage_remove_modifier() -> None:
    reset_scene()
    ops.op_create_primitive({"type": "cube", "name": "Host", "size": 2.0})
    ops.op_create_primitive({"type": "cube", "name": "Cutter", "size": 1.0})
    host = bpy.data.objects["Host"]
    base = evaluated_counts(host)
    added = ops.op_add_modifier({
        "name": "Host", "type": "boolean",
        "params": {"operation": "DIFFERENCE", "object": "Cutter", "solver": "EXACT"},
    })
    active = evaluated_counts(host)
    record("remove_pre_boolean", active != base, f"base={base} active={active}")
    record("remove_modifier_written", bool(added.get("undo_pushed")),
           f"undo_pushed={added.get('undo_pushed')}")

    removed = ops.op_remove_modifier({"name": "Host", "modifier": added["modifier"]})
    record("remove_modifier_applied", removed.get("applied") is True,
           json.dumps(removed, ensure_ascii=False)[:200])
    record("remove_modifier_type", removed.get("type") == "BOOLEAN",
           f"type={removed.get('type')}")
    record("remove_modifier_list_empty",
           len(host.modifiers) == 0 and removed.get("remaining_count") == 0,
           f"modifiers={len(host.modifiers)} remaining={removed.get('remaining_count')}")
    back = evaluated_counts(host)
    record("remove_modifier_geometry_back", back == base, f"base={base} after={back}")
    record("remove_modifier_once_undo",
           removed.get("undo_pushed") is True,
           f"undo_pushed={removed.get('undo_pushed')}")

    missing = expect_error(ops.op_remove_modifier, {
        "name": "Host", "modifier": "NoSuchModifier",
    })
    record("remove_modifier_missing_modifier",
           missing["code"] == "NOT_FOUND"
           and missing["extra"].get("modifiers") == [],
           f"err={json.dumps(missing, ensure_ascii=False)[:220]}")
    record("remove_modifier_missing_object",
           expect_error(ops.op_remove_modifier, {
               "name": "NoSuchObject", "modifier": "X",
           })["code"] == "NOT_FOUND")


def stage_mute() -> None:
    reset_scene()
    ops.op_create_primitive({"type": "cube", "name": "Host", "size": 2.0})
    ops.op_create_primitive({"type": "cube", "name": "Cutter", "size": 1.0})
    host = bpy.data.objects["Host"]
    base = evaluated_counts(host)
    body = ops.op_add_modifier({
        "name": "Host", "type": "boolean",
        "params": {"operation": "DIFFERENCE", "object": "Cutter", "solver": "EXACT"},
    })
    active = evaluated_counts(host)
    record("mute_pre_geometry", active != base, f"base={base} active={active}")

    muted = ops.op_set_modifier_param({
        "name": "Host", "modifier": body["modifier"],
        "params": {"show_viewport": False, "show_render": False},
    })
    mod = host.modifiers.get(body["modifier"])
    record("mute_show_viewport_false", mod is not None and mod.show_viewport is False,
           f"show_viewport={getattr(mod, 'show_viewport', None)}")
    record("mute_show_render_false", mod is not None and mod.show_render is False,
           f"show_render={getattr(mod, 'show_render', None)}")
    record("mute_response_state",
           muted.get("show_viewport") is False and muted.get("show_render") is False,
           json.dumps(muted, ensure_ascii=False)[:200])
    record("mute_geometry_back_to_base", evaluated_counts(host) == base,
           f"base={base} muted={evaluated_counts(host)}")

    record("toggle_rejects_non_bool",
           expect_error(ops.op_set_modifier_param, {
               "name": "Host", "modifier": body["modifier"],
               "params": {"show_viewport": 1},
           })["code"] == "BAD_REQUEST")
    record("toggle_unknown_key",
           expect_error(ops.op_set_modifier_param, {
               "name": "Host", "modifier": body["modifier"],
               "params": {"show_nonsense": True},
           })["code"] == "BAD_REQUEST")


def stage_free_view() -> None:
    free = expect_error(ops.op_set_view, {
        "azimuth": -45, "elevation": 18, "distance": 1.7,
        "target": "Host",
    })
    record("set_view_free_no_viewport", free["code"] == "NO_VIEWPORT",
           f"err={json.dumps(free, ensure_ascii=False)}")
    record("set_view_preset_free_conflict",
           expect_error(ops.op_set_view, {
               "preset": "front", "azimuth": 0, "elevation": 0, "distance": 2,
           })["code"] == "BAD_REQUEST")
    record("set_view_free_missing_params",
           expect_error(ops.op_set_view, {"azimuth": 0})["code"] == "BAD_REQUEST")
    record("set_view_free_bad_distance",
           expect_error(ops.op_set_view, {
               "azimuth": 0, "elevation": 0, "distance": 0,
           })["code"] == "BAD_REQUEST")
    record("set_view_free_target_not_found",
           expect_error(ops.op_set_view, {
               "azimuth": 0, "elevation": 0, "distance": 2, "target": "NoSuch",
           })["code"] == "NOT_FOUND")
    record("set_view_free_target_coords",
           expect_error(ops.op_set_view, {
               "azimuth": 0, "elevation": 0, "distance": 2, "target": [0, 0, 0],
           })["code"] == "NO_VIEWPORT")


def stage_shading() -> None:
    bad = expect_error(ops.op_set_viewport_shading, {"light": "TOON"})
    record("shading_bad_enum",
           bad["code"] == "BAD_REQUEST" and bad["extra"].get("received") == "TOON",
           f"err={json.dumps(bad, ensure_ascii=False)}")
    bad_color = expect_error(ops.op_set_viewport_shading, {"color_type": "PAINT"})
    record("shading_bad_color_type",
           bad_color["code"] == "BAD_REQUEST"
           and bad_color["extra"].get("received") == "PAINT",
           f"err={json.dumps(bad_color, ensure_ascii=False)}")
    record("shading_no_params",
           expect_error(ops.op_set_viewport_shading, {})["code"] == "BAD_REQUEST")
    record("shading_non_bool",
           expect_error(ops.op_set_viewport_shading, {"show_cavity": 1})["code"] == "BAD_REQUEST")
    record("shading_no_viewport",
           expect_error(ops.op_set_viewport_shading, {"light": "FLAT"})["code"] == "NO_VIEWPORT")


def main() -> int:
    try:
        stage_remove_modifier()
        stage_mute()
        stage_free_view()
        stage_shading()
    except BaseException:  # noqa: BLE001
        RESULT["failures"].append("EXCEPTION\n" + traceback.format_exc())

    out = Path(__file__).with_name("_phase7d_result.json")
    out.write_text(json.dumps(RESULT, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(RESULT, ensure_ascii=False, indent=2))
    if RESULT["failures"]:
        print("PHASE7D FAILED")
        return 1
    print(f"PHASE7D OK ({len(RESULT['checks'])} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
