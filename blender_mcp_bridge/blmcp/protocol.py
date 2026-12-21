"""桥接协议：一行一条 JSON，请求带 id，响应原样带回 id。"""

from __future__ import annotations

import json
from typing import Any

PROTOCOL_VERSION = 1

# 单行上限，防呆；一帧 base64 约 100 KB，留足余量。
MAX_LINE = 8 * 1024 * 1024

OP_HELLO = "hello"
OP_PING = "ping"
OP_GET_SCENE_STATE = "get_scene_state"
OP_LIST_OBJECTS = "list_objects"
OP_GET_OBJECT = "get_object"
OP_SNAPSHOT = "snapshot"
OP_GET_PAUSE_STATE = "get_pause_state"
OP_REQUEST_PAUSE = "request_pause"
OP_SET_OBJECT_TRANSFORM = "set_object_transform"
OP_EXECUTE_CODE = "execute_code"
OP_CREATE_PRIMITIVE = "create_primitive"
OP_DELETE_OBJECT = "delete_object"
OP_SET_MATERIAL_COLOR = "set_material_color"
OP_ADD_MODIFIER = "add_modifier"
OP_SET_MODIFIER_PARAM = "set_modifier_param"
OP_SET_SHADING = "set_shading"
OP_SAVE_BLEND = "save_blend"
OP_EXPORT_GLB = "export_glb"
OP_OPEN_BLEND = "open_blend"
OP_DUPLICATE_OBJECT = "duplicate_object"
OP_RENAME_OBJECT = "rename_object"
OP_SELECT_OBJECTS = "select_objects"
OP_SET_PARENT = "set_parent"
OP_SET_VISIBILITY = "set_visibility"
OP_SET_VIEW = "set_view"
OP_REMOVE_MODIFIER = "remove_modifier"
OP_SET_VIEWPORT_SHADING = "set_viewport_shading"
OP_SUBSCRIBE = "subscribe"
OP_UNSUBSCRIBE = "unsubscribe"

# 会改场景的操作。暂停期间一律拒绝，且不设超时（不允许「客户端先放弃、服务端后执行」）。
WRITE_OPS = frozenset(
    {
        OP_SET_OBJECT_TRANSFORM,
        OP_EXECUTE_CODE,
        OP_CREATE_PRIMITIVE,
        OP_DELETE_OBJECT,
        OP_SET_MATERIAL_COLOR,
        OP_ADD_MODIFIER,
        OP_SET_MODIFIER_PARAM,
        OP_REMOVE_MODIFIER,
        OP_SET_SHADING,
        OP_SAVE_BLEND,
        OP_EXPORT_GLB,
        # 装载文件把 bpy.data 整个换掉，等于一次彻底的写：暂停期间必须拒
        OP_OPEN_BLEND,
        OP_DUPLICATE_OBJECT,
        OP_RENAME_OBJECT,
        OP_SELECT_OBJECTS,
        OP_SET_PARENT,
        OP_SET_VISIBILITY,
    }
)

# 只碰插件自己的状态、不需要进主线程队列的操作（暂停请求要能立刻生效，
# 不能跟正在跑的写操作排在同一个队列后面）。
SERVER_THREAD_OPS = frozenset({OP_REQUEST_PAUSE, OP_GET_PAUSE_STATE})

# 恢复（resume）刻意不在协议里：只有 Blender 侧边栏能解除暂停。


class BridgeError(Exception):
    """带错误码的异常，最终原样回给调用方。"""

    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra

    def to_payload(self) -> dict:
        payload = {"code": self.code, "message": self.message}
        payload.update(self.extra)
        return payload


def loads(line: bytes) -> dict:
    try:
        data = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise BridgeError("BAD_REQUEST", f"不是合法的 JSON 行：{exc}") from exc
    if not isinstance(data, dict):
        raise BridgeError("BAD_REQUEST", "消息必须是 JSON 对象")
    return data


def dumps(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
