"""阶段 6.1 真机用例 B（GUI）：保存不能把「保存之后的新改动」洗掉。

    blender --factory-startup --python tests/gui_dirty_gate.py

顺序：create_primitive → save_blend → 再 create_primitive → open_blend(force=False)，
最后一步必须仍被 DIRTY_FILE 拒（`dirty_since_save` 在保存时清、在下一次写时又置上）。

顺带记录一个事实：GUI 下 `save_as_mainfile` 之后 `is_dirty` 会回落到 False
（`-b` 下不回，见 tests/dirty_gate_real_test.py 的实测）。端口 8831，避开用户的 8765 / 8766。
"""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import bmesh  # noqa: E402
import bpy  # noqa: E402

import blender_mcp_bridge as addon  # noqa: E402

PORT = 8831
RESULT: dict = {"checks": [], "failures": []}


def record(name: str, ok: bool, detail: str = "") -> None:
    RESULT["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
    if not ok:
        RESULT["failures"].append(f"{name}: {detail}")


def call(stream, counter, op, params=None):
    counter[0] += 1
    request_id = counter[0]
    stream.write(json.dumps({"id": request_id, "op": op, "params": params or {}}).encode("utf-8") + b"\n")
    stream.flush()
    while True:
        line = stream.readline()
        if not line:
            raise RuntimeError("连接被关闭")
        message = json.loads(line.decode("utf-8"))
        if message.get("id") == request_id:
            return message


def error_body(result) -> dict:
    err = (result or {}).get("error")
    return err if isinstance(err, dict) else {}


def prepare_target(root: Path) -> str:
    target = root / "target.blend"
    bpy.ops.wm.read_factory_settings(use_empty=True)
    mesh = bpy.data.meshes.new("TargetMarker")
    bm = bmesh.new()
    bmesh.ops.create_cube(bm, size=2.0)
    bm.to_mesh(mesh)
    bm.free()
    obj = bpy.data.objects.new("TargetMarker", mesh)
    bpy.context.scene.collection.objects.link(obj)
    bpy.ops.wm.save_as_mainfile(filepath=str(target))
    bpy.ops.wm.read_factory_settings(use_empty=True)
    return str(target)


def worker(target: str, root: str) -> None:
    sock = socket.create_connection(("127.0.0.1", PORT), timeout=30)
    stream = sock.makefile("rwb")
    counter = [0]
    try:
        call(stream, counter, "hello")
        first = call(stream, counter, "create_primitive",
                     {"type": "cube", "name": "FirstWrite", "location": [1, 0, 0]})
        record("first_write", first.get("ok") is True,
               json.dumps(first.get("error") or {}, ensure_ascii=False)[:200])

        saved = call(stream, counter, "save_blend",
                     {"path": str(Path(root) / "saved.blend"), "roots": [root]}).get("result") or {}
        record("save_in_gui_reports_clean",
               saved.get("dirty_since_save") is False and saved.get("is_dirty") is False
               and saved.get("dirty_source") == "none",
               json.dumps({k: saved.get(k) for k in ("dirty", "dirty_source", "is_dirty",
                                                     "dirty_since_save")}, ensure_ascii=False))

        second = call(stream, counter, "create_primitive",
                      {"type": "sphere", "name": "SecondWrite", "location": [2, 0, 0]})
        second_body = second.get("result") or {}
        # undo_push 是否成功不当作失败条件：脚本驱动 pump 时没有真正的窗口上下文，
        # 这里只记事实（字段必须如实报），dirty 的判断由自记账负责。
        record("second_write_after_save", second.get("ok") is True,
               json.dumps({"applied": second_body.get("applied"),
                           "undo_pushed": second_body.get("undo_pushed")}, ensure_ascii=False))

        state = call(stream, counter, "get_scene_state").get("result") or {}
        record("dirty_again_after_new_write", state.get("dirty") is True
               and state.get("dirty_since_save") is True,
               f"dirty={state.get('dirty')} source={state.get('dirty_source')} "
               f"is_dirty={state.get('is_dirty')} own={state.get('dirty_since_save')}")

        refused = call(stream, counter, "open_blend", {"path": target, "roots": [root], "force": False})
        err = error_body(refused)
        record("save_does_not_clear_new_write",
               refused.get("ok") is False and err.get("code") == "DIRTY_FILE"
               and err.get("hint_force") is True and int(err.get("object_count") or -1) == 2,
               json.dumps(err, ensure_ascii=False)[:300])
    except Exception:  # noqa: BLE001
        record("worker", False, traceback.format_exc(limit=4))
    finally:
        try:
            stream.close()
            sock.close()
        except OSError:
            pass


def _finalize() -> None:
    RESULT_PATH.write_text(json.dumps(RESULT, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(RESULT, ensure_ascii=False, indent=2))
    print("GUI_DIRTY_GATE OK" if not RESULT["failures"] else "GUI_DIRTY_GATE FAIL")
    try:
        addon.stop_server()
        addon.unregister()
    except Exception:  # noqa: BLE001
        pass
    bpy.ops.wm.quit_blender()
    return None


RESULT_PATH = REPO_ROOT / "tests" / "_gui_dirty_gate_result.json"


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="blmcp_gui_dirty_"))
    os.environ.setdefault("BLMCP_INBOX_FILE", str(root / "inbox.json"))
    target = prepare_target(root)

    addon.register()
    ok, message = addon.start_server(PORT)
    record("start_server", ok, message)
    if not ok:
        return 1

    worker_thread = threading.Thread(target=worker, args=(target, str(root)), daemon=True)
    worker_thread.start()
    deadline = time.time() + 90
    while worker_thread.is_alive() and time.time() < deadline:
        addon.pump()
        time.sleep(0.004)
    if worker_thread.is_alive():
        record("worker_timeout", False, "90 秒内没完成")

    # 交回 Blender 自己的事件循环收尾，让 GUI 真的刷新一轮
    bpy.app.timers.register(_finalize, first_interval=1.0)
    return 0


def _boot() -> None:
    try:
        main()
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        RESULT["failures"].append("unhandled exception")
        RESULT_PATH.write_text(json.dumps(RESULT, ensure_ascii=False, indent=2), encoding="utf-8")
        print("GUI_DIRTY_GATE FAIL")
        bpy.ops.wm.quit_blender()


_boot()
