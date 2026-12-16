"""与 Blender 端桥接服务通信的异步客户端。

一行一条 JSON；请求带自增 id，响应按 id 配对；帧是服务端主动推的 event。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Awaitable, Callable

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765


class BridgeUnavailable(RuntimeError):
    """连不上 Blender 端（多半是插件没启动或端口不对）。"""


class BridgeCallError(RuntimeError):
    """Blender 端返回了结构化错误。"""

    def __init__(self, code: str, message: str, payload: dict | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.payload = payload or {}


FrameCallback = Callable[[dict], None]
EventCallback = Callable[[dict], Awaitable[None] | None]


class BridgeClient:
    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        connect_timeout: float = 3.0,
        request_timeout: float = 30.0,
    ) -> None:
        self.host = host
        self.port = port
        self.connect_timeout = connect_timeout
        self.request_timeout = request_timeout
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._next_id = 0
        self._lock = asyncio.Lock()
        self._frame_callback: FrameCallback | None = None
        self.server_info: dict[str, Any] = {}
        self.last_frame: dict | None = None
        self.frame_count = 0
        self.connected = False
        self._subscribed = False

    # ---- 生命周期 -------------------------------------------------------
    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"

    async def connect(self) -> None:
        async with self._lock:
            if self.connected:
                return
            try:
                # limit 必须放大：一帧 JPEG 经 base64 后单行可达数百 KB，
                # StreamReader 默认 64 KiB 上限会让 readline() 直接抛错，读循环静默死掉。
                self._reader, self._writer = await asyncio.wait_for(
                    asyncio.open_connection(self.host, self.port, limit=16 * 1024 * 1024),
                    timeout=self.connect_timeout,
                )
            except (OSError, asyncio.TimeoutError) as exc:
                raise BridgeUnavailable(
                    f"连不上 Blender 桥接服务 {self.address}：{exc}。"
                    "确认 Blender 已打开、侧边栏 MCP Bridge 面板里点了「启动桥接」。"
                ) from exc
            self.connected = True
            self._reader_task = asyncio.create_task(self._read_loop())

    async def close(self) -> None:
        self.connected = False
        if self._reader_task is not None:
            self._reader_task.cancel()
            self._reader_task = None
        if self._writer is not None:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except (OSError, RuntimeError):
                pass
            self._writer = None
        self._fail_pending(BridgeUnavailable("连接已关闭"))

    def _fail_pending(self, exc: BaseException) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(exc)
        self._pending.clear()

    async def _read_loop(self) -> None:
        assert self._reader is not None
        try:
            while True:
                line = await self._reader.readline()
                if not line:
                    break
                try:
                    message = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    continue
                if "event" in message:
                    self._handle_event(message)
                    continue
                request_id = message.get("id")
                future = self._pending.pop(request_id, None)
                if future is None or future.done():
                    continue
                if message.get("ok"):
                    future.set_result(message.get("result"))
                else:
                    error = message.get("error") or {}
                    future.set_exception(
                        BridgeCallError(
                            error.get("code", "UNKNOWN"),
                            error.get("message", "未提供错误信息"),
                            error,
                        )
                    )
        except asyncio.CancelledError:
            raise
        except (OSError, ConnectionResetError) as exc:
            self._fail_pending(BridgeUnavailable(f"连接中断：{exc}"))
        finally:
            self.connected = False
            self._fail_pending(BridgeUnavailable("Blender 端连接已断开"))

    def _handle_event(self, message: dict) -> None:
        kind = message.get("event")
        if kind == "hello":
            self.server_info = message
            return
        if kind == "frame":
            self.last_frame = message.get("data")
            self.frame_count += 1
            if self._frame_callback is not None:
                try:
                    self._frame_callback(message)
                except Exception:  # noqa: BLE001 - 回调异常不能拖垮读循环
                    pass
            return

    # ---- 请求 -----------------------------------------------------------
    async def request(self, op: str, params: dict | None = None, timeout: float | None = None) -> Any:
        """timeout 传 0（或负数）表示一直等到有结果，用于不可放弃的写操作。"""
        if not self.connected:
            await self.connect()
        assert self._writer is not None
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        payload = json.dumps(
            {"id": request_id, "op": op, "params": params or {}}, ensure_ascii=False
        )
        self._writer.write(payload.encode("utf-8") + b"\n")
        try:
            await self._writer.drain()
        except (OSError, ConnectionResetError) as exc:
            self._pending.pop(request_id, None)
            self.connected = False
            raise BridgeUnavailable(f"写入失败：{exc}") from exc
        effective = self.request_timeout if timeout is None else float(timeout)
        if effective <= 0:
            return await future
        try:
            return await asyncio.wait_for(future, timeout=effective)
        except asyncio.TimeoutError as exc:
            self._pending.pop(request_id, None)
            raise BridgeUnavailable(f"{op} 超时（{effective} 秒）") from exc

    # ---- 订阅 -----------------------------------------------------------
    def set_frame_callback(self, callback: FrameCallback | None) -> None:
        self._frame_callback = callback

    async def subscribe(self, fps: float = 5.0, width: int = 640, height: int = 480) -> dict:
        result = await self.request(
            "subscribe", {"fps": fps, "width": width, "height": height}, timeout=10
        )
        self._subscribed = True
        return result or {}

    async def unsubscribe(self) -> None:
        if not self.connected:
            self._subscribed = False
            return
        try:
            await self.request("unsubscribe", {}, timeout=5)
        except (BridgeUnavailable, BridgeCallError):
            pass
        self._subscribed = False

    @property
    def subscribed(self) -> bool:
        return self._subscribed
