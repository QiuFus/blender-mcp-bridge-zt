"""插件侧共享状态。

暂停状态机的主体在 MCP Server 侧（一次工具调用 = 一个原子操作），
插件这里只维护最小事实：是否收到暂停请求、当前是否已暂停、谁最后被改过。
"""

from __future__ import annotations

import time
from typing import Any

STATUS_IDLE = "IDLE"
STATUS_RUNNING = "RUNNING"
STATUS_PAUSE_REQUESTED = "PAUSE_REQUESTED"
STATUS_PAUSED = "PAUSED"

# 最近一次外部请求距今小于这个秒数，就算 Agent 在活跃操作。
ACTIVE_WINDOW = 3.0

STATE: dict[str, Any] = {
    "pause_requested": False,
    "paused": False,
    "paused_at": None,
    "resumed_at": None,
    "last_agent_object": None,
    "last_activity_at": 0.0,
    "clients": 0,
    "frames_sent": 0,
}


def reset() -> None:
    STATE.update(
        {
            "pause_requested": False,
            "paused": False,
            "paused_at": None,
            "resumed_at": None,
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


def status() -> str:
    if STATE["paused"]:
        return STATUS_PAUSED
    if STATE["pause_requested"]:
        return STATUS_PAUSE_REQUESTED
    if time.time() - float(STATE["last_activity_at"]) < ACTIVE_WINDOW:
        return STATUS_RUNNING
    return STATUS_IDLE


def snapshot() -> dict:
    return {
        "status": status(),
        "pause_requested": bool(STATE["pause_requested"]),
        "paused": bool(STATE["paused"]),
        "paused_at": STATE["paused_at"],
        "resumed_at": STATE["resumed_at"],
        "last_agent_object": STATE["last_agent_object"],
        "clients": int(STATE["clients"]),
        "frames_sent": int(STATE["frames_sent"]),
    }
