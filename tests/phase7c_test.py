"""阶段 7 批 C（0.9.2）：boolean / set_visibility / set_view 的确定性断言。

    blender -b --factory-startup --python-exit-code 1 --python tests/phase7c_test.py

后台模式没有 3D 视口，set_view 必须走 NO_VIEWPORT 分支；GUI 侧由 gui_092.py 覆盖。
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


def stage_boolean() -> None:
    reset_scene()
    ops.op_create_primitive({"type": "cube", "name": "Host", "size": 2.0})
    ops.op_create_primitive({"type": "cube", "name": "Cutter", "size": 1.0,
                             "location": [0, 0, 0]})
    host = bpy.data.objects["Host"]
    before = evaluated_counts(host)

    body = ops.op_add_modifier({
        "name": "Host", "type": "boolean",
        "params": {"operation": "DIFFERENCE", "solver": "FAST",
                   "object": "Cutter", "use_self": False, "use_hole_tolerant": True},
    })
    mod = host.modifiers.get(body["modifier"])
    record("boolean_modifier_created", mod is not None and mod.type == "BOOLEAN",
           f"modifier={body.get('modifier')}")
    record("boolean_operand_ref", mod is not None and mod.object is bpy.data.objects["Cutter"],
           f"object={getattr(getattr(mod, 'object', None), 'name', None)}")
    record("boolean_operation_native", mod is not None and mod.operation == "DIFFERENCE",
           f"operation={getattr(mod, 'operation', None)}")
    record("boolean_solver_fast_alias", mod is not None and mod.solver == "FLOAT",
           f"solver={getattr(mod, 'solver', None)}")
    record("boolean_use_hole_tolerant", mod is not None and bool(mod.use_hole_tolerant),
           f"use_hole_tolerant={getattr(mod, 'use_hole_tolerant', None)}")
    after = evaluated_counts(host)
    record("boolean_geometry_changed", after != before,
           f"before={before} after={after}")
    record("boolean_params_snapshot_object",
           body.get("params", {}).get("object") == "Cutter",
           f"params={json.dumps(body.get('params'), ensure_ascii=False)}")
    record("boolean_not_applied",
           len(host.modifiers) == 1 and host.data is not None and len(host.data.vertices) == 8,
           f"modifiers={len(host.modifiers)} base_vertices={len(host.data.vertices)}")

    record("boolean_missing_operand",
           expect_error(ops.op_add_modifier, {
               "name": "Host", "type": "boolean", "modifier_name": "BoolMissing",
               "params": {"operation": "DIFFERENCE"},
           })["code"] == "NOT_FOUND")
    record("boolean_operand_not_found",
           expect_error(ops.op_add_modifier, {
               "name": "Host", "type": "boolean", "modifier_name": "BoolNoOperand",
               "params": {"operation": "DIFFERENCE", "object": "NoSuchMesh"},
           })["code"] == "NOT_FOUND")
    record("boolean_self_operand",
           expect_error(ops.op_add_modifier, {
               "name": "Host", "type": "boolean", "modifier_name": "BoolSelf",
               "params": {"operation": "DIFFERENCE", "object": "Host"},
           })["code"] == "BAD_REQUEST")
    not_mesh = bpy.data.objects.new("NotMesh", None)
    bpy.context.scene.collection.objects.link(not_mesh)
    record("boolean_nonmesh_operand",
           expect_error(ops.op_add_modifier, {
               "name": "Host", "type": "boolean", "modifier_name": "BoolNotMesh",
               "params": {"operation": "DIFFERENCE", "object": "NotMesh"},
           })["code"] == "BAD_REQUEST")
    bad = expect_error(ops.op_add_modifier, {
        "name": "Host", "type": "boolean", "modifier_name": "BoolBadOp",
        "params": {"operation": "XOR", "object": "Cutter"},
    })
    record("boolean_bad_operation",
           bad["code"] == "BAD_REQUEST" and bad["extra"].get("received") == "XOR",
           f"err={json.dumps(bad, ensure_ascii=False)}")


def stage_visibility() -> None:
    reset_scene()
    for name in ("VisA", "VisB"):
        ops.op_create_primitive({"type": "cube", "name": name})
    body = ops.op_set_visibility({
        "names": ["VisA", "VisB", "NoSuchVis"],
        "hide_viewport": True,
        "hide_render": True,
    })
    record("visibility_partial_not_found",
           body["count"] == 2 and body["not_found"] == ["NoSuchVis"],
           f"body={json.dumps(body, ensure_ascii=False)}")
    record("visibility_native_properties",
           all(item["hide_viewport"] and item["hide_render"] for item in body["objects"]),
           f"objects={body['objects']}")
    record("visibility_single_name",
           ops.op_set_visibility({"name": "VisA", "hide_render": False})["objects"][0][
               "hide_render"] is False)
    record("visibility_all_missing",
           expect_error(ops.op_set_visibility, {
               "names": ["NoSuch1", "NoSuch2"], "hide_viewport": True,
           })["code"] == "NOT_FOUND")
    record("visibility_no_flags",
           expect_error(ops.op_set_visibility, {"name": "VisA"})["code"] == "BAD_REQUEST")
    record("visibility_name_and_names",
           expect_error(ops.op_set_visibility, {
               "name": "VisA", "names": ["VisB"], "hide_viewport": True,
           })["code"] == "BAD_REQUEST")
    record("visibility_batch_limit",
           expect_error(ops.op_set_visibility, {
               "names": [f"B{i}" for i in range(501)], "hide_viewport": True,
           })["code"] == "BAD_REQUEST")


def stage_set_view() -> None:
    body = expect_error(ops.op_set_view, {"preset": "front"})
    record("set_view_no_viewport", body["code"] == "NO_VIEWPORT",
           f"err={json.dumps(body, ensure_ascii=False)}")
    bad = expect_error(ops.op_set_view, {"preset": "diagonal"})
    record("set_view_bad_preset",
           bad["code"] == "BAD_REQUEST" and bad["extra"].get("received") == "diagonal",
           f"err={json.dumps(bad, ensure_ascii=False)}")


def main() -> int:
    try:
        stage_boolean()
        stage_visibility()
        stage_set_view()
    except BaseException:  # noqa: BLE001
        RESULT["failures"].append("EXCEPTION\n" + traceback.format_exc())

    out = Path(__file__).with_name("_phase7c_result.json")
    out.write_text(json.dumps(RESULT, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(RESULT, ensure_ascii=False, indent=2))
    if RESULT["failures"]:
        print("PHASE7C FAILED")
        return 1
    print(f"PHASE7C OK ({len(RESULT['checks'])} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
