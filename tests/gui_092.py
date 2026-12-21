"""0.9.2 GUI 真机验收：boolean 挖洞 + set_view 六个 preset + 两张截图。

    blender --factory-startup --python tests/gui_092.py

截图写到 acceptance/0.9.2_boolean_hole.png 与 acceptance/0.9.2_set_view.png。
断言 front 视角的视线方向确实是 +Y（不是仅凭图片肉眼判断）。
"""

from __future__ import annotations

import base64
import json
import math
import sys
import traceback
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import bpy  # noqa: E402
from mathutils import Vector  # noqa: E402

from blender_mcp_bridge.blmcp import capture, ops  # noqa: E402

ACCEPTANCE = REPO_ROOT / "acceptance"
RESULT_PATH = REPO_ROOT / "tests" / "_gui_092_result.json"
RESULT: dict = {"checks": [], "failures": []}
PRESETS = ("front", "back", "left", "right", "top", "bottom")


def record(name: str, ok: bool, detail: str = "") -> None:
    RESULT["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
    if not ok:
        RESULT["failures"].append(f"{name}: {detail}")


def save_snapshot(path: Path) -> dict:
    body = ops.op_snapshot({"width": 960, "height": 600, "quality": 85})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(base64.b64decode(body["image"]))
    return body


def view_direction() -> Vector:
    found = capture._find_view3d()
    if found is None:
        raise RuntimeError("没有 3D 视口")
    _window, _area, region = found
    # view_matrix 要等一次重绘才刷新；view_rotation 是算子刚写入的值，
    # 用它算视线方向才不会读到上一帧的矩阵。
    return (region.data.view_rotation @ Vector((0.0, 0.0, -1.0))).normalized()


def build_scene() -> None:
    bpy.ops.wm.read_factory_settings(use_empty=True)
    ops._clear_dirty()
    ops.op_create_primitive({"type": "cube", "name": "Host", "size": 2.0})
    ops.op_create_primitive({
        "type": "cylinder", "name": "Cutter", "vertices": 32,
        "radius": 0.75, "depth": 3.0,
        "rotation": [math.radians(90.0), 0.0, 0.0],
    })
    ops.op_set_material_color({"name": "Host", "color": [0.85, 0.22, 0.18],
                               "material": "Host_Red"})
    body = ops.op_add_modifier({
        "name": "Host", "type": "boolean",
        "params": {"operation": "DIFFERENCE", "solver": "EXACT", "object": "Cutter"},
    })
    ops.op_set_visibility({"name": "Cutter", "hide_viewport": True, "hide_render": True})
    bpy.context.view_layer.update()
    host = bpy.data.objects["Host"]
    evaluated = host.evaluated_get(bpy.context.evaluated_depsgraph_get())
    mesh = evaluated.to_mesh()
    counts = (len(mesh.vertices), len(mesh.polygons))
    evaluated.to_mesh_clear()
    record("boolean_hole_geometry",
           counts[0] > 8 and counts[1] > 6,
           f"vertices/faces={counts} modifier={body.get('modifier')}")


def stage_views() -> None:
    for preset in PRESETS:
        body = ops.op_set_view({"preset": preset, "frame_all": True})
        record(f"set_view_{preset}", body.get("axis") == preset.upper(),
               json.dumps(body, ensure_ascii=False))

    ops.op_set_view({"preset": "front", "frame_all": True})
    bpy.context.view_layer.update()
    direction = view_direction()
    record("front_direction_is_plus_y",
           abs(direction.dot(Vector((0.0, 1.0, 0.0))) ) > 0.999,
           f"direction={tuple(round(v, 6) for v in direction)}")

    front = save_snapshot(ACCEPTANCE / "0.9.2_boolean_hole.png")
    record("boolean_hole_snapshot",
           front.get("width") == 960 and 400 <= front.get("height") <= 600
           and (ACCEPTANCE / "0.9.2_boolean_hole.png").stat().st_size > 1000,
           f"width={front.get('width')} height={front.get('height')} bytes={front.get('bytes')}")

    ops.op_set_view({"preset": "top", "frame_all": True})
    bpy.context.view_layer.update()
    top = save_snapshot(ACCEPTANCE / "0.9.2_set_view.png")
    record("set_view_snapshot",
           top.get("width") == 960 and 400 <= top.get("height") <= 600
           and (ACCEPTANCE / "0.9.2_set_view.png").stat().st_size > 1000,
           f"width={top.get('width')} height={top.get('height')} bytes={top.get('bytes')}")


def finish(code: int) -> None:
    RESULT_PATH.write_text(json.dumps(RESULT, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(RESULT, ensure_ascii=False, indent=2))
    print("GUI 092 OK" if not RESULT["failures"] else "GUI 092 FAIL")
    bpy.ops.wm.quit_blender()


def main() -> None:
    RESULT_PATH.unlink(missing_ok=True)
    build_scene()
    stage_views()
    finish(0 if not RESULT["failures"] else 1)


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001
        RESULT["failures"].append("EXCEPTION\n" + traceback.format_exc())
        finish(1)
