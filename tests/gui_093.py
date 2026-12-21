"""0.9.4 GUI 真机验收：任意机位轴映射 + 正面 3/4 + STUDIO/FLAT 视口对比。

    blender --factory-startup --python tests/gui_093.py

截图（真 PNG，不是改后缀的 JPEG）：
  acceptance/0.9.4_view_angle.png
  acceptance/0.9.4_shading_flat.png
  acceptance/0.9.4_shading_studio.png（同场景的 STUDIO 对比图）
"""

from __future__ import annotations

import base64
import json
import math
import os
import statistics
import sys
import traceback
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import bpy  # noqa: E402
from mathutils import Vector  # noqa: E402

from blender_mcp_bridge.blmcp import capture, ops  # noqa: E402

ACCEPTANCE = REPO_ROOT / "acceptance"
RESULT_PATH = REPO_ROOT / "tests" / "_gui_093_result.json"
RESULT: dict = {"checks": [], "failures": []}


def record(name: str, ok: bool, detail: str = "") -> None:
    RESULT["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
    if not ok:
        RESULT["failures"].append(f"{name}: {detail}")


def save_snapshot_png(name: str) -> dict:
    """op_snapshot 出 JPEG；这里落临时 jpg，再用 Blender 转成真 PNG。"""
    body = ops.op_snapshot({"width": 1920, "height": 1080, "quality": 90})
    ACCEPTANCE.mkdir(parents=True, exist_ok=True)
    temp = ACCEPTANCE / f"_{name}.jpg"
    png = ACCEPTANCE / f"{name}.png"
    temp.write_bytes(base64.b64decode(body["image"]))
    image = bpy.data.images.load(str(temp), check_existing=False)
    try:
        scene = bpy.context.scene
        scene.render.image_settings.file_format = "PNG"
        image.save_render(str(png), scene=scene)
    finally:
        bpy.data.images.remove(image)
        temp.unlink(missing_ok=True)
    with open(png, "rb") as handle:
        signature = handle.read(8)
    record(f"{name}_is_png", signature == b"\x89PNG\r\n\x1a\n",
           f"signature={signature!r} bytes={png.stat().st_size}")
    return body


def build_character() -> None:
    bpy.ops.wm.read_factory_settings(use_empty=True)
    ops._clear_dirty()
    ops.op_create_primitive({
        "type": "icosphere", "name": "Head",
        "params": {"subdivisions": 2, "radius": 1.0},
    })
    ops.op_set_material_color({"name": "Head", "color": [0.82, 0.55, 0.38],
                               "material": "Skin"})
    ops.op_set_shading({"name": "Head", "mode": "flat"})

    for name, x in (("EyeL", -0.34), ("EyeR", 0.34)):
        ops.op_create_primitive({
            "type": "sphere", "name": name,
            "params": {"segments": 24, "rings": 12, "radius": 0.17},
            "location": [x, -0.86, 0.24],
        })
        ops.op_set_material_color({"name": name, "color": [0.95, 0.95, 0.92],
                                   "material": "EyeWhite"})
        pupil = name.replace("Eye", "Pupil")
        ops.op_create_primitive({
            "type": "sphere", "name": pupil,
            "params": {"segments": 16, "rings": 8, "radius": 0.075},
            "location": [x, -1.005, 0.24],
        })
        ops.op_set_material_color({"name": pupil, "color": [0.02, 0.02, 0.025],
                                   "material": "PupilDark"})

    ops.op_create_primitive({
        "type": "cone", "name": "Nose",
        "params": {"vertices": 16, "radius1": 0.16, "radius2": 0.0, "depth": 0.5},
        "location": [0.0, -1.07, -0.03],
        "rotation": [math.radians(90.0), 0.0, 0.0],
    })
    ops.op_set_material_color({"name": "Nose", "color": [0.72, 0.44, 0.30],
                               "material": "NoseSkin"})

    for name, x in (("EarL", -1.0), ("EarR", 1.0)):
        ops.op_create_primitive({
            "type": "sphere", "name": name,
            "params": {"segments": 16, "rings": 8, "radius": 0.22},
            "location": [x, 0.0, -0.05],
            "scale": [0.45, 1.0, 1.2],
        })
        ops.op_set_material_color({"name": name, "color": [0.76, 0.48, 0.34],
                                   "material": "EarSkin"})
    bpy.context.view_layer.update()


def view_direction() -> Vector:
    found = capture._find_view3d()
    if found is None:
        raise RuntimeError("没有 3D 视口")
    _window, _area, region = found
    return (region.data.view_rotation @ Vector((0.0, 0.0, -1.0))).normalized()


def clean_viewport() -> None:
    found = capture._find_view3d()
    if found is None:
        return
    _window, area, _region = found
    space = area.spaces.active
    overlay = space.overlay
    for attr in ("show_floor", "show_axis_x", "show_axis_y", "show_axis_z",
                 "show_cursor", "show_object_origins", "show_extras",
                 "show_relationship_lines", "show_text", "show_outline_selected"):
        if hasattr(overlay, attr):
            setattr(overlay, attr, False)
    for obj in bpy.data.objects:
        obj.select_set(False)
    bpy.context.view_layer.objects.active = None


def luminance_stats(path: Path) -> tuple[float, float, int]:
    """取中心 40% 区域、亮度 >0.3 的像素，返回 (均值, 标准差, 样本数)。

    STUDIO 下低多边形头有面间明暗差，FLAT 下每面本色均匀，标准差应明显下降。
    """
    image = bpy.data.images.load(str(path), check_existing=False)
    try:
        width, height = image.size
        pixels = image.pixels[:]
    finally:
        bpy.data.images.remove(image)
    values = []
    step = 4
    x0, x1 = int(width * 0.3), int(width * 0.7)
    y0, y1 = int(height * 0.3), int(height * 0.7)
    for y in range(y0, y1, step):
        for x in range(x0, x1, step):
            index = (y * width + x) * 4
            r, g, b = pixels[index], pixels[index + 1], pixels[index + 2]
            lum = 0.2126 * r + 0.7152 * g + 0.0722 * b
            if lum > 0.3:
                values.append(lum)
    if len(values) < 10:
        return 0.0, 0.0, len(values)
    return statistics.fmean(values), statistics.pstdev(values), len(values)


def stage() -> None:
    build_character()
    clean_viewport()
    view = ops.op_set_view({
        "azimuth": -45.0, "elevation": 18.0, "distance": 1.7, "target": "Head",
    })
    record("free_view_returns", view.get("mode") == "free"
           and view.get("target_name") == "Head"
           and abs(float(view.get("distance")) - 1.7) < 1e-6,
           json.dumps(view, ensure_ascii=False))
    bpy.context.view_layer.update()
    direction = view_direction()
    expected = Vector((-math.cos(math.radians(18.0)) * math.sin(math.radians(-45.0)),
                       math.cos(math.radians(18.0)) * math.cos(math.radians(-45.0)),
                       -math.sin(math.radians(18.0)))).normalized()
    record("free_view_direction", direction.dot(expected) > 0.999,
           f"direction={tuple(round(v, 5) for v in direction)} "
           f"expected={tuple(round(v, 5) for v in expected)}")

    axes = [
        (0.0, (0.0, -1.0, 0.0)),
        (90.0, (1.0, 0.0, 0.0)),
        (180.0, (0.0, 1.0, 0.0)),
        (-90.0, (-1.0, 0.0, 0.0)),
    ]
    for azimuth, expected_offset in axes:
        axis_view = ops.op_set_view({
            "azimuth": azimuth, "elevation": 0.0, "distance": 2.0,
            "target": [0.0, 0.0, 0.0],
        })
        delta = Vector(axis_view["view_location"]) - Vector(axis_view["target"])
        dominant = max(range(3), key=lambda index: abs(delta[index]))
        expected_axis = max(range(3), key=lambda index: abs(expected_offset[index]))
        record(f"axis_az_{int(azimuth)}",
               abs(delta.length - 2.0) < 1e-5
               and dominant == expected_axis
               and abs(delta[dominant] - 2.0 * expected_offset[expected_axis]) < 1e-5
               and all(abs(delta[index]) < 1e-5 for index in range(3)
                       if index != dominant),
               f"view_location={tuple(round(v, 5) for v in axis_view['view_location'])} "
               f"target={tuple(axis_view['target'])} delta={tuple(round(v, 5) for v in delta)}")

    final_view = ops.op_set_view({
        "azimuth": -45.0, "elevation": 18.0, "distance": 1.7, "target": "Head",
    })
    record("final_view_restored", final_view.get("mode") == "free"
           and final_view.get("target_name") == "Head",
           json.dumps(final_view, ensure_ascii=False)[:200])

    studio = ops.op_set_viewport_shading({
        "light": "STUDIO", "color_type": "MATERIAL",
        "show_cavity": False, "show_shadows": False,
        "show_specular_highlight": False,
    })
    record("shading_studio_after", studio.get("after", {}).get("light") == "STUDIO",
           json.dumps(studio, ensure_ascii=False)[:240])
    save_snapshot_png("0.9.4_view_angle")
    save_snapshot_png("0.9.4_shading_studio")

    flat = ops.op_set_viewport_shading({
        "light": "FLAT", "color_type": "MATERIAL",
        "show_cavity": False, "show_shadows": False,
        "show_specular_highlight": False,
    })
    record("shading_flat_after", flat.get("after", {}).get("light") == "FLAT"
           and flat.get("after", {}).get("show_cavity") is False,
           json.dumps(flat, ensure_ascii=False)[:240])
    save_snapshot_png("0.9.4_shading_flat")

    mean_s, std_s, n_s = luminance_stats(ACCEPTANCE / "0.9.4_shading_studio.png")
    mean_f, std_f, n_f = luminance_stats(ACCEPTANCE / "0.9.4_shading_flat.png")
    record("flat_reduces_face_contrast", std_f < std_s,
           f"studio std={std_s:.4f} (mean={mean_s:.4f}, n={n_s}) / "
           f"flat std={std_f:.4f} (mean={mean_f:.4f}, n={n_f})")


def finish(code: int) -> None:
    RESULT_PATH.write_text(json.dumps(RESULT, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(RESULT, ensure_ascii=False, indent=2))
    print("GUI 093 OK" if not RESULT["failures"] else "GUI 093 FAIL", flush=True)
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)


def main() -> None:
    RESULT_PATH.unlink(missing_ok=True)
    stage()
    finish(0 if not RESULT["failures"] else 1)


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001
        RESULT["failures"].append("EXCEPTION\n" + traceback.format_exc())
        finish(1)
