"""GUI 抓帧验证：必须用带窗口的 Blender 跑（-b 没有 3D 视口）。

    blender --factory-startup --python tests/gui_capture.py

会在桌面短暂打开一个 Blender 窗口，抓 3 帧后自动退出，
结果写到 tests/_gui_result.json，并打印 GUI OK / GUI FAIL。
"""

from __future__ import annotations

import json
import socket
import sys
import threading
import time
import traceback
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
RESULT_PATH = REPO_ROOT / "tests" / "_gui_result.json"
sys.path.insert(0, str(REPO_ROOT))

import bpy  # noqa: E402

import blender_mcp_bridge as addon  # noqa: E402

PORT = 8792
RESULT: dict = {"checks": [], "failures": []}


def record(name: str, ok: bool, detail: str = "") -> None:
    RESULT["checks"].append({"name": name, "ok": ok, "detail": detail})
    if not ok:
        RESULT["failures"].append(f"{name}: {detail}")


def call(stream, counter, op, params=None):
    counter[0] += 1
    request_id = counter[0]
    payload = {"id": request_id, "op": op, "params": params or {}}
    stream.write(json.dumps(payload).encode("utf-8") + b"\n")
    stream.flush()
    while True:
        line = stream.readline()
        if not line:
            raise RuntimeError("连接被关闭")
        message = json.loads(line.decode("utf-8"))
        if message.get("id") == request_id:
            return message


def client_worker():
    sock = socket.create_connection(("127.0.0.1", PORT), timeout=15)
    stream = sock.makefile("rwb")
    counter = [0]
    try:
        call(stream, counter, "hello")

        # 单帧：分辨率与耗时
        started = time.perf_counter()
        first = call(stream, counter, "snapshot", {"width": 640, "height": 480})
        wall_ms = (time.perf_counter() - started) * 1000
        if not first.get("ok"):
            record("snapshot", False, json.dumps(first.get("error"), ensure_ascii=False))
            return
        data = first["result"]
        record("snapshot", data["bytes"] > 1000 and data["format"] == "jpeg",
               f"bytes={data['bytes']} capture_ms={data['capture_ms']} wall_ms={round(wall_ms, 1)}")

        # 解码确认是有效 JPEG（SOI 标记）
        import base64

        raw = base64.b64decode(data["image"])
        record("snapshot_jpeg_magic", raw[:2] == b"\xff\xd8", f"head={raw[:4].hex()}")

        # 订阅 3 帧，看推流间隔
        stream.write(json.dumps({"id": 99, "op": "subscribe",
                                 "params": {"fps": 5, "width": 640, "height": 480}}).encode() + b"\n")
        stream.flush()
        frames = []
        deadline = time.time() + 20
        while len(frames) < 3 and time.time() < deadline:
            line = stream.readline()
            if not line:
                break
            message = json.loads(line.decode("utf-8"))
            if message.get("event") == "frame":
                frames.append((time.time(), message))
        if len(frames) >= 2:
            interval = (frames[-1][0] - frames[0][0]) / (len(frames) - 1)
            capture_costs = [(m.get("data") or {}).get("capture_ms") for _, m in frames]
            record("frame_stream", len(frames) >= 3,
                   f"frames={len(frames)} interval_ms={round(interval * 1000)} capture_ms={capture_costs}")
            timings = (frames[-1][1].get("data") or {}).get("timings")
            record("latency_budget", all((c or 0) < 500 for c in capture_costs),
                   f"timings={timings}")
        else:
            record("frame_stream", False, f"只收到 {len(frames)} 帧")

        # 尺寸不超过请求，且保持视口宽高比（只缩不放）
        if frames:
            size = frames[-1][1].get("data") or {}
            width, height = size.get("width") or 0, size.get("height") or 0
            record("frame_size", 0 < width <= 640 and 0 < height <= 480,
                   f"{width}x{height} requested=640x480")
    except Exception:  # noqa: BLE001
        record("client_worker", False, traceback.format_exc(limit=3))
    finally:
        try:
            stream.close()
            sock.close()
        except OSError:
            pass


def main() -> int:
    addon.register()
    ok, message = addon.start_server(PORT)
    record("start_server", ok, message)
    if not ok:
        return 1

    # 等窗口把视口画出来（脚本在事件循环之前跑，先让出几拍）
    settle_deadline = time.time() + 2.5
    while time.time() < settle_deadline:
        addon.pump()
        try:
            bpy.ops.wm.redraw_timer(type="DRAW_WIN_SWAP", iterations=1)
        except (RuntimeError, AttributeError):
            pass
        time.sleep(0.05)

    worker = threading.Thread(target=client_worker, daemon=True)
    worker.start()
    deadline = time.time() + 60
    while worker.is_alive() and time.time() < deadline:
        addon.pump()
        time.sleep(0.004)

    if worker.is_alive():
        record("client_worker", False, "60 秒未完成")

    addon.stop_server()
    addon.unregister()
    return 0 if not RESULT["failures"] else 1


if __name__ == "__main__":
    exit_code = 1
    try:
        exit_code = main()
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        RESULT["failures"].append("unhandled exception")
    RESULT_PATH.write_text(json.dumps(RESULT, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(RESULT, ensure_ascii=False, indent=2))
    print("GUI OK" if not RESULT["failures"] else "GUI FAIL")
    try:
        bpy.ops.wm.quit_blender()
    except Exception:  # noqa: BLE001
        pass
    sys.exit(exit_code)
