"""后台线程里的 asyncio TCP 服务端。

请求 → 主线程队列 → 结果回写；订阅帧用同一连接推 event 消息。
"""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from typing import Any

from . import ops, protocol, state
from .dispatcher import MainThreadDispatcher


class BridgeServer:
    def __init__(
        self,
        dispatcher: MainThreadDispatcher,
        host: str = "127.0.0.1",
        port: int = 8765,
        version: str = ops.ADDON_VERSION,
    ) -> None:
        self._dispatcher = dispatcher
        self._host = host
        self._port = port
        self._version = version
        self._sock: socket.socket | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._server: asyncio.AbstractServer | None = None
        self._start_error: BaseException | None = None

    # ---- 生命周期 -------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def port(self) -> int:
        return self._port

    @property
    def clients(self) -> int:
        return int(state.STATE["clients"])

    def start(self) -> None:
        if self.running:
            raise RuntimeError("桥接服务已在运行")
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((self._host, self._port))
            sock.listen(8)
            sock.setblocking(False)
        except OSError:
            sock.close()
            raise
        self._sock = sock

        ready = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="blmcp-bridge", args=(ready,), daemon=True
        )
        self._thread.start()
        if not ready.wait(timeout=5):
            self.stop()
            raise RuntimeError("桥接线程 5 秒内没有就绪")
        if self._start_error is not None:
            error = self._start_error
            self.stop()
            raise RuntimeError(f"桥接线程启动失败：{error}")

    def stop(self) -> None:
        loop, thread = self._loop, self._thread
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        if thread is not None:
            thread.join(timeout=3)
        self._thread = None
        self._loop = None
        self._server = None
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        state.STATE["clients"] = 0

    # ---- 线程内部 -------------------------------------------------------
    def _run(self, ready: threading.Event) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            self._server = loop.run_until_complete(
                asyncio.start_server(self._handle_client, sock=self._sock)
            )
        except BaseException as exc:  # noqa: BLE001 - 交回给 start()
            self._start_error = exc
            ready.set()
            loop.close()
            return
        ready.set()
        try:
            loop.run_forever()
        finally:
            try:
                if self._server is not None:
                    self._server.close()
                    loop.run_until_complete(self._server.wait_closed())
            except (RuntimeError, asyncio.CancelledError):
                pass
            loop.close()

    # ---- 连接处理 -------------------------------------------------------
    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        state.STATE["clients"] = int(state.STATE["clients"]) + 1
        stream_task: asyncio.Task | None = None
        try:
            await self._send(
                writer,
                {
                    "event": "hello",
                    "addon": "blender_mcp_bridge",
                    "version": self._version,
                    "protocol": protocol.PROTOCOL_VERSION,
                },
            )
            while True:
                line = await reader.readline()
                if not line:
                    break
                if len(line) > protocol.MAX_LINE:
                    await self._send_error(writer, None, protocol.BridgeError("TOO_LARGE", "单条消息过大"))
                    break
                state.mark_activity()
                try:
                    request = protocol.loads(line)
                except protocol.BridgeError as exc:
                    await self._send_error(writer, None, exc)
                    continue

                op = request.get("op")
                request_id = request.get("id")
                params = request.get("params") or {}
                if not isinstance(params, dict):
                    await self._send_error(
                        writer, request_id, protocol.BridgeError("BAD_REQUEST", "params 必须是对象")
                    )
                    continue

                if op == protocol.OP_SUBSCRIBE:
                    if stream_task is not None:
                        stream_task.cancel()
                    stream_task = asyncio.create_task(self._stream_frames(writer, params))
                    await self._send(writer, {"id": request_id, "ok": True, "result": {"subscribed": True}})
                    continue
                if op == protocol.OP_UNSUBSCRIBE:
                    if stream_task is not None:
                        stream_task.cancel()
                        stream_task = None
                    await self._send(writer, {"id": request_id, "ok": True, "result": {"subscribed": False}})
                    continue

                if op in protocol.SERVER_THREAD_OPS:
                    # 暂停请求与相位查询只碰插件自己的状态，不进主线程队列：
                    # 否则用户点了暂停，还要排在正在跑的写操作后面才生效。
                    try:
                        result = self._server_thread_op(op, params)
                        await self._send(writer, {"id": request_id, "ok": True, "result": result})
                    except protocol.BridgeError as exc:
                        await self._send_error(writer, request_id, exc)
                    continue

                try:
                    result = await self._dispatch(op, params)
                    await self._send(writer, {"id": request_id, "ok": True, "result": result})
                except protocol.BridgeError as exc:
                    await self._send_error(writer, request_id, exc)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 兜底成结构化错误
                    await self._send_error(
                        writer,
                        request_id,
                        protocol.BridgeError("INTERNAL", f"{type(exc).__name__}: {exc}"),
                    )
        except (ConnectionResetError, asyncio.IncompleteReadError):
            pass
        finally:
            if stream_task is not None:
                stream_task.cancel()
            state.STATE["clients"] = max(0, int(state.STATE["clients"]) - 1)
            try:
                writer.close()
                await writer.wait_closed()
            except (ConnectionResetError, RuntimeError):
                pass

    def _server_thread_op(self, op: str, params: dict) -> Any:
        if op == protocol.OP_REQUEST_PAUSE:
            return state.request_pause()
        if op == protocol.OP_GET_PAUSE_STATE:
            payload = state.snapshot()
            payload["addon_version"] = self._version
            return payload
        raise protocol.BridgeError("UNKNOWN_OP", f"未知操作：{op}")

    async def _dispatch(self, op: str, params: dict) -> Any:
        handler = ops.OPS.get(op)
        if handler is None:
            raise protocol.BridgeError("UNKNOWN_OP", f"未知操作：{op}")

        if op not in protocol.WRITE_OPS:
            timeout = float(params.get("timeout") or 30.0)
            future = self._dispatcher.submit(lambda: handler(params))
            try:
                return await asyncio.wait_for(asyncio.wrap_future(future), timeout=timeout)
            except asyncio.TimeoutError as exc:
                raise protocol.BridgeError("TIMEOUT", f"{op} 在 {timeout} 秒内没有完成") from exc

        # 写操作：暂停期间不接新的
        if state.STATE["pause_requested"]:
            state.note_rejected(op)
            raise protocol.BridgeError(
                "AI_PAUSED",
                "用户已请求暂停：暂停期间不接受写操作，恢复（需人工在 Blender 里操作）后重试",
            )
        state.begin_inflight(op)
        outcome: dict[str, Any] = {"ok": False, "code": "INTERNAL", "message": "未执行"}
        try:
            # 写操作**不设超时**：一旦超时放弃，服务端这边可能还在跑，
            # 调用方就会拿到「以为没做，其实做了」的假象。宁可一直等到结果。
            future = self._dispatcher.submit(lambda: self._run_write(handler, op, params))
            result = await asyncio.wrap_future(future)
            outcome = {"ok": True, "applied": True}
            return result
        except protocol.BridgeError as exc:
            outcome = {"ok": False, "code": exc.code, "message": exc.message}
            outcome.update(exc.extra)
            raise
        except Exception as exc:  # noqa: BLE001 - 兜底成结构化错误
            outcome = {"ok": False, "code": "INTERNAL", "message": f"{type(exc).__name__}: {exc}"}
            raise
        finally:
            state.end_inflight(op, outcome)

    def _run_write(self, handler, op: str, params: dict) -> Any:
        """写操作在主线程执行。

        这里**不再**检查暂停：本次调用已经被服务线程接受了，按约定它必须跑完 ——
        「已进入的调用跑完再停」比「尽快停」更重要，中途掐掉才会留下半截场景。
        """
        return handler(params)

    async def _stream_frames(self, writer: asyncio.StreamWriter, params: dict) -> None:
        fps = min(15.0, max(0.2, float(params.get("fps") or 5.0)))
        width = min(1920, max(64, int(params.get("width") or 640)))
        height = min(1920, max(64, int(params.get("height") or 480)))
        interval = 1.0 / fps
        sequence = 0
        while True:
            started = time.perf_counter()
            try:
                frame = await self._dispatch(
                    protocol.OP_SNAPSHOT, {"width": width, "height": height, "timeout": 20}
                )
            except protocol.BridgeError as exc:
                await self._send(writer, {"event": "frame_error", "error": exc.to_payload()})
                await asyncio.sleep(1.0)
                continue
            except asyncio.CancelledError:
                raise
            sequence += 1
            state.STATE["frames_sent"] = int(state.STATE["frames_sent"]) + 1
            await self._send(
                writer,
                {
                    "event": "frame",
                    "seq": sequence,
                    "data": frame,
                    "pause": state.snapshot(),
                },
            )
            await asyncio.sleep(max(0.0, interval - (time.perf_counter() - started)))

    # ---- 写回 -----------------------------------------------------------
    async def _send(self, writer: asyncio.StreamWriter, payload: dict) -> None:
        writer.write(protocol.dumps(payload) + b"\n")
        await writer.drain()

    async def _send_error(self, writer: asyncio.StreamWriter, request_id: Any, exc: protocol.BridgeError) -> None:
        await self._send(writer, {"id": request_id, "ok": False, "error": exc.to_payload()})
