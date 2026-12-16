"""在 Blender 里跑的冒烟测试：只读链路通不通。

用法（由 check.ps1 调用）：
    blender -b --factory-startup --python tests/smoke_bridge.py

成功时标准输出包含 SMOKE OK，失败包含 SMOKE FAIL。
"""

from __future__ import annotations

import json
import select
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


class Conn:
    """一条连接，一次只发一个请求（服务端按 id 回，串行够用）。"""

    def __init__(self, port: int = PORT) -> None:
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=20)
        self.stream = self.sock.makefile("rwb")
        self._id = 0

    def send(self, op: str, params: dict | None = None) -> int:
        self._id += 1
        request_id = self._id
        payload = {"id": request_id, "op": op, "params": params or {}}
        self.stream.write(json.dumps(payload).encode("utf-8") + b"\n")
        self.stream.flush()
        return request_id

    def wait(self, request_id: int) -> dict:
        while True:
            line = self.stream.readline()
            if not line:
                raise RuntimeError("连接被关闭")
            message = json.loads(line.decode("utf-8"))
            if message.get("id") == request_id:
                return message

    def call(self, op: str, params: dict | None = None) -> dict:
        return self.wait(self.send(op, params))

    def call_pumped(self, op: str, params: dict | None = None, seconds: float = 20.0) -> dict:
        """主线程就是 pump，所以等响应时必须一边等一边喂队列。"""
        request_id = self.send(op, params)
        deadline = time.time() + seconds
        while time.time() < deadline:
            addon.pump()
            if not select.select([self.sock], [], [], 0)[0]:
                time.sleep(0.002)
                continue
            line = self.stream.readline()
            if not line:
                raise RuntimeError("连接被关闭")
            message = json.loads(line.decode("utf-8"))
            if message.get("id") == request_id:
                return message
        raise RuntimeError(f"{op} 在 {seconds} 秒内没有响应")

    def close(self) -> None:
        try:
            self.stream.close()
            self.sock.close()
        except OSError:
            pass


def pump_until(predicate, seconds: float) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        addon.pump()
        if predicate():
            return True
        time.sleep(0.004)
    addon.pump()
    return bool(predicate())


def stage_two() -> None:
    """阶段 2：暂停状态机、写门控、结构化写的原子性、execute_code。"""
    ctl = Conn()          # 发暂停请求 / 查相位（服务线程直接回答，不需要 pump）
    writer = Conn()       # 发写操作
    try:
        phase0 = ctl.call("get_pause_state").get("result") or {}
        record("pause_initial", phase0.get("phase") in ("RUNNING", "IDLE") and not phase0.get("pause_requested"),
               f"phase={phase0.get('phase')}")

        # ---- 1. 结构化写：验证「已接受但未执行」时相位是 PAUSE_REQUESTED
        result_holder: dict = {}

        def do_write() -> None:
            result_holder["response"] = writer.call(
                "set_object_transform", {"name": "Cube", "location": [3.0, 0.0, 1.0]}
            )

        worker = threading.Thread(target=do_write, daemon=True)
        worker.start()
        # 刻意不 pump：请求已被服务线程接受（inflight=1），但还没轮到主线程执行
        time.sleep(0.25)
        pending = ctl.call("get_pause_state").get("result") or {}
        record("inflight_accepted", pending.get("inflight") == 1,
               f"inflight={pending.get('inflight')} ops={pending.get('inflight_ops')}")

        ctl.call("request_pause")
        during = ctl.call("get_pause_state").get("result") or {}
        record("phase_pause_requested",
               during.get("phase") == "PAUSE_REQUESTED"
               and during.get("pause_requested") is True
               and during.get("paused") is False,
               f"phase={during.get('phase')} inflight={during.get('inflight')}")

        # ---- 2. 暂停期间新的写调用一律拒绝（不用等 pump）
        rejected = ctl.call("set_object_transform", {"name": "Cube", "scale": [2.0, 2.0, 2.0]})
        record("write_rejected_while_pause_requested",
               rejected.get("ok") is False and (rejected.get("error") or {}).get("code") == "AI_PAUSED",
               json.dumps(rejected.get("error"), ensure_ascii=False)[:120])

        # ---- 3. 已进入的那次调用跑完为止（pump 一下让它落地）
        pump_until(lambda: "response" in result_holder, 10)
        response = result_holder.get("response") or {}
        applied = (response.get("result") or {}).get("applied")
        record("inflight_write_completed",
               response.get("ok") is True and applied is True,
               json.dumps(response.get("result") or response.get("error"), ensure_ascii=False)[:160])
        cube = bpy.data.objects.get("Cube")
        record("inflight_write_took_effect",
               cube is not None and abs(float(cube.location.x) - 3.0) < 1e-6,
               f"x={cube.location.x if cube else 'None'}")

        after = ctl.call("get_pause_state").get("result") or {}
        record("phase_paused_after_drain",
               after.get("phase") == "PAUSED" and after.get("paused") is True
               and after.get("inflight") == 0,
               f"phase={after.get('phase')} inpaused={after.get('paused')}")

        # ---- 4. 暂停期间读操作照旧放行（验收要看状态）
        read_message = ctl.call_pumped("get_object", {"name": "Cube"})
        record("read_allowed_while_paused",
               read_message.get("ok") is True and (read_message.get("result") or {}).get("name") == "Cube",
               json.dumps(read_message.get("error"), ensure_ascii=False)[:120])

        # ---- 5. 恢复只能人工触发：直接调 UI 用的那个函数
        addon.resume()
        resumed = ctl.call("get_pause_state").get("result") or {}
        record("phase_resumed", resumed.get("phase") in ("RUNNING", "IDLE")
               and resumed.get("pause_requested") is False,
               f"phase={resumed.get('phase')}")

        write_ok = writer.call_pumped("set_object_transform", {"name": "Cube", "location": [0.0, 0.0, 0.0]})
        record("write_allowed_after_resume", write_ok.get("ok") is True,
               json.dumps(write_ok.get("error"), ensure_ascii=False)[:120])

        # ---- 6. 结构化写的原子性：非法参数必须在动手之前就被拦住
        before_loc = tuple(bpy.data.objects["Cube"].location)
        bad = writer.call_pumped("set_object_transform",
                                 {"name": "Cube", "location": [1.0, 2.0, 3.0], "scale": ["x", 1, 1]})
        after_loc = tuple(bpy.data.objects["Cube"].location)
        record("write_validated_before_apply",
               bad.get("ok") is False and (bad.get("error") or {}).get("code") == "BAD_REQUEST"
               and before_loc == after_loc,
               f"loc={after_loc} code={(bad.get('error') or {}).get('code')}")

        # ---- 7. execute_code 成功
        good = writer.call_pumped("execute_code", {"code": "result = 1 + 1\nprint('hi')"})
        good_result = good.get("result") or {}
        record("execute_code_ok",
               good.get("ok") is True and good_result.get("applied") is True
               and good_result.get("result") == "2" and "hi" in (good_result.get("output") or ""),
               json.dumps(good_result, ensure_ascii=False)[:200])

        # ---- 8. execute_code 抛异常：报告必须与现场一致，不许谎报回滚
        bad_code = writer.call_pumped(
            "execute_code",
            {"code": "bpy.data.objects['Cube'].location.x = 7.0\nraise RuntimeError('boom')"},
        )
        error = bad_code.get("error") or {}
        record("execute_code_failure_reported",
               bad_code.get("ok") is False and error.get("code") == "EXECUTE_FAILED",
               json.dumps(error, ensure_ascii=False)[:200])

        cube_x = float(bpy.data.objects["Cube"].location.x)
        rolled_back = error.get("rolled_back") is True
        scene_changed = (error.get("scene") or {}).get("changed")
        # 两种自洽结局都要成立才叫诚实：
        #   说回滚了 → 场景指纹回到调用前、x 还是 0、atomic=True
        #   说没回滚 → 场景确实变了、x 留在 7、atomic=False
        consistent = (
            rolled_back and scene_changed is False and abs(cube_x) < 1e-6
            and error.get("atomic") is True
        ) or (
            (not rolled_back) and scene_changed is True and abs(cube_x - 7.0) < 1e-6
            and error.get("atomic") is False
        )
        record("execute_code_failure_report_matches_reality", consistent,
               f"rolled_back={rolled_back} atomic={error.get('atomic')} "
               f"scene_changed={scene_changed} x={cube_x} "
               f"undo_attempted={error.get('undo_attempted')} background={bpy.app.background}")

        # ---- 9. 恢复后原值，保证后续用例从干净状态开始
        bpy.data.objects["Cube"].location = (0.0, 0.0, 0.0)
    except Exception:  # noqa: BLE001
        record("stage_two", False, traceback.format_exc(limit=4))
    finally:
        ctl.close()
        writer.close()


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

    stage_two()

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
