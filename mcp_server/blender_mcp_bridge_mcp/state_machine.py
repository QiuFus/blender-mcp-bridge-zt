"""暂停状态机（MCP Server 侧）。

约定（阶段 2 落地）：
  一次工具调用 = 一个原子操作。暂停只在两次调用之间生效，
  正在执行的那次一定跑完，随后返回 PAUSED。
"""

from __future__ import annotations

import time
from enum import Enum


class Phase(str, Enum):
    IDLE = "IDLE"
    RUNNING = "RUNNING"
    PAUSE_REQUESTED = "PAUSE_REQUESTED"
    PAUSED = "PAUSED"


class ToolGateError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class PauseGate:
    """把 Blender 端上报的暂停事实映射成本进程的相位。"""

    def __init__(self) -> None:
        self.phase = Phase.IDLE
        self.paused_at: float | None = None
        self.requires_scene_sync = False
        self._last_addon_status: str | None = None

    def observe(self, addon_payload: dict) -> Phase:
        incoming = str(addon_payload.get("status") or "IDLE")
        previous = self.phase
        if incoming == "PAUSED":
            self.phase = Phase.PAUSED
            if self.paused_at is None:
                self.paused_at = time.time()
        elif incoming == "PAUSE_REQUESTED":
            self.phase = Phase.PAUSE_REQUESTED
        elif incoming == "RUNNING":
            self.phase = Phase.RUNNING
        else:
            self.phase = Phase.IDLE
        if previous is Phase.PAUSED and self.phase is Phase.RUNNING:
            # 用户刚在 Blender 端恢复：下个写操作前必须先重新同步场景
            self.requires_scene_sync = True
            self.paused_at = None
        self._last_addon_status = incoming
        return self.phase

    def clear_sync_requirement(self) -> None:
        self.requires_scene_sync = False

    def before_write(self) -> None:
        if self.phase in (Phase.PAUSED, Phase.PAUSE_REQUESTED):
            raise ToolGateError("AI_PAUSED", "用户已请求暂停，写操作被拒绝；恢复后再继续")
        if self.requires_scene_sync:
            raise ToolGateError("NEED_SCENE_SYNC", "恢复后必须先调用 scene_sync 重新读取场景")

    def describe(self) -> dict:
        return {
            "phase": self.phase.value,
            "paused_at": self.paused_at,
            "requires_scene_sync": self.requires_scene_sync,
        }
