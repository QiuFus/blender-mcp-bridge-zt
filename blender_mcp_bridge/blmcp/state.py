"""插件侧共享状态 + 暂停相位。

暂停的判定权在用户手里（Blender 侧边栏按钮），Agent 只能读相位、不能自行解除。
一次 MCP 调用 = 一个操作单位，暂停只在两次调用之间生效：

    用户点暂停 ──► pause_requested = True
                    │
                    ├─ 还有写操作没跑完 → PAUSE_REQUESTED（写了会拒，但手上这次会跑完）
                    └─ 写操作都跑完了   → PAUSED（干净的停点，可以注入补充指令）

恢复只能由用户点「恢复」触发，恢复后 MCP Server 侧要求先重新同步场景。
"""

from __future__ import annotations

import time
from typing import Any

PHASE_IDLE = "IDLE"
PHASE_RUNNING = "RUNNING"
PHASE_PAUSE_REQUESTED = "PAUSE_REQUESTED"
PHASE_PAUSED = "PAUSED"

# 最近一次外部请求距今小于这个秒数，就算 Agent 在活跃操作。
ACTIVE_WINDOW = 3.0

STATE: dict[str, Any] = {
    "pause_requested": False,
    "pause_requested_at": None,
    "paused_at": None,
    "resumed_at": None,
    "inflight": 0,
    "inflight_ops": [],
    "writes_applied": 0,
    "writes_rejected": 0,
    "last_write": None,
    "last_agent_object": None,
    "last_activity_at": 0.0,
    "clients": 0,
    "frames_sent": 0,
}


def reset() -> None:
    STATE.update(
        {
            "pause_requested": False,
            "pause_requested_at": None,
            "paused_at": None,
            "resumed_at": None,
            "inflight": 0,
            "inflight_ops": [],
            "writes_applied": 0,
            "writes_rejected": 0,
            "last_write": None,
            "last_agent_object": None,
            "last_activity_at": 0.0,
            "clients": 0,
            "frames_sent": 0,
        }
    )


def mark_activity() -> None:
    STATE["last_activity_at"] = time.time()


def set_last_agent_object(name: str | None) -> None:
    STATE["last_agent_object"] = name


# ---- 相位 ---------------------------------------------------------------
def phase() -> str:
    if STATE["pause_requested"]:
        return PHASE_PAUSED if int(STATE["inflight"]) == 0 else PHASE_PAUSE_REQUESTED
    if time.time() - float(STATE["last_activity_at"]) < ACTIVE_WINDOW:
        return PHASE_RUNNING
    return PHASE_IDLE


def status() -> str:
    """兼容阶段 1 的字段名。"""
    return phase()


# ---- 暂停 / 恢复（恢复只给 UI 用）----------------------------------------
def request_pause(source: str = "user") -> dict:
    if not STATE["pause_requested"]:
        STATE["pause_requested"] = True
        STATE["pause_requested_at"] = time.time()
        STATE["resumed_at"] = None
        if int(STATE["inflight"]) == 0:
            STATE["paused_at"] = STATE["pause_requested_at"]
    return snapshot()


def resume(source: str = "user") -> dict:
    """只由 Blender 侧边栏调用。Agent 侧没有任何协议能走到这里。"""
    STATE["pause_requested"] = False
    STATE["paused_at"] = None
    STATE["resumed_at"] = time.time()
    return snapshot()


# ---- 写操作记账 ---------------------------------------------------------
def begin_inflight(op: str) -> None:
    STATE["inflight"] = int(STATE["inflight"]) + 1
    STATE["inflight_ops"] = list(STATE["inflight_ops"]) + [op]


def end_inflight(op: str, outcome: dict) -> None:
    STATE["inflight"] = max(0, int(STATE["inflight"]) - 1)
    ops = list(STATE["inflight_ops"])
    if op in ops:
        ops.remove(op)
    STATE["inflight_ops"] = ops
    if outcome.get("ok"):
        STATE["writes_applied"] = int(STATE["writes_applied"]) + 1
    record = {"op": op, "finished_at": time.time()}
    record.update(outcome)
    STATE["last_write"] = record
    if STATE["pause_requested"] and int(STATE["inflight"]) == 0 and STATE["paused_at"] is None:
        # 最后一次写操作刚跑完，现在才是干净的停点
        STATE["paused_at"] = time.time()


def note_rejected(op: str) -> None:
    STATE["writes_rejected"] = int(STATE["writes_rejected"]) + 1
    STATE["last_write"] = {
        "op": op,
        "ok": False,
        "code": "AI_PAUSED",
        "applied": False,
        "rejected": True,
        "finished_at": time.time(),
    }


# ---- 快照 ---------------------------------------------------------------
def snapshot() -> dict:
    current = phase()
    return {
        "phase": current,
        "status": current,
        "pause_requested": bool(STATE["pause_requested"]),
        "paused": current == PHASE_PAUSED,
        "pause_requested_at": STATE["pause_requested_at"],
        "paused_at": STATE["paused_at"],
        "resumed_at": STATE["resumed_at"],
        "inflight": int(STATE["inflight"]),
        "inflight_ops": list(STATE["inflight_ops"]),
        "writes_applied": int(STATE["writes_applied"]),
        "writes_rejected": int(STATE["writes_rejected"]),
        "last_write": STATE["last_write"],
        "last_agent_object": STATE["last_agent_object"],
        "clients": int(STATE["clients"]),
        "frames_sent": int(STATE["frames_sent"]),
    }
