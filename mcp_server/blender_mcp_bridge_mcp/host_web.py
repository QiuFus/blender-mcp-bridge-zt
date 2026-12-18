"""最小宿主：本地 HTTP + SSE，把视口帧推给浏览器页面。

只用标准库，跑在独立线程里；帧从 MCP Server 的 asyncio 循环过来，
通过线程安全的队列分发给每个 SSE 连接。
"""

from __future__ import annotations

import json
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .inbox import Inbox

HOST_DIR = Path(__file__).with_name("host")


class _StrictHTTPServer(ThreadingHTTPServer):
    """Windows 上 `SO_REUSEADDR` 允许两个进程绑同一端口，会把「端口被占」伪装成绑定成功。

    关掉它才能真的发现端口冲突 —— 这正是多实例并存时最容易踩的一脚。
    """

    allow_reuse_address = False


class HostWeb:
    def __init__(self, port: int = 8766) -> None:
        self.port = port
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._clients: list[queue.Queue] = []
        self._lock = threading.Lock()
        self._loop = None
        self._wanted_stream = False
        self.last_frame: dict | None = None
        self.last_frame_at: float = 0.0
        self.frames_published = 0
        # 收件箱落盘：进程重启后未读还在（否则用户以为发了，其实没了）
        self.inbox = Inbox()
        # server 每次工具调用会往这里写可观测字段（last_call_at / calls_since_pending / seen_at），
        # /state 直接摊开给页面看。
        # 初值必须给出来：模型一次工具都没调时，缺键会让 /state 的形状随"调没调过工具"改变，
        # 「数字必须是事实」这条在这个时刻就做不到（页面用 `|| 0` 兜住了，但那是掩盖）。
        self.extra_state: dict = {
            "last_call_at": 0.0,
            "calls_since_pending": 0,
            "seen_at": 0.0,
        }
        # 最近一次「Agent 取走指令」的时间戳：页面靠它显示「已被 Agent 读取 HH:MM:SS」
        self.last_taken_at: float = 0.0
        self.on_stream_wanted = None  # 由 server 注入：回调 (bool) -> None
        # 端口起不来时（多实例并存最常见）把原因留在对象上，让 bridge_status 能报出来，
        # 而不是只在 stderr 打一行、用户和模型都看不到。
        self.start_error: str | None = None

    # ---- 生命周期 -------------------------------------------------------
    def start(self, loop) -> None:
        self._loop = loop
        handler = _build_handler(self)
        try:
            self._server = _StrictHTTPServer(("127.0.0.1", self.port), handler)
        except OSError as exc:
            self.start_error = (
                f"宿主页面端口 {self.port} 绑定失败：{exc}。"
                f"另一个实例大概已经占着它 —— 换一个 --web-port，或者用 --no-web 只留 MCP 通道"
            )
            raise
        self.start_error = None
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, name="blmcp-host", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None

    @property
    def running(self) -> bool:
        return self._server is not None

    @property
    def clients(self) -> int:
        with self._lock:
            return len(self._clients)

    # ---- 帧分发 ---------------------------------------------------------
    def attach(self) -> queue.Queue:
        client_queue: queue.Queue = queue.Queue(maxsize=2)
        with self._lock:
            self._clients.append(client_queue)
            first = len(self._clients) == 1
        if first:
            self._notify(True)
        return client_queue

    def detach(self, client_queue: queue.Queue) -> None:
        with self._lock:
            if client_queue in self._clients:
                self._clients.remove(client_queue)
            empty = not self._clients
        if empty:
            self._notify(False)

    def publish_frame(self, message: dict) -> None:
        self.last_frame = message.get("data") or self.last_frame
        self.last_frame_at = time.time()
        self.frames_published += 1
        payload = {
            "type": "frame",
            "seq": message.get("seq"),
            "pause": message.get("pause") or {},
            "frame": message.get("data") or {},
        }
        self._broadcast(payload)

    def publish_state(self, payload: dict) -> None:
        self._broadcast({"type": "state", **payload})

    def _broadcast(self, payload: dict) -> None:
        with self._lock:
            targets = list(self._clients)
        for client_queue in targets:
            try:
                client_queue.put_nowait(payload)
            except queue.Full:
                pass  # 页面跟不上就丢帧，预览不该反压 Blender

    def _notify(self, wanted: bool) -> None:
        if self._loop is None or self.on_stream_wanted is None:
            return
        try:
            import asyncio

            asyncio.run_coroutine_threadsafe(self.on_stream_wanted(wanted), self._loop)
        except (RuntimeError, AttributeError):
            pass

    # ---- 人工补充指令 ---------------------------------------------------
    def push_instruction(self, text: str) -> dict:
        item = self.inbox.push(text, source="host")
        self._broadcast(
            {"type": "say", "text": text, "at": item["at"], "pending": self.pending_count}
        )
        return item

    @property
    def pending_count(self) -> int:
        return len(self.inbox.peek())

    def peek_inbox(self) -> list[dict]:
        """只读快照，不取走 —— 写操作硬闸与工具返回的 piggyback 都用它。"""
        return self.inbox.peek()

    def mark_seen(self, ids: list[int] | None = None) -> float:
        return self.inbox.mark_seen(ids)

    def drain_inbox(self) -> list[dict]:
        items = self.inbox.drain()
        if items:
            self.last_taken_at = time.time()
            # 页面据此把「未读 N」清零并显示「已被 Agent 读取 HH:MM:SS」
            self._broadcast(
                {"type": "instructions_taken", "count": len(items), "at": self.last_taken_at}
            )
        return items


def _build_handler(app: HostWeb):
    index_path = HOST_DIR / "index.html"

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # 静音默认访问日志
            pass

        def _send_json(self, payload: dict, status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler 约定
            path = self.path.split("?")[0]
            if path in ("/", "/index.html"):
                try:
                    body = index_path.read_bytes()
                except OSError:
                    self._send_json({"error": "index.html 缺失"}, status=500)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/state":
                inbox_stats = app.inbox.stats()
                self._send_json(
                    {
                        "frames_published": app.frames_published,
                        "clients": app.clients,
                        "last_frame_at": app.last_frame_at,
                        "running": app.running,
                        "port": app.port,
                        # 「送到没送到」在地面上要说得清：页面靠这几个字段显示
                        # 未读 / 已送出 / 已读取 三态
                        "pending_instructions": inbox_stats["pending"],
                        "pending_since": inbox_stats["pending_since"],
                        "seen_at": inbox_stats["seen_at"],
                        "last_taken_at": app.last_taken_at,
                        **app.extra_state,
                    }
                )
                return
            if path == "/events":
                self._serve_events()
                return
            self._send_json({"error": "not found"}, status=404)

        def do_POST(self):  # noqa: N802
            path = self.path.split("?")[0]
            if path != "/say":
                self._send_json({"error": "not found"}, status=404)
                return
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8") or "{}")
            except (UnicodeDecodeError, ValueError):
                self._send_json({"error": "body 必须是 JSON"}, status=400)
                return
            text = str(payload.get("text") or "").strip()
            if not text:
                self._send_json({"error": "text 为空"}, status=400)
                return
            app.push_instruction(text)
            self._send_json({"ok": True})

        def _serve_events(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            client_queue = app.attach()
            try:
                while True:
                    try:
                        payload = client_queue.get(timeout=10)
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        continue
                    if payload.get("type") == "frame":
                        frame = payload.get("frame") or {}
                        # 结构与 publish_frame 保持一致：帧字段嵌在 "frame" 里。
                        # 曾经把 image 平铺到顶层，页面读 payload.frame.image 取不到，
                        # 于是任何浏览器打开宿主页面都永远停在「还没有帧」。
                        slim = {
                            "type": "frame",
                            "seq": payload.get("seq"),
                            "pause": payload.get("pause"),
                            "frame": {
                                "format": frame.get("format"),
                                "width": frame.get("width"),
                                "height": frame.get("height"),
                                "capture_ms": frame.get("capture_ms"),
                                "bytes": frame.get("bytes"),
                                "image": frame.get("image"),
                            },
                        }
                        payload = slim
                    self.wfile.write(b"data: " + json.dumps(payload).encode("utf-8") + b"\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                app.detach(client_queue)

    return Handler
