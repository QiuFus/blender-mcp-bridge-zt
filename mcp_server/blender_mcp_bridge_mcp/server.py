"""MCP Server：把 Blender 桥接能力暴露成 MCP 工具。

传输走 stdio；同时可选地在本地起一个最小宿主页面（默认 8766）看实时视口。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sys
import time
from dataclasses import dataclass, field

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import TextContent

from . import __version__
from .client import BridgeCallError, BridgeClient, BridgeUnavailable
from .host_web import HostWeb
from .inbox import Inbox, default_inbox_path
from .launcher import open_blender as launch_blender
from .state_machine import PauseGate, ToolGateError


@dataclass
class Config:
    host: str = "127.0.0.1"
    bridge_port: int = 8765
    web_port: int = 8766
    enable_web: bool = True
    fps: float = 5.0
    width: int = 640
    height: int = 480
    request_timeout: float = 30.0
    # 任意代码执行和「改个物体位置」不是一个风险级，单独一个开关，默认关。
    allow_execute_code: bool = False
    # 写文件的落点白名单：空 = 不允许 save_blend / export_glb
    allow_save_roots: list = field(default_factory=list)
    # 待读补充指令时是否硬拦写操作（HUMAN_INTERRUPT）；关掉只留 piggyback 提示
    human_gate: bool = True
    # 收件箱落盘位置；空 = %LOCALAPPDATA%\blender_mcp_bridge\inbox.json
    inbox_file: str = ""


CONFIG = Config()
BRIDGE = BridgeClient(CONFIG.host, CONFIG.bridge_port, request_timeout=CONFIG.request_timeout)
HOST_WEB = HostWeb(CONFIG.web_port)
GATE = PauseGate()

mcp = MCPServer("blender-mcp-bridge", version="0.9.4")

HUMAN_HINT = "用户在你运行期间改了要求，立刻取走并按它调整，不要继续原计划"
HUMAN_MUST_CALL = "get_human_instructions"
HUMAN_LATEST_CHARS = 120
# 这三个工具不进「读也拦一拍」：不让人取指令、不看状态，就只会死循环
HUMAN_EXEMPT = {"bridge_status", "get_pause_state", "get_human_instructions"}


class _HumanState:
    """收件箱相关的可观测状态 + 「读也挡一拍」的账。

    calls_since_pending 的语义：最新一条指令到达后模型调了多少次工具。
    0 就是「压根没调工具」—— 出问题时这一条最能定性。
    """

    def __init__(self) -> None:
        self.last_call_at: float = 0.0
        self.calls_since_pending: int = 0
        self.pending_id: int | None = None
        # 已经为哪些指令挡过一拍的读。严格一次：同一批不再挡第二次，否则每次调用都拦 = 死循环
        self.read_blocked: set[int] = set()


HUMAN = _HumanState()


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def _pending_items() -> list[dict]:
    return HOST_WEB.peek_inbox()


def _pending_summary() -> dict | None:
    """有待读指令时给一个极小的摘要；没有就返回 None（绝不写 null 字段）。"""
    items = _pending_items()
    if not items:
        return None
    latest = str(items[-1].get("text") or "")
    if len(latest) > HUMAN_LATEST_CHARS:
        latest = latest[: HUMAN_LATEST_CHARS - 1] + "…"
    # 第一次被某次工具返回带出去的时刻，页面靠它区分「未读」与「已送出」
    seen_at = HOST_WEB.mark_seen([int(item.get("id") or 0) for item in items])
    HOST_WEB.extra_state["seen_at"] = seen_at
    return {
        "count": len(items),
        "latest": latest,
        "must_call": HUMAN_MUST_CALL,
        "hint": HUMAN_HINT,
    }


def _dumps(payload) -> str:
    """所有文本工具的统一出口 —— piggyback 就挂在这里。

    MCP 是请求-响应，服务端没法主动打断模型；模型下一次能读到的只有工具返回，
    所以待读指令必须夹在任何一次工具返回里，否则它只能一直躺着。
    （get_viewport_snapshot 返回内容块列表，走 `_content_with_pending`，见下。）
    """
    if isinstance(payload, dict) and "human_pending" not in payload:
        pending = _pending_summary()
        if pending:
            payload = {**payload, "human_pending": pending}
    return json.dumps(payload, ensure_ascii=False, indent=2)


async def _call(op: str, params: dict | None = None, timeout: float | None = None):
    try:
        return await BRIDGE.request(op, params or {}, timeout=timeout)
    except BridgeCallError as exc:
        raise ToolError(f"{exc.code}: {exc.message}") from exc
    except BridgeUnavailable as exc:
        raise ToolError(f"BRIDGE_UNAVAILABLE: {exc}") from exc


async def _call_detailed(op: str, params: dict | None = None):
    """写操作用：把 Blender 端带回的附加字段（applied/rolled_back/scene）一并交出去。

    普通 `_call` 只保留 code/message，而「这次调用到底改了场景没有」恰恰在附加字段里。
    """
    try:
        # 写操作不设超时：客户端先放弃、服务端后执行，是「以为没做其实做了」的根源
        return await BRIDGE.request(op, params or {}, timeout=0)
    except BridgeCallError as exc:
        detail = {"code": exc.code, "message": exc.message}
        detail.update(
            {key: value for key, value in exc.payload.items() if key not in ("code", "message")}
        )
        raise ToolError(f"{exc.code}: {json.dumps(detail, ensure_ascii=False)}") from exc
    except BridgeUnavailable as exc:
        raise ToolError(
            f"BRIDGE_UNAVAILABLE: {exc}（写调用可能已经执行过，恢复后先看 get_pause_state 里的 last_write）"
        ) from exc


async def _refresh_gate() -> dict:
    """写操作前主动向 Blender 刷新一次相位，不依赖本地缓存。"""
    addon = await _call("get_pause_state", timeout=5)
    GATE.observe(addon or {})
    return addon or {}


def _human_interrupt(tool: str, items: list[dict], mode: str) -> ToolError:
    """被待读指令挡住时的错误体：原文、收到时间、下一步怎么办，一个都不少。

    mode: "write" = 写操作硬闸（每一拍都挡，直到取走）；
          "read_once" = 读也挡一拍（同一批只挡一次，取走后连读都放行）。
    """
    now = time.time()
    next_step = (
        "先调 get_human_instructions 取走这些指令，按它判断是否需要改计划，然后重试这次调用。"
        "取走之后同一批指令不会再拦。"
        if mode == "write"
        else "先调 get_human_instructions 取走这些指令，再继续观察/操作。同一批指令只会挡这一次。"
    )
    body = {
        "code": "HUMAN_INTERRUPT",
        "mode": mode,
        "tool": tool,
        "count": len(items),
        "instructions": [
            {
                "text": str(item.get("text") or ""),
                "received_at": _iso(float(item.get("at") or now)),
                "age_s": round(now - float(item.get("at") or now), 1),
                "source": item.get("source") or "host",
            }
            for item in items
        ],
        "next": next_step,
    }
    return ToolError("HUMAN_INTERRUPT: " + json.dumps(body, ensure_ascii=False))


def _note_call(tool: str) -> None:
    """每次工具调用记一笔：最近调用时间 + 最新指令之后调了几次。"""
    now = time.time()
    HUMAN.last_call_at = now
    items = _pending_items()
    latest_id = int(items[-1].get("id") or 0) if items else None
    if latest_id is None:
        HUMAN.calls_since_pending = 0
        HUMAN.pending_id = None
        HUMAN.read_blocked.clear()
    elif latest_id != HUMAN.pending_id:
        # 这次调用之前那条指令刚到（或刚到不久）：这个调用本身算第 1 次
        HUMAN.pending_id = latest_id
        HUMAN.calls_since_pending = 1
    else:
        HUMAN.calls_since_pending += 1
    HOST_WEB.extra_state.update(
        {
            "last_call_at": HUMAN.last_call_at,
            "calls_since_pending": HUMAN.calls_since_pending,
        }
    )


def _reset_after_drain() -> None:
    """取走之后把计数器归零。

    不归零的后果 /state 会一直显示「pending=0 但 calls_since_pending=6、seen_at 还留着上一次」，
    页面上的三态就会自相矛盾 —— 数字必须是事实，不能是历史残留。
    """
    HUMAN.read_blocked.clear()  # 这批已经取走，不该再挡任何一次读
    HUMAN.pending_id = None
    HUMAN.calls_since_pending = 0
    HOST_WEB.extra_state.update({"calls_since_pending": 0, "seen_at": 0})


def _read_gate(tool: str) -> None:
    """有待读时，读操作也挡一拍（同一批只挡一次）。

    为什么连读都挡：上一轮实测就是「模型一直在读/抓图，从不写」，piggyback 挂在返回里，
    但它可以一路忽略；挡一拍是把提示变成一次明确的失败，逼它处理。
    """
    if not CONFIG.human_gate or tool in HUMAN_EXEMPT:
        return
    items = _pending_items()
    if not items:
        return
    ids = [int(item.get("id") or 0) for item in items]
    if all(item_id in HUMAN.read_blocked for item_id in ids):
        return  # 这批已经挡过一拍，不再挡第二次
    HUMAN.read_blocked.update(ids)
    raise _human_interrupt(tool, items, "read_once")


async def _enter(tool: str, write: bool = False) -> None:
    """所有工具的统一入口：先记账，再按读/写过闸。"""
    _note_call(tool)
    if write:
        await _before_write(tool)
    else:
        _read_gate(tool)


async def _before_write(tool: str) -> None:
    addon = await _refresh_gate()
    # 顺序是刻意的：暂停是人的手，优先于「有新要求」。人在喊停的时候，
    # 报 AI_PAUSED 比报 HUMAN_INTERRUPT 更贴近现场。
    try:
        GATE.before_write()
    except ToolGateError as exc:
        raise ToolError(
            f"{exc.code}: {exc.message}（当前相位 {GATE.phase.value}，"
            f"暂停里还有 {addon.get('inflight', 0)} 个写操作在跑）"
        ) from exc
    if CONFIG.human_gate:
        items = _pending_items()
        if items:
            raise _human_interrupt(tool, items, "write")


@mcp.tool()
async def bridge_status() -> str:
    """查询 Blender 桥接连接状态：是否连上、端口、插件版本、暂停相位、宿主页面端口。

    返回里如果出现 human_pending，说明用户在你运行期间改了要求 —— 必须立刻调
    get_human_instructions 取走，不要忽略。
    """
    _note_call("bridge_status")
    addon_payload: dict | None = None
    addon_error: str | None = None
    try:
        addon_payload = await _call("get_pause_state", timeout=5)
    except ToolError as exc:
        addon_error = str(exc)

    if addon_payload is not None:
        # 实测踩到：刚起的 server 进程第一次调 bridge_status，这里若不喂 GATE，
        # 报出去的 gate.phase 就是本进程的初始 IDLE，而 Blender 端其实已是 PAUSED。
        GATE.observe(addon_payload)

    # 「在改哪个文件」必须看得见：只报连接正常、不报 filepath，用户不知道 agent 动的是哪个场景
    current_file: dict | None = None
    try:
        scene_state = await _call("get_scene_state", timeout=8)
    except ToolError as exc:
        current_file = {"error": str(exc)}
    else:
        current_file = {
            "filepath": scene_state.get("filepath") or scene_state.get("file"),
            "dirty": bool(scene_state.get("dirty")),
            # 两本账分开报：own = 插件自己记的（写操作绕过 undo，is_dirty 抓不到），
            # is_dirty = Blender 的旗标。dirty_true 是两者取或。
            "dirty_source": scene_state.get("dirty_source"),
            "is_dirty": bool(scene_state.get("is_dirty")),
            "dirty_since_save": bool(scene_state.get("dirty_since_save")),
            "object_count": int(scene_state.get("object_count") or 0),
            "camera": scene_state.get("camera"),
            "blender_version": scene_state.get("blender_version"),
        }

    payload = {
        "address": BRIDGE.address,
        "connected": BRIDGE.connected,
        "subscribed": BRIDGE.subscribed,
        "server": BRIDGE.server_info,
        "frames_received": BRIDGE.frame_count,
        "gate": GATE.describe(),
        "human_gate": {
            "enabled": CONFIG.human_gate,
            "pending": HOST_WEB.pending_count,
            # 便于判「送没送到」：看到了没取走 = 提示强度问题；一直是 0 = 模型压根没调工具
            "seen_at": HOST_WEB.inbox.stats()["seen_at"],
            "calls_since_pending": HUMAN.calls_since_pending,
        },
        "allow_execute_code": CONFIG.allow_execute_code,
        "save_roots": list(CONFIG.allow_save_roots),
        "current_file": current_file,
        "host_page": f"http://127.0.0.1:{HOST_WEB.port}/" if HOST_WEB.running else None,
        # 端口被另一个实例占着时，这里必须说清 —— 只在 stderr 打一行，模型和用户都看不见
        "host_page_error": HOST_WEB.start_error,
        "host_clients": HOST_WEB.clients,
        "addon": addon_payload,
        "addon_error": addon_error,
    }
    return _dumps(payload)


@mcp.tool()
async def scene_sync() -> str:
    """读取场景完整状态。暂停恢复后必须先调用一次，再基于新状态继续规划。

    返回里如果出现 human_pending，说明用户在你运行期间改了要求 —— 必须立刻调
    get_human_instructions 取走，不要忽略。
    """
    await _enter("scene_sync")
    state = await _call("get_scene_state")
    pause = state.get("pause") or {}
    GATE.observe(pause)
    GATE.clear_sync_requirement()
    return _dumps(state)


@mcp.tool()
async def list_objects(type: str = "", limit: int = 100, include_hidden: bool = True) -> str:
    """列出场景对象。type 可填 MESH/CAMERA/LIGHT 等（空表示全部）。"""
    await _enter("list_objects")
    params = {"type": type, "limit": limit, "include_hidden": include_hidden}
    return _dumps(await _call("list_objects", params))


@mcp.tool()
async def get_object(name: str) -> str:
    """读取单个对象的变换、材质、修改器、网格统计。"""
    await _enter("get_object")
    return _dumps(await _call("get_object", {"name": name}))


@mcp.tool()
async def get_viewport_snapshot(width: int = 960, height: int = 540) -> list[Image | TextContent]:
    """按需抓一张当前视口的高分辨率快照（JPEG）。实时预览请开宿主页面。

    有待读补充指令时，返回的是 [图片, 文本] 两个内容块，文本块里带 human_pending；
    没有待读就只返回图片（与老版本行为一致）。
    """
    await _enter("get_viewport_snapshot")
    data = await _call("snapshot", {"width": width, "height": height, "timeout": 20})
    image = Image(data=base64.b64decode(data["image"]), format="jpeg")
    pending = _pending_summary()
    if not pending:
        return [image]
    # 抓图也要能带货：上一轮实测里模型整段时间只读/抓图，从不写，图片返回就是唯一信道
    return [image, TextContent(type="text", text=_dumps({"human_pending": pending}))]


@mcp.tool()
async def get_pause_state() -> str:
    """查询暂停相位（IDLE / RUNNING / PAUSE_REQUESTED / PAUSED）与相关计数。"""
    _note_call("get_pause_state")
    addon = await _call("get_pause_state")
    GATE.observe(addon)
    return _dumps({"gate": GATE.describe(), "addon": addon})


@mcp.tool()
async def get_human_instructions() -> str:
    """取走用户在宿主页面补充的指令（取走即清空）。**任何时刻都可以调**，不必等暂停或恢复。

    只要还有未读指令，写操作会被 HUMAN_INTERRUPT 挡住（每一拍都挡）；其它工具
    （读、抓图也算）第一次调用也会被挡一拍，取走即放行。所以看到任何工具返回里带
    human_pending，就该立刻调这个。
    返回 taken_at（取走时刻）、count，以及每条指令的 text / received_at / age_s / source。
    """
    taken_at = time.time()
    _note_call("get_human_instructions")
    items = HOST_WEB.drain_inbox()
    _reset_after_drain()
    payload_items = []
    for item in items:
        at = float(item.get("at") or taken_at)
        payload_items.append(
            {
                "text": str(item.get("text") or ""),
                "at": at,
                "received_at": _iso(at),
                "age_s": round(taken_at - at, 1),
                "source": item.get("source") or "host",
            }
        )
    # 取走即空，所以这里不会带上 human_pending（有就说明刚又被塞了一条）
    return _dumps(
        {
            "taken_at": taken_at,
            "taken_at_iso": _iso(taken_at),
            "count": len(items),
            "items": payload_items,
        }
    )


@mcp.tool()
async def set_object_transform(
    name: str,
    location: list[float] | None = None,
    rotation_euler: list[float] | None = None,
    rotation_deg: list[float] | None = None,
    scale: list[float] | None = None,
    relative: bool = False,
) -> str:
    """改一个对象的变换（结构化写）。

    `relative=False`（默认）是绝对覆盖，行为与旧版一致；`relative=True` 是增量：
    location 加上该向量；rotation 是**对象局部轴**上的欧拉增量；scale 逐轴相乘。

    旋转口径统一：`rotation_euler` **始终是弧度**；要按度给就用 `rotation_deg`
    （内部换算成弧度），两种输入只能给一个，同给报 `BAD_REQUEST`。
    绝对与相对都适用。返回里的 `rotation_input` 标明本次用的是 `deg` / `rad` / `none`。局部旋转用四元数复合实现（90° 再转 90° = 180°），返回的 euler 是等价分解。

    原子性：先把参数全部校验完再落地，失败按旧值整体还原，不会留半截。
    返回里 applied / rolled_back / atomic / relative / scene.changed 说明这次调用到底改了没有。
    暂停期间会被拒绝（AI_PAUSED）。
    """
    await _enter("set_object_transform", write=True)
    params: dict = {"name": name}
    if location is not None:
        params["location"] = list(location)
    if rotation_euler is not None:
        params["rotation_euler"] = list(rotation_euler)
    if rotation_deg is not None:
        params["rotation_deg"] = list(rotation_deg)
    if scale is not None:
        params["scale"] = list(scale)
    if relative:
        params["relative"] = True
    result = await _call_detailed("set_object_transform", params)
    GATE.clear_sync_requirement()
    return _dumps(result)


@mcp.tool()
async def execute_blender_code(code: str) -> str:
    """在 Blender 里执行任意 Python（高风险，服务器默认关闭，需要 --allow-execute-code）。

    与结构化写分开开关：改个物体位置和执行任意代码不是一个风险级。
    抛异常时会尽力 undo 一步并用场景指纹验收，返回里的 rolled_back / atomic / scene.changed
    说明回滚是否真的成立——后台模式（blender -b）下不保证能回滚。
    """
    if not CONFIG.allow_execute_code:
        raise ToolError(
            "EXECUTE_CODE_DISABLED: 服务器启动时没有 --allow-execute-code，任意代码执行是关闭的。"
            "结构化写（如 set_object_transform）不受此开关影响。"
        )
    await _enter("execute_blender_code", write=True)
    result = await _call_detailed("execute_code", {"code": code})
    GATE.clear_sync_requirement()
    return _dumps(result)


@mcp.tool()
async def create_primitive(
    type: str,
    name: str,
    location: list[float] | None = None,
    scale: list[float] | None = None,
    rotation: list[float] | None = None,
    params: dict | None = None,
) -> str:
    """新建一个基础几何体：type 取 cube / sphere / cylinder / plane / cone / icosphere / circle。

    每种类型开放的参数（不传就用默认值，默认值等于 0.7.1 的旧行为）：
      cube: size；sphere: segments=32, rings=16, radius；cylinder: vertices=32, radius, depth；
      plane: x_segments=1, y_segments=1, size；cone: vertices=32, radius1=1, radius2=0, depth；
      icosphere: subdivisions=2, radius；circle: vertices=32, radius, fill=true。
    边界：3≤vertices/segments≤256、2≤rings≤128、1≤subdivisions≤6、1≤x/y_segments≤256、
    长度类 >0（radius2 可为 0）。越界一律 BAD_REQUEST 并回显实际收到的值。

    重名直接报 NAME_EXISTS（不会静默改成 .001）。失败会把新建的对象删掉，
    返回里 applied / rolled_back / atomic / scene.changed 说明到底改没改。
    暂停期间会被拒绝（AI_PAUSED）。
    """
    await _enter("create_primitive", write=True)
    payload: dict = {"type": type, "name": name}
    if location is not None:
        payload["location"] = list(location)
    if scale is not None:
        payload["scale"] = list(scale)
    if rotation is not None:
        payload["rotation"] = list(rotation)
    if params is not None:
        payload["params"] = params
    result = await _call_detailed("create_primitive", payload)
    GATE.clear_sync_requirement()
    return _dumps(result)


@mcp.tool()
async def delete_object(
    name: str | None = None,
    names: list[str] | None = None,
    force: bool = False,
) -> str:
    """按名字删对象；也支持一次删一批（`names`，比逐个调用省上百次往返）。

    `name` 与 `names` 只能给一个。`names` 为 1–500 条，逐个删：中间不存在的进 `not_found`，
    不整体失败；全部都不存在才报 NOT_FOUND；一次调用只压一次 undo。
    目标是相机或灯光时必须显式 force=true（删掉可能让渲染/抓帧失效）。
    不做通配 / 正则 / 「删全部」。
    """
    if name and names:
        raise ToolError("BAD_REQUEST: name 与 names 只能给一个")
    await _enter("delete_object", write=True)
    payload: dict = {"force": bool(force)}
    if names is not None:
        payload["names"] = list(names)
    else:
        payload["name"] = name
    result = await _call_detailed("delete_object", payload)
    GATE.clear_sync_requirement()
    return _dumps(result)


@mcp.tool()
async def duplicate_object(
    name: str,
    new_name: str,
    location: list[float] | None = None,
    rotation: list[float] | None = None,
    scale: list[float] | None = None,
    linked: bool = False,
) -> str:
    """复制一个对象（连同修改器与父级），放进源对象所在的 collection。

    `linked=False`（默认）时 mesh 数据独立复制；`linked=True` 共享同一份数据。
    `new_name` 已存在报 NAME_EXISTS，不复制。给的 location / rotation / scale 直接**覆盖**
    新对象对应的局部值（不是偏移）。返回与 get_object 同口径的摘要。
    """
    await _enter("duplicate_object", write=True)
    payload: dict = {"name": name, "new_name": new_name, "linked": bool(linked)}
    if location is not None:
        payload["location"] = list(location)
    if rotation is not None:
        payload["rotation"] = list(rotation)
    if scale is not None:
        payload["scale"] = list(scale)
    result = await _call_detailed("duplicate_object", payload)
    GATE.clear_sync_requirement()
    return _dumps(result)


@mcp.tool()
async def rename_object(old_name: str, new_name: str) -> str:
    """只改对象名：新名已存在报 NAME_EXISTS，旧名不存在报 NOT_FOUND。

    材质与 mesh 数据块的名字**不跟改**（它们可能被别的对象共用）。
    """
    await _enter("rename_object", write=True)
    result = await _call_detailed("rename_object", {"old_name": old_name, "new_name": new_name})
    GATE.clear_sync_requirement()
    return _dumps(result)


@mcp.tool()
async def select_objects(names: list[str], mode: str = "replace") -> str:
    """设选择集：`replace` 先清空再选 / `add` 追加；最后一个找到的对象设为 active。

    不存在的名字进 `not_found`，不整体失败。给 `export_glb(selection=true)` 一个入口。
    """
    await _enter("select_objects", write=True)
    result = await _call_detailed("select_objects", {"names": list(names), "mode": mode})
    GATE.clear_sync_requirement()
    return _dumps(result)


@mcp.tool()
async def set_parent(
    child: str,
    parent: str | None = None,
    keep_transform: bool = True,
) -> str:
    """给对象设父级；`parent=None` 表示解父。不做 join（合并不可逆）。

    `keep_transform=True` 用 matrix_parent_inverse 保住世界位置：父子建立后 child 的
    世界矩阵不变（返回 world_before / world_after 供核对）。
    """
    await _enter("set_parent", write=True)
    payload: dict = {"child": child, "keep_transform": bool(keep_transform)}
    if parent not in (None, ""):
        payload["parent"] = parent
    result = await _call_detailed("set_parent", payload)
    GATE.clear_sync_requirement()
    return _dumps(result)


@mcp.tool()
async def set_visibility(
    name: str | None = None,
    names: list[str] | None = None,
    hide_viewport: bool | None = None,
    hide_render: bool | None = None,
) -> str:
    """改对象可见性：`hide_viewport`（视口隐藏）/ `hide_render`（渲染隐藏）。

    `name` 与 `names` 二选一；`names` 1–500 条，部分不存在进 `not_found`，全部不存在才报
    NOT_FOUND。两个可见性至少给一个。改的是原生 `obj.hide_viewport` / `obj.hide_render`，
    不是绑选择集的 `hide_set()`；返回每个对象的现值。一次调用只压一次 undo。
    """
    if name and names:
        raise ToolError("BAD_REQUEST: name 与 names 只能给一个")
    if hide_viewport is None and hide_render is None:
        raise ToolError("BAD_REQUEST: hide_viewport 与 hide_render 至少给一个")
    await _enter("set_visibility", write=True)
    payload: dict = {}
    if names is not None:
        payload["names"] = list(names)
    else:
        payload["name"] = name
    if hide_viewport is not None:
        payload["hide_viewport"] = bool(hide_viewport)
    if hide_render is not None:
        payload["hide_render"] = bool(hide_render)
    result = await _call_detailed("set_visibility", payload)
    GATE.clear_sync_requirement()
    return _dumps(result)


@mcp.tool()
async def set_view(
    preset: str | None = None,
    frame_all: bool = True,
    azimuth: float | None = None,
    elevation: float | None = None,
    distance: float | None = None,
    target: str | list[float] | None = None,
) -> str:
    """调整当前 3D 视口：标准 preset，或任意球面机位（读操作，不改场景、不置脏）。

    preset ∈ front / back / left / right / top / bottom；`frame_all=True` 再取景全部。
    自由机位：`azimuth` 度、绕 Z 轴；`elevation` 度、仰角；`distance` > 0；`target` 为对象名
    或 [x, y, z]。角度约定：**azimuth=0 朝 -Y（角色正面）；绕 Z 轴、从 +Z 俯视逆时针为正；
    elevation=0 水平视线，正值抬高俯视，负值压低仰视**。target 缺省取场景全部 MESH 的
    包围盒中心。preset 与自由机位参数互斥；自由机位要 az/el/distance 三个都给，
    `frame_all` 只在 preset 模式生效。后台模式报 NO_VIEWPORT；不建临时相机。
    """
    payload: dict = {"frame_all": bool(frame_all)}
    if preset is not None:
        payload["preset"] = preset
    for key, value in (("azimuth", azimuth), ("elevation", elevation),
                       ("distance", distance), ("target", target)):
        if value is not None:
            payload[key] = value
    await _enter("set_view")
    result = await _call("set_view", payload)
    return _dumps(result)


@mcp.tool()
async def set_viewport_shading(
    light: str | None = None,
    color_type: str | None = None,
    show_cavity: bool | None = None,
    show_shadows: bool | None = None,
    show_specular_highlight: bool | None = None,
) -> str:
    """改当前 3D 视口的显示 shading（读操作，不改对象/材质、不置脏）。

    light ∈ STUDIO / MATCAP / FLAT；color_type ∈ MATERIAL / OBJECT / RANDOM / VERTEX /
    TEXTURE / SINGLE；三个 show_* 为 bool。至少给一个。只改视口显示，材质 roughness /
    specular 与最终静帧渲染不归本工具；后台模式报 NO_VIEWPORT。
    """
    payload: dict = {}
    for key, value in (("light", light), ("color_type", color_type),
                       ("show_cavity", show_cavity), ("show_shadows", show_shadows),
                       ("show_specular_highlight", show_specular_highlight)):
        if value is not None:
            payload[key] = value
    await _enter("set_viewport_shading")
    result = await _call("set_viewport_shading", payload)
    return _dumps(result)


@mcp.tool()
async def set_material_color(
    name: str,
    color: list[float],
    material: str = "",
) -> str:
    """给对象建/改材质并设 diffuse_color（Solid 模式视口看到的就是它，不是节点 Base Color）。

    color 用 0..1 的 [r, g, b] 或 [r, g, b, a]。对象没有材质槽时会新建一个。
    """
    await _enter("set_material_color", write=True)
    params: dict = {"name": name, "color": list(color)}
    if material:
        params["material"] = material
    result = await _call_detailed("set_material_color", params)
    GATE.clear_sync_requirement()
    return _dumps(result)


@mcp.tool()
async def add_modifier(
    name: str,
    type: str,
    modifier_name: str = "",
    params: dict | None = None,
) -> str:
    """给对象加修改器：type 取 subsurf（细分）/ mirror（镜像）/ array（阵列）/
    decimate（减面）/ bevel（倒角）/ boolean（布尔）。

    params 里直接用 Blender 原生属性名，只开放常用几个：
      decimate: ratio（0<ratio≤1）、decimate_type（COLLAPSE / PLANAR / UNSUBDIV）
      bevel: width、segments、limit_method（NONE / ANGLE / WEIGHT / VGROUP）、angle_limit（度）
      boolean: operation（DIFFERENCE / UNION / INTERSECT）、solver（EXACT / FAST）、
               object（操作数对象名，必填且必须是另一个 MESH）、use_self、use_hole_tolerant
    boolean 只挂修改器、不 apply，保留后续按件改的粒度。5.3.1 的原生枚举里没有 PLANAR
    （对应 DISSOLVE），传 PLANAR 会映射成 DISSOLVE；limit_method 的 VCOORD 映射成 VGROUP；
    solver 的 FAST 映射成原生 FLOAT（5.3.1 已无 FAST）。返回的 params 一律是原生值。
    """
    await _enter("add_modifier", write=True)
    payload: dict = {"name": name, "type": type}
    if modifier_name:
        payload["modifier_name"] = modifier_name
    if params:
        payload["params"] = params
    result = await _call_detailed("add_modifier", payload)
    GATE.clear_sync_requirement()
    return _dumps(result)


@mcp.tool()
async def set_modifier_param(name: str, modifier: str, params: dict) -> str:
    """改修改器参数，键名用 Blender 原生名；不认识的键会报 BAD_REQUEST 并列出可用的。

    任意类型修改器都接受两个原生开关：`show_viewport` / `show_render`（bool），
    用来停用修改器（比如把布尔刀 mute 掉，不必再挪刀体）。不做上移/下移排序，也不 apply。
    """
    await _enter("set_modifier_param", write=True)
    result = await _call_detailed(
        "set_modifier_param", {"name": name, "modifier": modifier, "params": params}
    )
    GATE.clear_sync_requirement()
    return _dumps(result)


@mcp.tool()
async def remove_modifier(name: str, modifier: str) -> str:
    """删掉对象上的一个修改器；主对象或修改器名不存在都报 NOT_FOUND。

    修改器名不存在时返回 extra 的现有修改器列表。删除成功一次 undo + 置脏，
    返回被删修改器的名字/类型与剩余修改器快照。不做 apply，也不做排序。
    """
    await _enter("remove_modifier", write=True)
    result = await _call_detailed(
        "remove_modifier", {"name": name, "modifier": modifier}
    )
    GATE.clear_sync_requirement()
    return _dumps(result)


@mcp.tool()
async def set_shading(
    name: str,
    mode: str = "smooth",
    auto_smooth_angle: float | None = None,
) -> str:
    """切对象的 smooth / flat 着色；给了 auto_smooth_angle（度，0<角度≤180）就上自动平滑。

    实测（Blender 5.3.1）：自动平滑**不是算子标记，而是往对象上加一个
    `Smooth by Angle`（NODES）修改器**，角度存在 node_group 的 `Input_1` 上；
    重复设置会复用同一个修改器。返回里 auto_smooth.method="modifier"、modifier 名与
    类型，并在 modifiers 列表里如实列出它（后续 set_modifier_param / 用户都能看见）。
    mode=flat 与 auto_smooth_angle 互斥（BAD_REQUEST）。暂停期间会被拒绝。
    """
    await _enter("set_shading", write=True)
    payload: dict = {"name": name, "mode": mode}
    if auto_smooth_angle is not None:
        payload["auto_smooth_angle"] = float(auto_smooth_angle)
    result = await _call_detailed("set_shading", payload)
    GATE.clear_sync_requirement()
    return _dumps(result)


@mcp.tool()
async def open_blender(timeout: float = 90.0, file: str = "") -> str:
    """确保本机有 Blender 在跑、桥接已开：没有就拉起来，已经有了就复用。

    做的事：探测 blender.exe（BLENDER_EXE → 仓库上层 Tools\\Blender-* → Program Files，
    **不查 PATH**）→ 扩展版本不对就先 install-file → 用 --python 拉起自启脚本
    （启用 bl_ext.user_default.blender_mcp_bridge 并 start_server(8765)）→ 轮询直到收到 hello，
    返回 addon_version 与耗时。8765 上已有桥接时直接复用，不重复开 Blender。

    `file` 非空时：冷启动会在打开桥接之前先把该 .blend 装载好（起来就是那个场景），
    返回里带 filepath / object_count 让你核对；**若已有实例在跑，则不重启 Blender**，
    改为对当前实例执行 open_blend（写操作：暂停或未读指令时会被拒）。
    `file` 同样受 `--allow-save-root` 白名单约束，必须是绝对路径、`.blend`、文件已存在。

    **本工具不会关闭 Blender**：进程启动后即交还给用户。起不来（超时 / 进程退出 / 端口被占）
    会报明确错误并附日志尾部，不会静默失败。
    """
    file = (file or "").strip()
    if file:
        _require_save_root("open_blender(file=…)")
        _check_blend_request_path("open_blender", file)
        try:
            result = await launch_blender(
                CONFIG.host,
                CONFIG.bridge_port,
                __version__,
                timeout=float(timeout or 90.0),
                file=file,
            )
        except Exception as exc:  # noqa: BLE001
            raise ToolError(f"OPEN_BLENDER_FAILED: {exc}") from exc
        if result.get("reused"):
            # 已有实例：不重启 Blender，改走 open_blend（写操作，暂停 / 未读指令照样拦）
            opened = await _open_blend_impl(file, force=False)
            payload = json.loads(_dumps({**result, "open_blend": opened}))
            payload["note"] = (
                "已有桥接在跑，没有重启 Blender；已对当前实例执行 open_blend"
                "（force=False，dirty 会被拒，那就直接调 open_blend 带 force=True）"
            )
            return _dumps(payload)
        return _dumps(result)

    try:
        result = await launch_blender(
            CONFIG.host, CONFIG.bridge_port, __version__, timeout=float(timeout or 90.0)
        )
    except Exception as exc:  # noqa: BLE001 - 统一转成可读的工具错误
        raise ToolError(f"OPEN_BLENDER_FAILED: {exc}") from exc
    return _dumps(result)


def _require_save_root(tool: str) -> None:
    if not CONFIG.allow_save_roots:
        raise ToolError(
            f"NO_SAVE_ROOT: 没有配置白名单，{tool} 不可用（装载与写出受同一套白名单约束）。"
            "在连接器参数（或直接启动命令）里加 --allow-save-root <绝对目录>，可多次。"
        )


def _check_blend_request_path(tool: str, path: str) -> None:
    """server 侧先做一遍便宜的检查，错就早点错，别拉 Blender 起来才发现。"""
    if not os.path.isabs(path):
        raise ToolError(f"BAD_REQUEST: path 必须是绝对路径（收到 {path!r}）")
    if ".." in path.replace("\\", "/").split("/"):
        raise ToolError(f"BAD_REQUEST: path 里不允许出现 .. 段（收到 {path!r}）")
    if not path.lower().endswith(".blend"):
        raise ToolError(f"BAD_REQUEST: path 必须以 .blend 结尾（收到 {path!r}）")
    if not os.path.isfile(path):
        raise ToolError(f"NOT_FOUND: 文件不存在：{path}")


async def _open_blend_impl(path: str, force: bool = False) -> dict:
    """open_blend 的共同实现：open_blender(file=) 复用时也走这里。"""
    await _enter("open_blend", write=True)
    result = await _call_detailed(
        "open_blend",
        {"path": path, "roots": list(CONFIG.allow_save_roots), "force": bool(force)},
    )
    GATE.clear_sync_requirement()
    return result


@mcp.tool()
async def open_blend(path: str, force: bool = False) -> str:
    """把已有 .blend 装载到**当前**正在跑的 Blender 里（不是新开一个窗口）。

    用途：接着上次的活儿干。先 open_blend，再 list_objects / get_viewport_snapshot 看它到底装了
    什么；**不要**只凭「已打开」就往下写。

    - 路径：绝对路径、`.blend`、文件必须存在，且必须落在 `--allow-save-root` 白名单内
      （读与写受同一套白名单约束）。`..`、白名单外、非 `.blend`、文件不存在一律拒。
    - 坏文件不预检：交给 Blender 自己判，失败时把 Blender 的原始错误原样回给你。
    - 当前场景有未保存的修改时默认拒绝（`dirty` = `is_dirty` **或** 插件自记账
      `dirty_since_save`）。只看 `is_dirty` 不够：本插件的写走 bmesh / 属性直赋、绕过 undo 系统，
      `is_dirty` 会一直是 False，刚建的对象能被静默丢掉。拒绝时返回里有 `is_dirty` /
      `dirty_source`（own / is_dirty / both / none）/ 当前 `filepath` / `object_count`；
      确认要丢掉再传 `force=True`。GUI 下 Blender 会弹「保存修改？」的窗，agent 看不到也点不了，
      所以这道闸必须由你显式跨过。
    - 打开后 `bpy.data` 整个换掉。实测 5.3.1 原 timer 仍注册着，但工具仍会重新 ensure pump
      （幂等）并返回证据：`filepath` / `object_count` / `objects` / `addon_version` /
      `pump.timer_registered` / `self_check`。`self_check.ok` 为 false 时说明这次装载后桥接可能
      哑了（socket 活着但没人取活），别继续。
    - 写操作：暂停期间报 AI_PAUSED；有待读补充指令时报 HUMAN_INTERRUPT。
    """
    _require_save_root("open_blend")
    _check_blend_request_path("open_blend", path)
    result = await _open_blend_impl(path, force=force)
    return _dumps(result)


@mcp.tool()
async def save_blend(path: str) -> str:
    """把当前场景另存为 .blend，返回实际写入的绝对路径与文件大小。

    路径白名单：只有启动时用 `--allow-save-root <绝对目录>`（可多次）声明过的目录下才允许写。
    没配白名单时本工具直接报错并说明怎么配。拒绝 `..`、拒绝逃逸到白名单外、拒绝非 `.blend` 后缀。
    这是写盘操作：暂停期间会被拒绝（AI_PAUSED），失败会删掉这次的残文件。
    """
    if not CONFIG.allow_save_roots:
        raise ToolError(
            "NO_SAVE_ROOT: 没有配置保存白名单，save_blend 与 export_glb 都不可用。"
            "在连接器参数（或直接启动命令）里加 --allow-save-root <绝对目录>，可多次；"
            "例如 --allow-save-root C:\\Dpan\\Qiufus_studio\\plugins\\out。"
        )
    await _enter("save_blend", write=True)
    result = await _call_detailed(
        "save_blend", {"path": path, "roots": list(CONFIG.allow_save_roots)}
    )
    GATE.clear_sync_requirement()
    return _dumps(result)


@mcp.tool()
async def export_glb(path: str, selection: bool = False) -> str:
    """把场景导出成 .glb（给非 Blender 的人看成果），返回路径与大小。

    selection=true 只导选中对象，否则导整个场景。同样受 `--allow-save-root` 白名单约束：
    没配白名单直接报错，`..`、白名单外的路径、非 `.glb` 后缀一律拒绝。
    写盘操作，暂停期间会被拒绝（AI_PAUSED）。
    """
    if not CONFIG.allow_save_roots:
        raise ToolError(
            "NO_SAVE_ROOT: 没有配置保存白名单，save_blend 与 export_glb 都不可用。"
            "在连接器参数（或直接启动命令）里加 --allow-save-root <绝对目录>，可多次。"
        )
    await _enter("export_glb", write=True)
    result = await _call_detailed(
        "export_glb",
        {"path": path, "selection": bool(selection), "roots": list(CONFIG.allow_save_roots)},
    )
    GATE.clear_sync_requirement()
    return _dumps(result)


async def _on_stream_wanted(wanted: bool) -> None:
    """宿主页面有人打开就开始推流，没人就停，省掉空转的视口渲染。"""
    try:
        if wanted:
            if not BRIDGE.subscribed:
                await BRIDGE.subscribe(fps=CONFIG.fps, width=CONFIG.width, height=CONFIG.height)
        else:
            await BRIDGE.unsubscribe()
    except Exception as exc:  # noqa: BLE001 - 推流失败不该拖垮宿主
        HOST_WEB.publish_state({"error": str(exc)})


def _parse_args(argv: list[str] | None = None) -> Config:
    parser = argparse.ArgumentParser(prog="blender-mcp-bridge")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--bridge-port", type=int, default=8765)
    parser.add_argument("--web-port", type=int, default=8766)
    parser.add_argument("--no-web", action="store_true", help="不起宿主页面，只做 MCP 工具通道")
    parser.add_argument("--fps", type=float, default=5.0)
    parser.add_argument("--width", type=int, default=640)
    parser.add_argument("--height", type=int, default=480)
    parser.add_argument(
        "--allow-execute-code",
        action="store_true",
        help="允许 execute_blender_code 执行任意 Python（默认关闭，风险自担）",
    )
    parser.add_argument(
        "--allow-save-root",
        action="append",
        default=[],
        metavar="DIR",
        help="允许 save_blend / export_glb 写文件的根目录（绝对路径，可多次）；不配则两个工具都不可用",
    )
    parser.add_argument(
        "--no-human-gate",
        action="store_true",
        help="关掉「有待读补充指令时硬拦写操作」的开关（默认开）；piggyback 提示不受影响",
    )
    parser.add_argument(
        "--inbox-file",
        default="",
        metavar="PATH",
        help="补充指令收件箱的落盘位置（默认 %%LOCALAPPDATA%%\\blender_mcp_bridge\\inbox.json）；"
        "多实例共用同一个文件即可共享未读",
    )
    parser.add_argument(
        "--request-timeout",
        type=float,
        default=30.0,
        help="只读调用的超时秒数；写操作不受此限制",
    )
    args = parser.parse_args(argv)
    return Config(
        host=args.host,
        bridge_port=args.bridge_port,
        web_port=args.web_port,
        enable_web=not args.no_web,
        fps=args.fps,
        width=args.width,
        height=args.height,
        request_timeout=args.request_timeout,
        allow_execute_code=bool(args.allow_execute_code),
        allow_save_roots=list(args.allow_save_root or []),
        human_gate=not args.no_human_gate,
        inbox_file=args.inbox_file,
    )


def log(message: str) -> None:
    """只能在 stderr 上说话：stdout 是 JSON-RPC 独占的，混一行进去客户端就解析失败。"""
    print(message, file=sys.stderr, flush=True)


def _stdio_encoding() -> str:
    """当前 stdout 文本层用的编码名，写进横幅给自检断言用（只有进程启动时会被改写一次）。"""
    return str(getattr(sys.stdout, "encoding", "") or "unknown")


def _force_utf8_stdio() -> None:
    """把 stdin/stdout 的文本层钉成 UTF-8。

    Windows 下 Python 的 stdio 默认跟控制台代码页走（常见 cp936），工具要收发
    「顽皮少年」这类中文对象名，靠默认编码会在 JSON-RPC 里变成 GBK 字节，
    对端按 UTF-8 读回来就是乱码。这里显式改写，客户端侧仍建议带 -X utf8（双保险）。
    """
    for name in ("stdin", "stdout"):
        stream = getattr(sys, name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="strict")
        except (OSError, ValueError) as exc:  # 极少数重定向场景改写不了，别把进程带走
            log(f"[blender-mcp-bridge] {name} 切 UTF-8 失败：{exc}")


async def _run() -> None:
    loop = asyncio.get_running_loop()
    if CONFIG.enable_web:
        HOST_WEB.on_stream_wanted = _on_stream_wanted
        try:
            HOST_WEB.start(loop)
        except OSError as exc:
            log(f"[blender-mcp-bridge] 宿主页面端口 {CONFIG.web_port} 起不来：{exc}")
    log(
        f"[blender-mcp-bridge] bridge={BRIDGE.address} web="
        f"{'http://127.0.0.1:%d/' % CONFIG.web_port if HOST_WEB.running else 'off'}"
        f" execute_code={'on' if CONFIG.allow_execute_code else 'off'}"
        f" human_gate={'on' if CONFIG.human_gate else 'off'}"
        f" inbox={HOST_WEB.inbox.path}"
        # 把文本层编码写进横幅：自检靠它断言「启动时真的切成 UTF-8 了」，
        # 手工排查时也能一眼看到是不是被环境变量按回 cp936。
        f" stdio={_stdio_encoding()}"
    )
    try:
        await mcp.run_stdio_async()
    finally:
        await BRIDGE.close()
        HOST_WEB.stop()


def main(argv: list[str] | None = None) -> None:
    global CONFIG, BRIDGE
    _force_utf8_stdio()
    CONFIG = _parse_args(argv)
    # HostWeb 是模块导入时按默认 8766 建好的，这里必须把端口补进去；
    # 否则 --web-port 静默失效：banner 打印你给的端口，实际监听还是 8766。
    HOST_WEB.port = CONFIG.web_port
    # 收件箱同理：模块导入时用的是默认路径，这里按 --inbox-file 换掉
    HOST_WEB.inbox = Inbox(CONFIG.inbox_file or default_inbox_path())
    BRIDGE = BridgeClient(CONFIG.host, CONFIG.bridge_port, request_timeout=CONFIG.request_timeout)
    BRIDGE.set_frame_callback(HOST_WEB.publish_frame)
    asyncio.run(_run())


if __name__ == "__main__":
    main()
