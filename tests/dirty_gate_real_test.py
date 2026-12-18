"""阶段 6.1 真机用例 A：dirty 闸必须挡住 agent 自己建的东西（`blender -b` 就能跑）。

    blender -b --factory-startup --python tests/dirty_gate_real_test.py

为什么要有这条：0.7.0 的 17 条断言全靠假桥接 `_test_set_file` 注入 dirty，
真机里 `bpy.data.is_dirty` 对 bmesh 直写**恒为 False**（写操作绕过 undo 系统），
于是 create_primitive 之后 open_blend(force=False) 直接 applied:true，刚建的对象静默消失。
这条用例两段都验：

  A1 写成功要进 undo 栈 → `is_dirty` 变 True（真机事实），此时 open_blend 拒 `DIRTY_FILE`
  A2 **故意让 undo_push 失败**（模拟「-b 下 push 不生效」）→ `is_dirty` 仍是 False，
     但自记账 `dirty_since_save` 必须让闸照拦（`dirty_source="own"`）
最后 force=True 打开目标文件，旧对象必须不在。

端口 8830，收件箱指到临时目录，不碰用户真实的 8765 / 8766。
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
from blender_mcp_bridge.blmcp import ops  # noqa: E402

PORT = 8830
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
    text = (result or {}).get("error")
    if isinstance(text, dict):
        return text
    return {}


def prepare_target(root: Path) -> str:
    """先用一个干净的空场景存出 1 个对象的 target.blend，再把现场清回空场景。"""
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
    ops._clear_dirty()
    return str(target)


def worker(target: str, root: str) -> None:
    sock = socket.create_connection(("127.0.0.1", PORT), timeout=30)
    stream = sock.makefile("rwb")
    counter = [0]
    try:
        call(stream, counter, "hello")
        clean = call(stream, counter, "get_scene_state").get("result") or {}
        record("start_clean", clean.get("dirty") is False and clean.get("object_count") == 0,
               f"dirty={clean.get('dirty')} source={clean.get('dirty_source')} "
               f"objects={clean.get('object_count')}")

        created = call(stream, counter, "create_primitive",
                       {"type": "cube", "name": "DirtyProbe", "location": [1, 0, 0]})
        body = created.get("result") or {}
        record("write_pushes_undo", created.get("ok") is True and body.get("undo_pushed") is True,
               json.dumps(created.get("error") or {k: body.get(k) for k in ("applied", "undo_pushed")},
                          ensure_ascii=False)[:200])

        state = call(stream, counter, "get_scene_state").get("result") or {}
        record("write_marks_dirty", state.get("dirty") is True
               and state.get("dirty_source") in ("both", "is_dirty", "own"),
               f"dirty={state.get('dirty')} source={state.get('dirty_source')} "
               f"is_dirty={state.get('is_dirty')} own={state.get('dirty_since_save')}")

        refused = call(stream, counter, "open_blend", {"path": target, "roots": [root], "force": False})
        err = error_body(refused)
        record("dirty_gate_refuses_after_write",
               refused.get("ok") is False and err.get("code") == "DIRTY_FILE"
               and err.get("is_dirty") is True and err.get("hint_force") is True
               and int(err.get("object_count") or -1) == 1,
               json.dumps(err, ensure_ascii=False)[:300])

        # 存盘：自己的账必须清；is_dirty 是 Blender 的旗标，-b 下保存后不一定回落（如实记录）
        saved = call(stream, counter, "save_blend", {"path": str(Path(root) / "clean.blend"),
                                                     "roots": [root]}).get("result") or {}
        record("save_clears_own_account", saved.get("dirty_since_save") is False,
               json.dumps({k: saved.get(k) for k in ("dirty", "dirty_source", "is_dirty",
                                                     "dirty_since_save")}, ensure_ascii=False))

        # 打开另一个文件会把 is_dirty 归零，从这里开始验「只剩自记账」那一路
        forced1 = call(stream, counter, "open_blend", {"path": target, "roots": [root], "force": True})
        forced1_body = forced1.get("result") or {}
        record("force_true_opens_target",
               forced1.get("ok") is True and forced1_body.get("filepath_matches") is True
               and int(forced1_body.get("object_count") or 0) == 1
               and forced1_body.get("objects") == ["TargetMarker"],
               json.dumps({k: forced1_body.get(k) for k in ("filepath_matches", "object_count",
                                                           "objects")}, ensure_ascii=False)[:300])
        record("clean_after_open", forced1_body.get("dirty") is False
               and forced1_body.get("dirty_source") == "none",
               json.dumps({k: forced1_body.get(k) for k in ("dirty", "dirty_source")},
                          ensure_ascii=False)[:160])

        # A2：模拟「-b 下 undo_push 不生效」—— is_dirty 不动，只有自记账作数
        ops._undo_push = lambda: False  # noqa: E731 - 临时补丁，结束时还原
        own_only = call(stream, counter, "create_primitive",
                        {"type": "sphere", "name": "OwnOnlyProbe", "location": [2, 0, 0]})
        own_body = own_only.get("result") or {}
        record("own_only_write_reports_no_undo",
               own_only.get("ok") is True and own_body.get("undo_pushed") is False,
               json.dumps({k: own_body.get(k) for k in ("applied", "undo_pushed")}, ensure_ascii=False))

        state2 = call(stream, counter, "get_scene_state").get("result") or {}
        record("own_flag_alone_makes_dirty",
               state2.get("dirty") is True and state2.get("is_dirty") is False
               and state2.get("dirty_since_save") is True and state2.get("dirty_source") == "own",
               f"dirty={state2.get('dirty')} source={state2.get('dirty_source')} "
               f"is_dirty={state2.get('is_dirty')} own={state2.get('dirty_since_save')}")

        refused2 = call(stream, counter, "open_blend", {"path": target, "roots": [root], "force": False})
        err2 = error_body(refused2)
        record("own_flag_alone_blocks_open",
               refused2.get("ok") is False and err2.get("code") == "DIRTY_FILE"
               and err2.get("dirty_source") == "own" and int(err2.get("object_count") or -1) == 2,
               json.dumps(err2, ensure_ascii=False)[:300])
        ops._undo_push = _ORIGINAL_PUSH

        forced = call(stream, counter, "open_blend", {"path": target, "roots": [root], "force": True})
        forced_body = forced.get("result") or {}
        record("force_true_opens_target_again",
               forced.get("ok") is True and forced_body.get("filepath_matches") is True
               and int(forced_body.get("object_count") or 0) == 1,
               json.dumps({k: forced_body.get(k) for k in ("filepath_matches", "object_count",
                                                           "objects")}, ensure_ascii=False)[:300])
        record("old_objects_gone_after_force",
               "DirtyProbe" not in [obj.name for obj in bpy.data.objects]
               and "OwnOnlyProbe" not in [obj.name for obj in bpy.data.objects],
               f"objects={[obj.name for obj in bpy.data.objects]}")

        after = call(stream, counter, "get_scene_state").get("result") or {}
        record("clean_after_open_again", after.get("dirty") is False
               and after.get("dirty_source") == "none"
               and after.get("filepath") == target,
               json.dumps({k: after.get(k) for k in ("dirty", "dirty_source", "filepath")},
                          ensure_ascii=False)[:220])
        record("pump_alive_after_open",
               bool((forced_body.get("pump") or {}).get("timer_registered"))
               and bool((forced_body.get("self_check") or {}).get("ok")),
               json.dumps({"pump": forced_body.get("pump"),
                           "self_check": forced_body.get("self_check")}, ensure_ascii=False)[:260])
    except Exception:  # noqa: BLE001
        record("worker", False, traceback.format_exc(limit=4))
    finally:
        try:
            stream.close()
            sock.close()
        except OSError:
            pass


_ORIGINAL_PUSH = ops._undo_push


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="blmcp_dirty_gate_"))
    os.environ.setdefault("BLMCP_INBOX_FILE", str(root / "inbox.json"))
    target = prepare_target(root)

    addon.register()
    ok, message = addon.start_server(PORT)
    record("start_server", ok, message)
    if not ok:
        return 1

    worker_thread = threading.Thread(target=worker, args=(target, str(root)), daemon=True)
    worker_thread.start()
    deadline = time.time() + 120
    while worker_thread.is_alive() and time.time() < deadline:
        addon.pump()
        time.sleep(0.004)
    if worker_thread.is_alive():
        record("worker_timeout", False, "120 秒内没完成")

    addon.stop_server()
    ops._undo_push = _ORIGINAL_PUSH
    print(json.dumps(RESULT, ensure_ascii=False, indent=2))
    print("DIRTY_GATE OK" if not RESULT["failures"] else "DIRTY_GATE FAIL")
    return 0 if not RESULT["failures"] else 1


if __name__ == "__main__":
    code = main()
    if code != 0:
        # --python-exit-code 1 才会真的让 blender 返回非 0；SystemExit(0) 不需要
        raise SystemExit(code)
