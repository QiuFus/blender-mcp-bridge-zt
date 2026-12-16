"""插件运行时：单例持有调度器与桥接服务，UI 与操作符都从这里取。"""

from __future__ import annotations

from . import state
from .bridge_server import BridgeServer
from .dispatcher import MainThreadDispatcher

_dispatcher: MainThreadDispatcher | None = None
_server: BridgeServer | None = None


def dispatcher() -> MainThreadDispatcher:
    global _dispatcher
    if _dispatcher is None:
        _dispatcher = MainThreadDispatcher()
    return _dispatcher


def start(port: int = 8765) -> tuple[bool, str]:
    global _server
    if _server is not None and _server.running:
        return True, f"已在 127.0.0.1:{_server.port} 运行"
    dispatcher().ensure_timer()
    server = BridgeServer(dispatcher(), port=port)
    try:
        server.start()
    except OSError as exc:
        return False, f"端口 {port} 绑定失败：{exc}"
    except RuntimeError as exc:
        return False, f"启动失败：{exc}"
    _server = server
    return True, f"已启动：127.0.0.1:{port}"


def stop() -> str:
    global _server
    if _server is None:
        return "桥接未在运行"
    port = _server.port
    _server.stop()
    _server = None
    return f"已停止：127.0.0.1:{port}"


def pump() -> int:
    """主线程手动推进一次队列（测试或没有事件循环时用）。"""
    return dispatcher().process()


def status() -> dict:
    server = _server
    info = {
        "running": bool(server is not None and server.running),
        "port": server.port if server is not None else None,
        "clients": server.clients if server is not None else 0,
        "pause": state.snapshot(),
    }
    return info


def shutdown() -> None:
    global _dispatcher
    stop()
    if _dispatcher is not None:
        _dispatcher.remove_timer()
        _dispatcher = None
    state.reset()
