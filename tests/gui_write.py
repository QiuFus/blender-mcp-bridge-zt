"""GUI 写链路验证：必须用带窗口的 Blender 跑。

    blender --factory-startup --python tests/gui_write.py

和 smoke_bridge 的区别：这里**不手动 pump**，脚本立刻返回、让 Blender 自己的事件循环跑，
写操作靠 `bpy.app.timers` 真正被调度——这才是装到用户机器上的那条路径。

结果写到 tests/_gui_write_result.json，并打印 GUI WRITE OK / GUI WRITE FAIL。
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
RESULT_PATH = REPO_ROOT / "tests" / "_gui_write_result.json"
sys.path.insert(0, str(REPO_ROOT))

import bpy  # noqa: E402

import blender_mcp_bridge as addon  # noqa: E402

PORT = 8794
DEADLINE_SECONDS = 90.0
RESULT: dict = {"checks": [], "failures": []}
FLAGS = {"done": False, "resume": False}
STARTED_AT = time.time()


def record(name: str, ok: bool, detail: str = "") -> None:
    RESULT["checks"].append({"name": name, "ok": ok, "detail": detail})
    if not ok:
        RESULT["failures"].append(f"{name}: {detail}")


class Conn:
    def __init__(self) -> None:
        self.sock = socket.create_connection(("127.0.0.1", PORT), timeout=30)
        self.stream = self.sock.makefile("rwb")
        self._id = 0

    def call(self, op: str, params: dict | None = None) -> dict:
        self._id += 1
        request_id = self._id
        payload = {"id": request_id, "op": op, "params": params or {}}
        self.stream.write(json.dumps(payload).encode("utf-8") + b"\n")
        self.stream.flush()
        while True:
            line = self.stream.readline()
            if not line:
                raise RuntimeError("连接被关闭")
            message = json.loads(line.decode("utf-8"))
            if message.get("id") == request_id:
                return message

    def close(self) -> None:
        try:
            self.stream.close()
            self.sock.close()
        except OSError:
            pass


def client_worker() -> None:
    conn = Conn()
    try:
        cube = bpy.data.objects.get("Cube")
        record("scene_ready", cube is not None, "" if cube else "没有 Cube 对象")

        # 1. 结构化写：这条完全依赖 timers 真的在跑
        moved = conn.call("set_object_transform", {"name": "Cube", "location": [2.0, 0.0, 1.0]})
        result = moved.get("result") or {}
        record("write_via_real_timers",
               moved.get("ok") is True and result.get("applied") is True
               and cube is not None and abs(cube.location.x - 2.0) < 1e-6,
               f"ok={moved.get('ok')} x={cube.location.x if cube else None} "
               f"err={json.dumps(moved.get('error'), ensure_ascii=False)[:120]}")

        # 2. 暂停 → 拒写 → 读放行 → 人工恢复（由主线程定时器代劳）
        conn.call("request_pause")
        paused = conn.call("get_pause_state").get("result") or {}
        record("paused_after_request", paused.get("phase") == "PAUSED",
               f"phase={paused.get('phase')}")

        blocked = conn.call("set_object_transform", {"name": "Cube", "scale": [3.0, 3.0, 3.0]})
        record("write_blocked_in_gui",
               blocked.get("ok") is False and (blocked.get("error") or {}).get("code") == "AI_PAUSED",
               json.dumps(blocked.get("error"), ensure_ascii=False)[:120])

        read = conn.call("get_object", {"name": "Cube"})
        record("read_allowed_in_gui", read.get("ok") is True, str(read.get("error"))[:100])

        FLAGS["resume"] = True
        deadline = time.time() + 20
        resumed_phase = None
        while time.time() < deadline:
            state = conn.call("get_pause_state").get("result") or {}
            resumed_phase = state.get("phase")
            if resumed_phase in ("RUNNING", "IDLE"):
                break
            time.sleep(0.2)
        record("resumed_by_human", resumed_phase in ("RUNNING", "IDLE"), f"phase={resumed_phase}")

        # 3. 恢复后照旧可写
        again = conn.call("set_object_transform", {"name": "Cube", "location": [0.0, 0.0, 0.0]})
        record("write_after_resume", again.get("ok") is True,
               json.dumps(again.get("error"), ensure_ascii=False)[:120])

        # 4. execute_code 失败：GUI 里有窗口，undo 应当可用；报告必须与现场一致
        failed = conn.call("execute_code", {
            "code": "bpy.data.objects['Cube'].location.x = 9.0\nraise RuntimeError('gui boom')"
        })
        error = failed.get("error") or {}
        x_now = float(bpy.data.objects["Cube"].location.x)
        rolled_back = error.get("rolled_back") is True
        changed = (error.get("scene") or {}).get("changed")
        consistent = (
            rolled_back and changed is False and abs(x_now) < 1e-6 and error.get("atomic") is True
        ) or (
            (not rolled_back) and changed is True and abs(x_now - 9.0) < 1e-6
            and error.get("atomic") is False
        )
        record("execute_code_failure_honest", consistent,
               f"rolled_back={rolled_back} atomic={error.get('atomic')} changed={changed} "
               f"x={x_now} undo_attempted={error.get('undo_attempted')}")

        if not rolled_back:
            bpy.data.objects["Cube"].location = (0.0, 0.0, 0.0)
    except Exception:  # noqa: BLE001
        record("client_worker", False, traceback.format_exc(limit=3))
    finally:
        FLAGS["done"] = True
        conn.close()


def finish(code: int) -> None:
    addon.stop_server()
    addon.unregister()
    RESULT_PATH.write_text(json.dumps(RESULT, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(RESULT, ensure_ascii=False, indent=2))
    print("GUI WRITE OK" if not RESULT["failures"] else "GUI WRITE FAIL")
    try:
        bpy.ops.wm.quit_blender()
    except Exception:  # noqa: BLE001
        pass


def watchdog() -> float | None:
    if FLAGS["resume"]:
        FLAGS["resume"] = False
        addon.resume()
    if FLAGS["done"]:
        finish(0)
        return None
    if time.time() - STARTED_AT > DEADLINE_SECONDS:
        record("watchdog", False, f"{DEADLINE_SECONDS} 秒内没有跑完")
        finish(1)
        return None
    return 0.2


def main() -> None:
    RESULT_PATH.unlink(missing_ok=True)
    addon.register()
    ok, message = addon.start_server(PORT)
    record("start_server", ok, message)
    if not ok:
        finish(1)
        return
    threading.Thread(target=client_worker, daemon=True).start()
    bpy.app.timers.register(watchdog, first_interval=0.2, persistent=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        RESULT["failures"].append("unhandled exception")
        finish(1)
