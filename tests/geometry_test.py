"""阶段 7 批 A：图元/修改器/着色的确定性几何断言（`blender -b` 能跑）。

    blender -b --factory-startup --python-exit-code 1 --python tests/geometry_test.py

不靠看图，只数顶点/面：二十面体、圆锥、圆环面、旧默认值不变、decimate 真降面、
bevel 真加顶点、set_shading 的自动平滑到底落了什么。数量全部按真 Blender 报出来。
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


def create(kind: str, name: str, params: dict | None = None) -> dict:
    payload: dict = {"type": kind, "name": name}
    if params is not None:
        payload["params"] = params
    return ops.op_create_primitive(payload)


def counts(name: str) -> dict:
    obj = bpy.data.objects[name]
    return {
        "vertices": len(obj.data.vertices),
        "edges": len(obj.data.edges),
        "faces": len(obj.data.polygons),
    }


def evaluated_counts(name: str) -> dict:
    """带修改器后的最终几何（decimate/bevel 改的是求值结果，不是基础 mesh）。"""
    depsgraph = bpy.context.evaluated_depsgraph_get()
    obj = bpy.data.objects[name].evaluated_get(depsgraph)
    mesh = obj.to_mesh()
    try:
        return {
            "vertices": len(mesh.vertices),
            "edges": len(mesh.edges),
            "faces": len(mesh.polygons),
        }
    finally:
        obj.to_mesh_clear()


def expect_error(payload: dict) -> dict:
    try:
        ops.op_create_primitive(payload)
    except protocol.BridgeError as exc:
        return {"code": exc.code, "message": exc.message, "extra": exc.extra}
    return {"code": "NO_ERROR"}


def stage_icosphere() -> None:
    created = create("icosphere", "Ico1", {"subdivisions": 1})
    body = created
    record("icosphere_sub1_12_20",
           body.get("vertices") == 12 and body.get("faces") == 20,
           json.dumps({k: body.get(k) for k in ("vertices", "faces")}, ensure_ascii=False))
    create("icosphere", "Ico2", {"subdivisions": 2})
    body2 = counts("Ico2")
    record("icosphere_sub2_42_80",
           body2["vertices"] == 42 and body2["faces"] == 80,
           json.dumps(body2, ensure_ascii=False))


def stage_cone() -> None:
    body = create("cone", "Cone12", {"vertices": 12, "radius1": 1.0, "radius2": 0.0})
    c = counts("Cone12")
    # 12 个侧面底顶点 + 1 个尖顶 + 底盖（与底环共用顶点）；面 = 12 侧三角 + 1 个 n-gon 底
    record("cone12_verts_13_faces_13",
           c["vertices"] == 13 and c["faces"] == 13,
           json.dumps({**c, "reported_vertices": body.get("vertices"),
                       "reported_faces": body.get("faces")}, ensure_ascii=False))


def stage_circle() -> None:
    create("circle", "Circle8Fill", {"vertices": 8, "radius": 1.0, "fill": True})
    filled = counts("Circle8Fill")
    record("circle_fill_8_1", filled["vertices"] == 8 and filled["faces"] == 1,
           json.dumps(filled, ensure_ascii=False))
    create("circle", "Circle8Open", {"vertices": 8, "radius": 1.0, "fill": False})
    open_ = counts("Circle8Open")
    record("circle_open_8_0", open_["vertices"] == 8 and open_["faces"] == 0,
           json.dumps(open_, ensure_ascii=False))


def stage_legacy_defaults() -> None:
    """旧调用不变：不传参数时用的默认值必须还是 0.7.1 那套（结果逐字节可比）。"""
    expected = {
        "cube": {"size": 2.0},
        "sphere": {"segments": 32, "rings": 16, "radius": 1.0},
        "cylinder": {"vertices": 32, "radius": 1.0, "depth": 2.0},
        "plane": {"x_segments": 1, "y_segments": 1, "size": 1.0},
    }
    record("defaults_match_071",
           all(ops.PRIMITIVE_DEFAULTS[kind][key] == value
               for kind, keys in expected.items() for key, value in keys.items()),
           json.dumps({k: ops.PRIMITIVE_DEFAULTS[k] for k in expected}, ensure_ascii=False))

    create("sphere", "LegacySphere")
    sphere = counts("LegacySphere")
    record("legacy_sphere_482_verts", sphere["vertices"] == 482,
           json.dumps(sphere, ensure_ascii=False))

    body = create("cylinder", "LegacyCylinder")
    cyl = counts("LegacyCylinder")
    record("legacy_cylinder_32_side_edges",
           (body.get("params") or {}).get("vertices") == 32 and cyl["edges"] == 96,
           json.dumps({**cyl, "params": body.get("params")}, ensure_ascii=False))

    create("cube", "LegacyCube")
    cube = counts("LegacyCube")
    record("legacy_cube_8_6", cube["vertices"] == 8 and cube["faces"] == 6,
           json.dumps(cube, ensure_ascii=False))

    create("plane", "LegacyPlane")
    plane = counts("LegacyPlane")
    record("legacy_plane_4_1", plane["vertices"] == 4 and plane["faces"] == 1,
           json.dumps(plane, ensure_ascii=False))


def stage_decimate() -> None:
    create("cube", "DecimateCube")
    ops.op_add_modifier({"name": "DecimateCube", "type": "subsurf",
                         "modifier_name": "Subsurf", "params": {"levels": 2}})
    before = evaluated_counts("DecimateCube")
    mod = ops.op_add_modifier({"name": "DecimateCube", "type": "decimate",
                               "modifier_name": "Dec", "params": {"ratio": 0.1}})
    after = evaluated_counts("DecimateCube")
    record("decimate_reduces_faces",
           after["faces"] < before["faces"] and after["faces"] < before["faces"] * 0.6,
           json.dumps({"before": before, "after": after,
                       "ratio": (mod.get("params") or {}).get("ratio")}, ensure_ascii=False))
    record("decimate_ratio_and_type",
           (mod.get("params") or {}).get("ratio") == 0.1
           and (mod.get("params") or {}).get("decimate_type") == "COLLAPSE",
           json.dumps(mod.get("params"), ensure_ascii=False))

    planar = ops.op_add_modifier({"name": "DecimateCube", "type": "decimate",
                                  "modifier_name": "DecPlanar",
                                  "params": {"ratio": 0.5, "decimate_type": "PLANAR"}})
    record("decimate_planar_alias_to_dissolve",
           (planar.get("params") or {}).get("decimate_type") == "DISSOLVE",
           json.dumps(planar.get("params"), ensure_ascii=False))


def stage_bevel() -> None:
    create("cube", "BevelCube")
    before = evaluated_counts("BevelCube")
    mod = ops.op_add_modifier({"name": "BevelCube", "type": "bevel",
                               "params": {"width": 0.1, "segments": 2,
                                          "limit_method": "ANGLE", "angle_limit": 30}})
    after = evaluated_counts("BevelCube")
    record("bevel_adds_vertices",
           after["vertices"] > before["vertices"] and after["faces"] > before["faces"],
           json.dumps({"before": before, "after": after}, ensure_ascii=False))
    record("bevel_width_and_segments",
           (mod.get("params") or {}).get("width") == 0.1
           and (mod.get("params") or {}).get("segments") == 2
           and abs(float((mod.get("params") or {}).get("angle_limit") or 0) - 30) < 1e-3,
           json.dumps(mod.get("params"), ensure_ascii=False))
    record("bevel_width_nonzero",
           float((mod.get("params") or {}).get("width") or 0) > 0,
           json.dumps(mod.get("params"), ensure_ascii=False))


def stage_shading() -> None:
    create("cube", "ShadeCube")
    smooth = ops.op_set_shading({"name": "ShadeCube", "mode": "smooth"})
    record("shading_smooth",
           smooth.get("mode") == "smooth"
           and smooth.get("polygons_smooth") == smooth.get("polygons_total")
           and (smooth.get("auto_smooth") or {}).get("method") == "none",
           json.dumps({k: smooth.get(k) for k in ("mode", "auto_smooth",
                                                 "polygons_smooth", "polygons_total")},
                      ensure_ascii=False))
    flat = ops.op_set_shading({"name": "ShadeCube", "mode": "flat"})
    record("shading_flat",
           flat.get("mode") == "flat" and flat.get("polygons_smooth") == 0,
           json.dumps({k: flat.get(k) for k in ("mode", "polygons_smooth")}, ensure_ascii=False))

    auto = ops.op_set_shading({"name": "ShadeCube", "mode": "smooth",
                               "auto_smooth_angle": 30})
    auto_info = auto.get("auto_smooth") or {}
    record("shading_auto_smooth_is_modifier",
           auto_info.get("method") == "modifier"
           and auto_info.get("modifier") == "Smooth by Angle"
           and auto_info.get("modifier_type") == "NODES"
           and any(item.get("name") == "Smooth by Angle" for item in auto.get("modifiers") or []),
           json.dumps({"auto_smooth": auto_info, "modifiers": auto.get("modifiers")},
                      ensure_ascii=False))

    conflict = None
    try:
        ops.op_set_shading({"name": "ShadeCube", "mode": "flat", "auto_smooth_angle": 30})
    except protocol.BridgeError as exc:
        conflict = {"code": exc.code, "message": exc.message}
    record("shading_flat_with_angle_rejected", (conflict or {}).get("code") == "BAD_REQUEST",
           json.dumps(conflict, ensure_ascii=False))


def stage_validation() -> None:
    record("types_are_seven", len(ops.PRIMITIVES) == 7 and "icosphere" in ops.PRIMITIVES,
           json.dumps(list(ops.PRIMITIVES), ensure_ascii=False))
    record("set_shading_is_write_op", protocol.OP_SET_SHADING in protocol.WRITE_OPS,
           f"WRITE_OPS={sorted(protocol.WRITE_OPS)}")
    create("cube", "ValCube")

    cases = [
        ("bad_segments_low", {"type": "sphere", "name": "Bad1", "params": {"segments": 2}},
         "segments", 2),
        ("bad_segments_high", {"type": "cylinder", "name": "Bad2", "params": {"vertices": 300}},
         "vertices", 300),
        ("bad_rings", {"type": "sphere", "name": "Bad3", "params": {"rings": 129}}, "rings", 129),
        ("bad_subdivisions", {"type": "icosphere", "name": "Bad4",
                              "params": {"subdivisions": 7}}, "subdivisions", 7),
        ("bad_radius_zero", {"type": "sphere", "name": "Bad5",
                             "params": {"radius": 0}}, "radius", 0),
        ("bad_radius1", {"type": "cone", "name": "Bad6",
                         "params": {"radius1": -1}}, "radius1", -1),
        ("bad_radius2_negative", {"type": "cone", "name": "Bad7",
                                  "params": {"radius2": -0.5}}, "radius2", -0.5),
        ("bad_depth", {"type": "cylinder", "name": "Bad8", "params": {"depth": 0}}, "depth", 0),
        ("bad_unknown_key", {"type": "cube", "name": "Bad9", "params": {"size": 2, "foo": 1}},
         None, None),
        ("bad_type", {"type": "dodecahedron", "name": "Bad10"}, None, None),
    ]
    for name, payload, key, received in cases:
        error = expect_error(payload)
        ok = error.get("code") == "BAD_REQUEST"
        if key is not None:
            extra = error.get("extra") or {}
            ok = ok and extra.get("parameter") == key and extra.get("received") == received
        record(name, ok, json.dumps({"code": error.get("code"),
                                     "message": (error.get("message") or "")[:120],
                                     "extra": error.get("extra")}, ensure_ascii=False))
        record(f"{name}_did_not_create",
               bpy.data.objects.get(payload["name"]) is None,
               f"objects={[o.name for o in bpy.data.objects]}")

    # ratio 越界要回显收到的值
    try:
        ops.op_add_modifier({"name": "ValCube", "type": "decimate",
                             "params": {"ratio": 1.5}})
        ratio_error = {"code": "NO_ERROR"}
    except protocol.BridgeError as exc:
        ratio_error = {"code": exc.code, "extra": exc.extra, "message": exc.message}
    record("bad_decimate_ratio", ratio_error.get("code") == "BAD_REQUEST"
           and (ratio_error.get("extra") or {}).get("received") == 1.5,
           json.dumps(ratio_error, ensure_ascii=False)[:200])

    try:
        ops.op_add_modifier({"name": "ValCube", "type": "bevel",
                             "params": {"width": 0}})
        width_error = {"code": "NO_ERROR"}
    except protocol.BridgeError as exc:
        width_error = {"code": exc.code, "extra": exc.extra, "message": exc.message}
    record("bad_bevel_width", width_error.get("code") == "BAD_REQUEST"
           and (width_error.get("extra") or {}).get("received") == 0,
           json.dumps(width_error, ensure_ascii=False)[:200])


def main() -> int:
    def run(stage, name: str) -> None:
        try:
            stage()
        except Exception:  # noqa: BLE001
            record(name, False, traceback.format_exc(limit=3))

    reset_scene()
    run(stage_icosphere, "stage_icosphere")
    run(stage_cone, "stage_cone")
    run(stage_circle, "stage_circle")
    reset_scene()
    run(stage_legacy_defaults, "stage_legacy_defaults")
    reset_scene()
    run(stage_decimate, "stage_decimate")
    reset_scene()
    run(stage_bevel, "stage_bevel")
    reset_scene()
    run(stage_shading, "stage_shading")
    run(stage_validation, "stage_validation")

    print(json.dumps(RESULT, ensure_ascii=False, indent=2))
    print("GEOMETRY OK" if not RESULT["failures"] else "GEOMETRY FAIL")
    return 0 if not RESULT["failures"] else 1


if __name__ == "__main__":
    code = main()
    if code != 0:
        raise SystemExit(code)

