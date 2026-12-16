"""把后台线程的请求搬到 Blender 主线程执行。

bpy 只能在主线程碰，所以网络线程统一把可调用对象塞进队列，
由 bpy.app.timers 的回调（或测试里的手动 pump）在主线程取出来跑。
"""

from __future__ import annotations

import queue
import time
from concurrent.futures import Future
from typing import Any, Callable

import bpy

# 每次 tick 最多占用主线程的时间预算（秒），超了就留到下一拍，避免卡视口。
TICK_BUDGET = 0.008
TICK_INTERVAL = 0.02


class MainThreadDispatcher:
    def __init__(self) -> None:
        self._queue: "queue.Queue[tuple[Callable[[], Any], Future]]" = queue.Queue()
        self._timer_interval = TICK_INTERVAL

    def submit(self, fn: Callable[[], Any]) -> Future:
        future: Future = Future()
        self._queue.put((fn, future))
        return future

    def process(self) -> int:
        """在主线程里跑掉队列中的任务，返回处理个数。"""
        handled = 0
        deadline = time.perf_counter() + TICK_BUDGET
        while True:
            try:
                fn, future = self._queue.get_nowait()
            except queue.Empty:
                break
            if not future.set_running_or_notify_cancel():
                continue
            try:
                future.set_result(fn())
            except BaseException as exc:  # noqa: BLE001 - 原样抛给调用方
                future.set_exception(exc)
            handled += 1
            if time.perf_counter() >= deadline:
                break
        return handled

    def pending(self) -> int:
        return self._queue.qsize()

    def ensure_timer(self) -> None:
        if not bpy.app.timers.is_registered(self._tick):
            bpy.app.timers.register(self._tick, first_interval=TICK_INTERVAL, persistent=True)

    def remove_timer(self) -> None:
        if bpy.app.timers.is_registered(self._tick):
            bpy.app.timers.unregister(self._tick)

    def _tick(self) -> float:
        self.process()
        return TICK_INTERVAL
