"""阶段 6 的 GUI 验证：装载 .blend 之后桥接还活着、视口还能出图。

    set BLMCP_SAMPLE_BLEND=<某个 .blend 的绝对路径>   （可选；不给就用现存的临时场景）
    blender --factory-startup --python tests/gui_open_blend.py

必须带窗口跑：`-b` 没有 3D 视口，snapshot 会报 NO_VIEWPORT（那条在冒烟里是预期的）。

两段验证：
  A. 客户端通过 socket：抓图 → open_blend → 再抓图 + get_scene_state + list_objects
     （对象数/名字与 `bpy.data.objects` 逐一比对）
  B. **不手动 pump**，交回 Blender 自己的事件循环，让 `bpy.app.timers` 驱动一次
     dispatcher 任务。timers 没在 open_blend 之后重注册，这一步就会超时 → 这正是
     「socket 活着但没人取活」的验法（手动 pump 会把这个洞盖住）。
结果写 tests/_gui_open_result.json，打印 GUI_OPEN OK / GUI_OPEN FAIL。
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
RESULT_PATH = REPO_ROOT / "tests" / "_gui_open_result.json"
sys.path.insert(0, str(REPO_ROOT))

import bpy  # noqa: E402

import blender_mcp_bridge as addon  # noqa: E402
from blender_mcp_bridge.blmcp import runtime  # noqa: E402

PORT = 8815
RESULT: dict = {"checks": [], "failures": []}
FUTURE_BOX: dict = {}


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


def prepare_target() -> str:
    """优先用环境变量指的样例文件；没有就把当前场景存成一个临时文件再打开它。"""
    sample = os.environ.get("BLMCP_SAMPLE_BLEND") or ""
    if sample and os.path.isfile(sample) and sample.lower().endswith(".blend"):
        return sample
    root = Path(tempfile.mkdtemp(prefix="blmcp_gui_open_"))
    path = root / "gui_open.blend"
    bpy.ops.mesh.primitive_uv_sphere_add(radius=1.5, location=(0, 0, 1))
    bpy.context.active_object.name = "GuiOpenMarker"
    bpy.ops.wm.save_as_mainfile(filepath=str(path))
    return str(path)


def client_worker(target: str) -> None:
    sock = socket.create_connection(("127.0.0.1", PORT), timeout=15)
    stream = sock.makefile("rwb")
    counter = [0]
    try:
        call(stream, counter, "hello")

        before = call(stream, counter, "snapshot", {"width": 640, "height": 480})
        record("snapshot_before_open", before.get("ok") is True,
               json.dumps(before.get("error"), ensure_ascii=False)[:120])

        opened = call(stream, counter, "open_blend",
                      {"path": target, "roots": [os.path.dirname(target)], "force": True})
        body = opened.get("result") or {}
        record("open_blend_in_gui",
               opened.get("ok") is True and body.get("filepath_matches") is True,
               json.dumps(opened.get("error") or body, ensure_ascii=False)[:200])
        record("open_blend_self_check",
               (body.get("self_check") or {}).get("ok") is True
               and body.get("object_count") == len(bpy.data.objects),
               f"self_check={body.get('self_check')} actual={len(bpy.data.objects)}")
        names = [obj.name for obj in bpy.data.objects]
        returned = body.get("objects") or []
        record("open_blend_content_matches_file",
               bool(returned) and returned == names[: len(returned)],
               f"return={len(returned)} actual={len(names)}")

        state = call(stream, counter, "get_scene_state")
        state_body = state.get("result") or {}
        state_file = (state_body.get("filepath") if isinstance(state_body, dict) else None) or ""
        record("bridge_alive_after_open", state.get("ok") is True
               and os.path.normcase(os.path.abspath(state_file))
               == os.path.normcase(os.path.abspath(target)),
               f"state={json.dumps(state, ensure_ascii=False)[:220]}")

        listing = call(stream, counter, "list_objects", {"limit": 500})
        listed = [item.get("name") for item in ((listing.get("result") or {}).get("objects") or [])]
        record("list_matches_blender", listing.get("ok") is True
               and listed == [obj.name for obj in bpy.data.objects],
               f"listed={len(listed)} actual={len(bpy.data.objects)}")

        after = call(stream, counter, "snapshot", {"width": 640, "height": 480})
        after_body = after.get("result") or {}
        record("snapshot_after_open",
               after.get("ok") is True and int(after_body.get("bytes") or 0) > 1000,
               json.dumps(after.get("error") or {"bytes": after_body.get("bytes")}, ensure_ascii=False)[:160])

        # 打开后还能写（GUI 下写链路也得通）
        created = call(stream, counter, "create_primitive",
                       {"type": "cube", "name": "GuiAfterOpen", "location": [2.0, 0.0, 0.0]})
        record("write_after_open", created.get("ok") is True,
               json.dumps(created.get("error"), ensure_ascii=False)[:120])
    except Exception:  # noqa: BLE001
        record("client_worker", False, traceback.format_exc(limit=3))
    finally:
        try:
            stream.close()
            sock.close()
        except OSError:
            pass


def _timer_probe() -> None:
    """由 Blender 自己的 timer 驱动一次 dispatcher 任务（不手动 pump）。"""
    future = runtime.dispatcher().submit(lambda: bpy.data.filepath)
    FUTURE_BOX["future"] = future
    return None


def _finalize() -> None:
    future = FUTURE_BOX.get("future")
    done = bool(future is not None and future.done())
    record("timer_drives_queue_without_manual_pump", done,
           f"future={future!r} registered={runtime.dispatcher().is_registered()}")
    try:
        addon.stop_server()
        addon.unregister()
    except Exception:  # noqa: BLE001
        pass
    RESULT_PATH.write_text(json.dumps(RESULT, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(RESULT, ensure_ascii=False, indent=2))
    print("GUI_OPEN OK" if not RESULT["failures"] else "GUI_OPEN FAIL")
    bpy.ops.wm.quit_blender()
    return None


def main() -> int:
    addon.register()
    ok, message = addon.start_server(PORT)
    record("start_server", ok, message)
    if not ok:
        return 1

    target = prepare_target()
    record("target_file", os.path.isfile(target), target)

    settle_deadline = time.time() + 2.5
    while time.time() < settle_deadline:
        addon.pump()
        try:
            bpy.ops.wm.redraw_timer(type="DRAW_WIN_SWAP", iterations=1)
        except (RuntimeError, AttributeError):
            pass
        time.sleep(0.05)

    worker = threading.Thread(target=client_worker, args=(target,), daemon=True)
    worker.start()
    deadline = time.time() + 90
    while worker.is_alive() and time.time() < deadline:
        addon.pump()
        time.sleep(0.004)
    if worker.is_alive():
        record("client_worker_timeout", False, "90 秒内没完成")

    # 剩下的交给 Blender 自己的事件循环：先跑一次任务探针，再收尾
    bpy.app.timers.register(_timer_probe, first_interval=0.3)
    bpy.app.timers.register(_finalize, first_interval=2.0)
    return 0


def _boot() -> None:
    try:
        main()
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        RESULT["failures"].append("unhandled exception")
        RESULT_PATH.write_text(json.dumps(RESULT, ensure_ascii=False, indent=2), encoding="utf-8")
        print("GUI_OPEN FAIL")


_boot()
