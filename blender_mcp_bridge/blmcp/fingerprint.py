"""场景指纹：用一小组可比较的数字回答「这次调用到底改没改场景」。

刻意做得很轻（只读对象名/变换/网格顶点数/修改器数），不碰几何数据本体，
所以在大场景下也不会卡住主线程；代价是范围有限，覆盖不到材质、节点树、
动画曲线这类改动，超过上限的对象数也不计入。范围写在 NOTES.md 里。
"""

from __future__ import annotations

import hashlib

import bpy

# 超过这么多对象就只取前 N 个，并在结果里标 truncated。
FINGERPRINT_LIMIT = 500


def _object_signature(obj) -> tuple:
    """只读基础变换属性，不读 matrix_world。

    实测：后台模式 undo 之后，`matrix_world` 可能还停留在撤销前的值（即使调用过
    `view_layer.update()`），拿它算指纹会把「已经回滚」误判成「场景变了」。
    location / rotation_euler / scale 是直接属性，撤销后立刻是新的。
    """
    transform = tuple(round(float(v), 4) for v in obj.location)
    transform += tuple(round(float(v), 4) for v in obj.rotation_euler)
    transform += tuple(round(float(v), 4) for v in obj.scale)
    vertices = 0
    if obj.type == "MESH" and obj.data is not None:
        try:
            vertices = len(obj.data.vertices)
        except (AttributeError, ReferenceError):
            vertices = -1
    return (obj.name, obj.type, transform, vertices, len(obj.modifiers))


def scene_fingerprint(limit: int = FINGERPRINT_LIMIT) -> dict:
    objects = sorted(bpy.data.objects, key=lambda item: item.name)
    truncated = len(objects) > limit
    parts = []
    for obj in objects[:limit]:
        try:
            parts.append(_object_signature(obj))
        except (AttributeError, ReferenceError):
            # 对象在这一瞬间被删掉之类，跳过即可，不为此让整次调用失败
            continue
    digest = hashlib.sha1(repr(parts).encode("utf-8")).hexdigest()[:16]
    return {"hash": digest, "objects": len(objects), "truncated": truncated}


def diff(before: dict | None, after: dict | None) -> dict:
    if not before or not after:
        return {"changed": None, "reason": "没有可用指纹"}
    return {
        "changed": before.get("hash") != after.get("hash"),
        "before": before.get("hash"),
        "after": after.get("hash"),
        "objects_before": before.get("objects"),
        "objects_after": after.get("objects"),
        "truncated": bool(before.get("truncated") or after.get("truncated")),
    }
