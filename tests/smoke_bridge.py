"""在 Blender 里跑的冒烟测试：只读链路通不通。

用法（由 check.ps1 调用）：
    blender -b --factory-startup --python tests/smoke_bridge.py

成功时标准输出包含 SMOKE OK，失败包含 SMOKE FAIL。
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
sys.path.insert(0, str(REPO_ROOT))

import bpy  # noqa: E402

import blender_mcp_bridge as addon  # noqa: E402

PORT = 8791
RESULT: dict = {"failures": [], "checks": []}


def record(name: str, ok: bool, detail: str = "") -> None:
    RESULT["checks"].append({"name": name, "ok": ok, "detail": detail})
    if not ok:
        RESULT["failures"].append(f"{name}: {detail}")


def client_worker():
    sock = socket.create_connection(("127.0.0.1", PORT), timeout=10)
    stream = sock.makefile("rwb")
    counter = {"id": 0}

    def call(op, params=None):
        counter["id"] += 1
        request_id = counter["id"]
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

    try:
        hello = call("hello")
        record("hello", hello.get("ok") and hello["result"]["addon"] == "blender_mcp_bridge",
               json.dumps(hello.get("result"))[:160])

        scene = call("get_scene_state")
        state = scene.get("result") or {}
        record("get_scene_state", scene.get("ok") and "object_count" in state,
               f"objects={state.get('object_count')} engine={state.get('engine')}")

        objects = call("list_objects", {"limit": 50})
        names = [item["name"] for item in (objects.get("result") or {}).get("objects", [])]
        record("list_objects", objects.get("ok") and "Cube" in names, f"names={names[:6]}")

        cube = call("get_object", {"name": "Cube"})
        cube_result = cube.get("result") or {}
        record("get_object", cube.get("ok") and cube_result.get("type") == "MESH",
               f"verts={(cube_result.get('mesh') or {}).get('vertices')}")

        missing = call("get_object", {"name": "不存在的对象"})
        record("get_object_not_found",
               missing.get("ok") is False and missing["error"]["code"] == "NOT_FOUND",
               json.dumps(missing.get("error"), ensure_ascii=False)[:120])

        unknown = call("nope_not_an_op")
        record("unknown_op", unknown.get("ok") is False and unknown["error"]["code"] == "UNKNOWN_OP",
               json.dumps(unknown.get("error"), ensure_ascii=False)[:120])

        pause = call("get_pause_state")
        pause_result = pause.get("result") or {}
        record("get_pause_state", pause.get("ok") and pause_result.get("status") == "RUNNING",
               f"status={pause_result.get('status')}")

        snapshot = call("snapshot", {"width": 320, "height": 240})
        # 后台模式（-b）没有 3D 视口，期望拿到结构化错误而不是崩溃
        record("snapshot_background_error",
               snapshot.get("ok") is False and snapshot["error"]["code"] == "NO_VIEWPORT",
               json.dumps(snapshot.get("error"), ensure_ascii=False)[:140])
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
    record("register", True, f"v{addon.ADDON_VERSION}")

    ok, message = addon.start_server(PORT)
    record("start_server", ok, message)
    if not ok:
        print("SMOKE FAIL")
        print(json.dumps(RESULT, ensure_ascii=False, indent=2))
        return 1

    worker = threading.Thread(target=client_worker, daemon=True)
    worker.start()
    deadline = time.time() + 40
    while worker.is_alive() and time.time() < deadline:
        addon.pump()
        time.sleep(0.004)

    if worker.is_alive():
        record("client_worker", False, "40 秒内没有完成（主线程 pump 没喂上）")

    status = addon.server_status()
    record("server_running", status["running"], json.dumps(status, ensure_ascii=False)[:160])

    addon.stop_server()
    record("stop_server", not addon.server_status()["running"], "停止后仍在运行")

    print(json.dumps(RESULT, ensure_ascii=False, indent=2))
    if RESULT["failures"]:
        print("SMOKE FAIL")
        return 1
    print("SMOKE OK")
    return 0


if __name__ == "__main__":
    exit_code = 1
    try:
        exit_code = main()
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        print("SMOKE FAIL")
    finally:
        addon.unregister()
    sys.exit(exit_code)
