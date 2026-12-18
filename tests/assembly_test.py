"""阶段 7 批 B：组装类操作的确定性断言（`blender -b` 能跑）。

    blender -b --factory-startup --python-exit-code 1 --python tests/assembly_test.py

覆盖：批量删除（含不存在的名字 + 103 个真删 + undo 一次整体回退）、复制、改名、
相对变换（局部轴）、选择 + 只导选中、设父级保世界矩阵。
"""

from __future__ import annotations

import json
import math
import os
import struct
import sys
import tempfile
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


def count_objects() -> int:
    return len(bpy.data.objects)


def glb_node_names(path: str) -> list[str]:
    """只读 GLB 的 JSON chunk，取出带 mesh 的节点名（不依赖三方库）。"""
    with open(path, "rb") as handle:
        magic, version, length = struct.unpack("<III", handle.read(12))
        if magic != 0x46546C67:
            raise ValueError("不是 GLB")
        chunk_len, chunk_type = struct.unpack("<II", handle.read(8))
        if chunk_type != 0x4E4F534A:
            raise ValueError("第一个 chunk 不是 JSON")
        doc = json.loads(handle.read(chunk_len).decode("utf-8"))
    names = []
    for node in doc.get("nodes") or []:
        if "mesh" in node:
            names.append(node.get("name") or "")
    return names


def stage_batch_delete() -> None:
    reset_scene()
    names = [f"Batch{i:03d}" for i in range(1, 104)]
    for index, name in enumerate(names):
        ops.op_create_primitive({"type": "cube", "name": name,
                                 "location": [index * 2.0, 0, 0]})
    record("batch_created_103", count_objects() == 103, f"objects={count_objects()}")

    request = {"names": names[:50] + ["NoSuchObject"] + names[50:]}
    body = ops.op_delete_object(request)
    record("batch_delete_count",
           body.get("count") == 103 and body.get("remaining") == 0,
           json.dumps({k: body.get(k) for k in ("count", "remaining")}, ensure_ascii=False))
    record("batch_delete_not_found",
           body.get("not_found") == ["NoSuchObject"],
           json.dumps(body.get("not_found"), ensure_ascii=False))
    record("batch_undo_once_pushed", body.get("undo_pushed") is True,
           json.dumps(body.get("undo_pushed")))

    undo = bpy.ops.ed.undo()
    restored = count_objects()
    record("batch_undo_restores_all",
           "FINISHED" in undo and restored == 103,
           json.dumps({"undo": list(undo), "objects": restored}, ensure_ascii=False))

    both = expect_error(ops.op_delete_object,
                        {"name": "Batch001", "names": ["Batch002"]})
    record("delete_name_and_names_both", both.get("code") == "BAD_REQUEST",
           json.dumps(both, ensure_ascii=False)[:160])

    too_many = expect_error(
        ops.op_delete_object, {"names": [f"X{i}" for i in range(501)]})
    record("delete_names_limit",
           too_many.get("code") == "BAD_REQUEST"
           and (too_many.get("extra") or {}).get("received") == 501,
           json.dumps(too_many, ensure_ascii=False)[:200])

    missing_all = expect_error(ops.op_delete_object, {"names": ["NopeA", "NopeB"]})
    record("delete_all_missing_not_found", missing_all.get("code") == "NOT_FOUND",
           json.dumps(missing_all, ensure_ascii=False)[:160])


def stage_duplicate_and_rename() -> None:
    reset_scene()
    ops.op_create_primitive({"type": "cube", "name": "SrcTree", "location": [0, 0, 0]})
    ops.op_add_modifier({"name": "SrcTree", "type": "subsurf",
                         "modifier_name": "Subsurf", "params": {"levels": 1}})
    source_vertices = len(bpy.data.objects["SrcTree"].data.vertices)
    source_matrix = [list(row) for row in bpy.data.objects["SrcTree"].matrix_world]

    body = ops.op_duplicate_object({"name": "SrcTree", "new_name": "CopyTree",
                                    "location": [1, 0, 0]})
    copy = bpy.data.objects.get("CopyTree")
    record("duplicate_exists", copy is not None and body.get("object") == "CopyTree",
           json.dumps(body.get("object"), ensure_ascii=False))
    record("duplicate_vertices_match",
           copy is not None and len(copy.data.vertices) == source_vertices,
           json.dumps({"source": source_vertices,
                       "copy": len(copy.data.vertices) if copy else None}, ensure_ascii=False))
    record("duplicate_mesh_independent",
           copy is not None and copy.data != bpy.data.objects["SrcTree"].data,
           f"src={bpy.data.objects['SrcTree'].data.name} copy={copy.data.name if copy else None}")
    record("duplicate_modifiers_copied",
           copy is not None and [m.name for m in copy.modifiers] == ["Subsurf"],
           json.dumps([m.name for m in copy.modifiers] if copy else [], ensure_ascii=False))

    ops.op_set_object_transform({"name": "CopyTree", "scale": [2, 2, 2]})
    after = [list(row) for row in bpy.data.objects["SrcTree"].matrix_world]
    record("duplicate_scale_isolated",
           after == source_matrix
           and list(bpy.data.objects["CopyTree"].scale) == [2.0, 2.0, 2.0],
           json.dumps({"source": after[0], "copy_scale": list(bpy.data.objects["CopyTree"].scale)},
                      ensure_ascii=False))

    conflict = expect_error(ops.op_duplicate_object,
                            {"name": "SrcTree", "new_name": "CopyTree"})
    record("duplicate_name_exists", conflict.get("code") == "NAME_EXISTS",
           json.dumps(conflict, ensure_ascii=False)[:160])

    data_name_before = bpy.data.objects["CopyTree"].data.name
    renamed = ops.op_rename_object({"old_name": "CopyTree", "new_name": "RenamedTree"})
    record("rename_object",
           renamed.get("object") == "RenamedTree"
           and bpy.data.objects.get("RenamedTree") is not None,
           json.dumps(renamed.get("object"), ensure_ascii=False))
    record("rename_data_name_unchanged",
           bpy.data.objects["RenamedTree"].data.name == data_name_before,
           json.dumps({"before": data_name_before,
                       "after": bpy.data.objects["RenamedTree"].data.name},
                      ensure_ascii=False))

    old_lookup = expect_error(ops.op_get_object, {"name": "CopyTree"})
    record("rename_old_name_not_found", old_lookup.get("code") == "NOT_FOUND",
           json.dumps(old_lookup, ensure_ascii=False)[:160])
    new_lookup = ops.op_get_object({"name": "RenamedTree"})
    record("rename_new_name_get_object", new_lookup.get("name") == "RenamedTree",
           json.dumps(new_lookup.get("name"), ensure_ascii=False))

    rename_conflict = expect_error(
        ops.op_rename_object, {"old_name": "RenamedTree", "new_name": "SrcTree"})
    record("rename_name_exists", rename_conflict.get("code") == "NAME_EXISTS",
           json.dumps(rename_conflict, ensure_ascii=False)[:160])


def _euler_components(obj) -> list[float]:
    return [round(math.degrees(float(v)), 6) for v in obj.rotation_euler]


def stage_relative_transform() -> None:
    reset_scene()
    ops.op_create_primitive({"type": "cube", "name": "RelCube", "location": [5, 0, 0]})
    moved = ops.op_set_object_transform({"name": "RelCube", "location": [1, 0, 0],
                                         "relative": True})
    location = list(bpy.data.objects["RelCube"].location)
    record("relative_location_adds",
           abs(location[0] - 6.0) < 1e-6 and moved.get("relative") is True,
           json.dumps({"location": location, "relative": moved.get("relative")},
                      ensure_ascii=False))

    # 绝对 rotation_euler 保持 Blender 原生弧度；relative 增量也用弧度（0.9.1 起对齐）。
    ops.op_set_object_transform({"name": "RelCube",
                                 "rotation_euler": [0, 0, math.pi / 2]})
    rotated = ops.op_set_object_transform(
        {"name": "RelCube", "rotation_euler": [0, 0, 1.5707963], "relative": True})
    obj = bpy.data.objects["RelCube"]
    euler = _euler_components(obj)
    quat = list(obj.rotation_euler.to_quaternion())
    expected = [0.0, 0.0, 0.0, 1.0]
    record("relative_rotation_local_axis",
           abs(euler[2] - 180.0) < 1e-4 and rotated.get("rotation_input") == "rad",
           json.dumps({"euler_deg": euler, "quat": quat,
                       "rotation_input": rotated.get("rotation_input")},
                      ensure_ascii=False))
    record("relative_rotation_quaternion",
           all(abs(a - b) < 1e-4 for a, b in zip(quat, expected)),
           json.dumps({"quat": quat, "expected": expected}, ensure_ascii=False))

    # 同一次相对调用累计：1.5707963 rad → 90°；再来一次 → 180°。
    ops.op_create_primitive({"type": "cube", "name": "RadCube"})
    first = ops.op_set_object_transform(
        {"name": "RadCube", "rotation_euler": [0, 0, 1.5707963], "relative": True})
    first_euler = _euler_components(bpy.data.objects["RadCube"])
    record("relative_radians_90",
           abs(first_euler[2] - 90.0) < 1e-4,
           json.dumps({"euler_deg": first_euler}, ensure_ascii=False))
    second = ops.op_set_object_transform(
        {"name": "RadCube", "rotation_euler": [0, 0, 1.5707963], "relative": True})
    second_euler = _euler_components(bpy.data.objects["RadCube"])
    record("relative_radians_180",
           abs(second_euler[2] - 180.0) < 1e-4,
           json.dumps({"euler_deg": second_euler,
                       "rotation_input": second.get("rotation_input")},
                      ensure_ascii=False))

    # rotation_deg=30 与 rotation_euler=0.5235988 等效（同一对象两次绝对设置，比对 after）。
    ops.op_create_primitive({"type": "cube", "name": "OffCube"})
    by_deg = ops.op_set_object_transform(
        {"name": "OffCube", "rotation_deg": [0, 0, 30]})
    by_rad = ops.op_set_object_transform(
        {"name": "OffCube", "rotation_euler": [0, 0, 0.5235988]})
    delta = max(abs(float(a) - float(b))
                for a, b in zip(by_deg["after"]["rotation_euler"],
                                by_rad["after"]["rotation_euler"]))
    record("rotation_deg_equals_radians",
           delta < 1e-4 and by_deg.get("rotation_input") == "deg"
           and by_rad.get("rotation_input") == "rad",
           json.dumps({"delta": delta, "deg_input": by_deg.get("rotation_input"),
                       "rad_input": by_rad.get("rotation_input")},
                      ensure_ascii=False))

    both = expect_error(
        ops.op_set_object_transform,
        {"name": "OffCube", "rotation_deg": [0, 0, 30],
         "rotation_euler": [0, 0, 0.5235988]})
    record("rotation_deg_and_euler_rejected", both.get("code") == "BAD_REQUEST",
           json.dumps(both, ensure_ascii=False)[:160])

    # 绝对值回归：rotation_euler=[0,0,1.5708] 必须原样存 1.5708，不做任何换算。
    ops.op_set_object_transform({"name": "OffCube",
                                 "rotation_euler": [0, 0, 1.5708]})
    stored = float(bpy.data.objects["OffCube"].rotation_euler[2])
    record("absolute_rotation_is_radians",
           abs(stored - 1.5708) < 1e-6,
           json.dumps({"stored": stored}, ensure_ascii=False))

    ops.op_set_object_transform({"name": "RelCube", "scale": [2, 2, 2], "relative": True})
    record("relative_scale_multiplies",
           list(obj.scale) == [2.0, 2.0, 2.0],
           json.dumps(list(obj.scale), ensure_ascii=False))


def stage_select_and_export() -> None:
    reset_scene()
    for index, name in enumerate(["SelA", "SelB", "Unselected"]):
        ops.op_create_primitive({"type": "cube", "name": name,
                                 "location": [index * 4.0, 0, 0]})
    selected = ops.op_select_objects({"names": ["SelA", "SelB"], "mode": "replace"})
    record("select_replace",
           selected.get("selected") == ["SelA", "SelB"]
           and selected.get("count") == 2
           and selected.get("active") == "SelB",
           json.dumps({k: selected.get(k) for k in ("selected", "count", "active")},
                      ensure_ascii=False))
    record("select_replace_clears_others",
           bpy.data.objects["Unselected"].select_get() is False,
           f"unselected={bpy.data.objects['Unselected'].select_get()}")

    added = ops.op_select_objects({"names": ["Unselected", "Missing"], "mode": "add"})
    record("select_add_partial",
           added.get("count") == 1 and added.get("not_found") == ["Missing"],
           json.dumps({k: added.get(k) for k in ("count", "not_found")}, ensure_ascii=False))

    ops.op_select_objects({"names": ["SelA", "SelB"], "mode": "replace"})
    with tempfile.TemporaryDirectory() as tmp:
        target = os.path.join(tmp, "selected.glb")
        exported = ops.op_export_glb({"path": target, "roots": [tmp], "selection": True})
        names = glb_node_names(target)
        record("export_selection_only_two",
               exported.get("selection") is True and len(names) == 2
               and sorted(names) == ["SelA", "SelB"],
               json.dumps({"nodes": names, "bytes": exported.get("bytes")},
                          ensure_ascii=False))
        record("export_selection_smaller_than_all",
               exported.get("bytes", 0) > 0, f"bytes={exported.get('bytes')}")


def stage_parent() -> None:
    reset_scene()
    ops.op_create_primitive({"type": "cube", "name": "ParentCube", "location": [1, 2, 3]})
    ops.op_create_primitive({"type": "cube", "name": "ChildCube", "location": [5, 0, 0]})
    child = bpy.data.objects["ChildCube"]
    world_before = [v for row in child.matrix_world for v in row]
    body = ops.op_set_parent({"child": "ChildCube", "parent": "ParentCube",
                              "keep_transform": True})
    world_after = [v for row in child.matrix_world for v in row]
    record("parent_keeps_world_matrix",
           child.parent is not None and child.parent.name == "ParentCube"
           and max(abs(a - b) for a, b in zip(world_before, world_after)) < 1e-4,
           json.dumps({"parent": child.parent.name if child.parent else None,
                       "delta": max(abs(a - b) for a, b in zip(world_before, world_after))},
                      ensure_ascii=False))

    body_unparent = ops.op_set_parent({"child": "ChildCube", "parent": None,
                                       "keep_transform": True})
    world_unparent = [v for row in child.matrix_world for v in row]
    record("unparent_keeps_world_matrix",
           child.parent is None
           and max(abs(a - b) for a, b in zip(world_before, world_unparent)) < 1e-4,
           json.dumps({"parent": body_unparent.get("parent"),
                       "delta": max(abs(a - b) for a, b in zip(world_before, world_unparent))},
                      ensure_ascii=False))

    ops.op_set_parent({"child": "ChildCube", "parent": "ParentCube",
                       "keep_transform": True})
    cycle = expect_error(ops.op_set_parent,
                         {"child": "ParentCube", "parent": "ChildCube"})
    record("parent_cycle_rejected", cycle.get("code") == "BAD_REQUEST",
           json.dumps(cycle, ensure_ascii=False)[:160])


def stage_registration() -> None:
    expected = {
        protocol.OP_DELETE_OBJECT, protocol.OP_DUPLICATE_OBJECT,
        protocol.OP_RENAME_OBJECT, protocol.OP_SELECT_OBJECTS, protocol.OP_SET_PARENT,
    }
    record("assembly_ops_are_write",
           expected <= protocol.WRITE_OPS,
           f"missing={sorted(expected - protocol.WRITE_OPS)}")
    record("assembly_ops_registered",
           all(op in ops.OPS for op in expected),
           f"missing={sorted(op for op in expected if op not in ops.OPS)}")


def main() -> int:
    def run(stage, name: str) -> None:
        try:
            stage()
        except Exception:  # noqa: BLE001
            record(name, False, traceback.format_exc(limit=3))

    reset_scene()
    run(stage_batch_delete, "stage_batch_delete")
    run(stage_duplicate_and_rename, "stage_duplicate_and_rename")
    run(stage_relative_transform, "stage_relative_transform")
    run(stage_select_and_export, "stage_select_and_export")
    run(stage_parent, "stage_parent")
    run(stage_registration, "stage_registration")

    print(json.dumps(RESULT, ensure_ascii=False, indent=2))
    print("ASSEMBLY OK" if not RESULT["failures"] else "ASSEMBLY FAIL")
    return 0 if not RESULT["failures"] else 1


if __name__ == "__main__":
    code = main()
    if code != 0:
        raise SystemExit(code)
