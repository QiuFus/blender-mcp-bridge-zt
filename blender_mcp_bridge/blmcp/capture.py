"""视口抓帧：纯 bpy 实现，不依赖 PIL / numpy。

流程：temp_override 到最大的 3D 视口 → render.opengl(view_context=True)
      → Render Result → save_render 直出 JPEG（顺带按目标尺寸缩放）。

注意 save_render 用的是「场景渲染分辨率」而不是视口尺寸，所以抓帧期间会临时
把 resolution_x/y 改成目标尺寸，抓完立刻还原（见 NOTES.md）。
"""

from __future__ import annotations

import os

import bpy

from .protocol import BridgeError

_JPG_NAME = "blmcp_capture.jpg"


def _find_view3d():
    """找出面积最大的 3D 视口，返回 (window, area, region)。"""
    window_manager = getattr(bpy.context, "window_manager", None)
    if window_manager is None:
        return None
    best = None
    for window in window_manager.windows:
        screen = getattr(window, "screen", None)
        if screen is None:
            continue
        for area in screen.areas:
            if area.type != "VIEW_3D":
                continue
            region = next((r for r in area.regions if r.type == "WINDOW"), None)
            if region is None:
                continue
            score = area.width * area.height
            if best is None or score > best[0]:
                best = (score, window, area, region)
    return None if best is None else (best[1], best[2], best[3])


def _fit_inside(src_w: int, src_h: int, box_w: int, box_h: int) -> tuple[int, int]:
    """按视口宽高比缩到不超过 box，且不小于 16px。"""
    if src_w <= 0 or src_h <= 0:
        return box_w, box_h
    scale = min(box_w / src_w, box_h / src_h, 1.0)
    return max(16, int(round(src_w * scale))), max(16, int(round(src_h * scale)))


def capture_jpeg(width: int, height: int, quality: int = 75, timings: dict | None = None):
    """抓当前视口，返回 (JPEG 字节, 实际宽, 实际高)。必须在主线程调用。"""
    import time

    marks: dict = timings if timings is not None else {}
    clock = time.perf_counter

    if bpy.app.background:
        raise BridgeError("NO_VIEWPORT", "后台模式（blender -b）没有 3D 视口，无法抓帧")

    found = _find_view3d()
    if found is None:
        raise BridgeError("NO_VIEWPORT", "当前窗口里找不到 3D 视口，请切到一个 3D 视图再试")

    window, area, region = found
    temp_dir = bpy.app.tempdir or os.path.dirname(bpy.data.filepath) or "."
    jpg_path = os.path.join(temp_dir, _JPG_NAME)
    if os.path.exists(jpg_path):
        try:
            os.remove(jpg_path)
        except OSError:
            pass

    started = clock()
    with bpy.context.temp_override(window=window, area=area, region=region):
        # 4.2 / 5.x 的 render.opengl 都没有 filepath 参数，直接渲染到 Render Result
        bpy.ops.render.opengl(view_context=True, write_still=False)
    marks["render_ms"] = round((clock() - started) * 1000, 1)

    image = bpy.data.images.get("Render Result")
    if image is None:
        raise BridgeError("CAPTURE_FAILED", "视口渲染没有产出 Render Result")

    out_w, out_h = _fit_inside(int(area.width), int(area.height),
                               max(16, int(width)), max(16, int(height)))
    scene = bpy.context.scene
    render = scene.render
    settings = render.image_settings
    saved = (
        render.resolution_x,
        render.resolution_y,
        render.resolution_percentage,
        settings.file_format,
        settings.quality,
    )
    started = clock()
    try:
        render.resolution_x = out_w
        render.resolution_y = out_h
        render.resolution_percentage = 100
        settings.file_format = "JPEG"
        settings.quality = max(1, min(100, int(quality)))
        image.save_render(jpg_path, scene=scene)
    finally:
        (
            render.resolution_x,
            render.resolution_y,
            render.resolution_percentage,
            settings.file_format,
            settings.quality,
        ) = saved
    marks["save_ms"] = round((clock() - started) * 1000, 1)

    if not os.path.exists(jpg_path) or os.path.getsize(jpg_path) == 0:
        raise BridgeError("CAPTURE_FAILED", "视口渲染结果没有落盘")

    with open(jpg_path, "rb") as handle:
        data = handle.read()
    marks["source"] = [int(area.width), int(area.height)]
    return data, out_w, out_h
