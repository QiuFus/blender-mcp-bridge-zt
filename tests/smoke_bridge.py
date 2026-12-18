"""在 Blender 里跑的冒烟测试：只读链路通不通。

用法（由 check.ps1 调用）：
    blender -b --factory-startup --python tests/smoke_bridge.py

成功时标准输出包含 SMOKE OK，失败包含 SMOKE FAIL。
"""

from __future__ import annotations

import json
import os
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
    """一条连接，一次只发一个请求（服务端按 id 回，串行够用）。

    **不能把 `select` 和 `makefile` 混用**：`SocketIO` 自己带缓冲区，`select` 只看内核
    缓冲区。一旦广播（暂停相位变化等）和本次响应挤在同一次 `recv` 里，后面的行已经在
    用户态缓冲里，`select` 会一直说「没数据」，于是等满 20 秒误报「无响应」。
    这里改成非阻塞裸 socket + 自己的行缓冲，读到几行就都拆出来，匹配不上 id 的直接丢。
    """

    def __init__(self, port: int = PORT) -> None:
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=20)
        self.sock.setblocking(False)
        self._buf = b""
        self._id = 0

    def send(self, op: str, params: dict | None = None) -> int:
        self._id += 1
        payload = json.dumps({"id": self._id, "op": op, "params": params or {}}).encode("utf-8") + b"\n"
        view = memoryview(payload)
        deadline = time.time() + 10.0
        while view:
            try:
                sent = self.sock.send(view)
            except BlockingIOError:
                if time.time() > deadline:
                    raise RuntimeError(f"{op} 发送超时")
                select.select([], [self.sock], [], 0.01)
                continue
            view = view[sent:]
        return self._id

    def _pump_socket(self) -> list[dict]:
        """读一次 socket，返回缓冲区里所有完整的行。"""
        try:
            chunk = self.sock.recv(65536)
        except BlockingIOError:
            chunk = b""
        except OSError as exc:
            raise RuntimeError(f"连接出错：{exc}") from exc
        if chunk:
            self._buf += chunk
        messages = []
        while b"\n" in self._buf:
            line, self._buf = self._buf.split(b"\n", 1)
            line = line.strip()
            if not line:
                continue
            try:
                messages.append(json.loads(line.decode("utf-8")))
            except json.JSONDecodeError:
                continue  # 半截或非 JSON 的行直接跳过，不让测试因为噪音挂掉
        return messages

    def wait(self, request_id: int, seconds: float = 20.0, pump: bool = True) -> dict:
        deadline = time.time() + seconds
        while time.time() < deadline:
            if pump:
                addon.pump()
            for message in self._pump_socket():
                if message.get("id") == request_id:
                    return message
            time.sleep(0.002)
        raise RuntimeError(f"id={request_id} 在 {seconds} 秒内没有响应")

    def call(self, op: str, params: dict | None = None, seconds: float = 20.0) -> dict:
        """不 pump：只用来打「服务线程自己回答」的操作，或刻意把写压在队列里观察。"""
        return self.wait(self.send(op, params), seconds=seconds, pump=False)

    def call_pumped(self, op: str, params: dict | None = None, seconds: float = 20.0) -> dict:
        """主线程就是 pump，所以等响应时必须一边等一边喂队列。"""
        request_id = self.send(op, params)
        try:
            return self.wait(request_id, seconds=seconds, pump=True)
        except RuntimeError as exc:
            raise RuntimeError(f"{op} 无响应：{exc}") from exc

    def close(self) -> None:
        try:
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


def stage_four() -> None:
    """阶段 4：建模写操作在真 Blender 里跑一遍（不只是「工具能返回」）。

    每条都验结果与现场：重名没人偷偷加 .001、scale=0 在建之前就被拒、
    修改器参数真落到了 geometry 上、材质颜色写的是 diffuse_color。
    """
    writer = Conn()
    try:
        found = writer.call_pumped("create_primitive",
                                   {"type": "cube", "name": "P4_Cube", "location": [2.0, 0.0, 0.0]})
        result = found.get("result") or {}
        record("create_primitive",
               found.get("ok") is True and result.get("applied") is True
               and bpy.data.objects.get("P4_Cube") is not None,
               json.dumps(result.get("scene"), ensure_ascii=False)[:120])

        duplicate = writer.call_pumped("create_primitive", {"type": "cube", "name": "P4_Cube"})
        error = duplicate.get("error") or {}
        record("create_primitive_name_exists",
               duplicate.get("ok") is False and error.get("code") == "NAME_EXISTS"
               and len(bpy.data.objects) == result.get("scene", {}).get("objects_after", 0),
               f"code={error.get('code')} objects={len(bpy.data.objects)}")
        record("create_primitive_no_auto_suffix", "P4_Cube.001" not in bpy.data.objects,
               "Blender 偷偷加了 .001，说明重名没被拦住")

        zero_scale = writer.call_pumped(
            "create_primitive", {"type": "cube", "name": "P4_Zero", "scale": [1.0, 0.0, 1.0]}
        )
        zero_error = zero_scale.get("error") or {}
        record("create_primitive_zero_scale_rejected",
               zero_scale.get("ok") is False and zero_error.get("code") == "BAD_REQUEST"
               and bpy.data.objects.get("P4_Zero") is None,
               f"code={zero_error.get('code')}")

        modifier = writer.call_pumped("add_modifier",
                                      {"name": "P4_Cube", "type": "subsurf",
                                       "params": {"levels": 2}})
        mod_result = modifier.get("result") or {}
        obj = bpy.data.objects.get("P4_Cube")
        mod = obj.modifiers.get(mod_result.get("modifier") or "") if obj else None
        record("add_modifier",
               modifier.get("ok") is True and mod is not None and int(mod.levels) == 2,
               f"levels={getattr(mod, 'levels', None)}")

        param = writer.call_pumped("set_modifier_param",
                                   {"name": "P4_Cube", "modifier": mod.name, "params": {"levels": 4}})
        param_result = param.get("result") or {}
        record("set_modifier_param",
               param.get("ok") is True and int(mod.levels) == 4
               and (param_result.get("before") or {}).get("levels") == 2,
               f"levels={mod.levels} before={(param_result.get('before') or {}).get('levels')}")

        bad_param = writer.call_pumped("set_modifier_param",
                                       {"name": "P4_Cube", "modifier": mod.name,
                                        "params": {"nonsense": 1}})
        bad_error = bad_param.get("error") or {}
        record("set_modifier_param_unknown_key",
               bad_param.get("ok") is False and bad_error.get("code") == "BAD_REQUEST"
               and int(mod.levels) == 4,
               f"code={bad_error.get('code')} levels={mod.levels}")

        material = writer.call_pumped(
            "set_material_color",
            {"name": "P4_Cube", "color": [0.9, 0.1, 0.1], "material": "P4_Red"},
        )
        mat_result = material.get("result") or {}
        mat = bpy.data.materials.get(mat_result.get("material") or "")
        solid_color = tuple(round(float(v), 4) for v in mat.diffuse_color[:3]) if mat else None
        record("set_material_color",
               material.get("ok") is True and mat is not None
               and solid_color == (0.9, 0.1, 0.1),
               f"diffuse_color={solid_color}（Solid 模式看的就是这个）")
        record("set_material_color_slot_bound",
               bool(obj.material_slots) and obj.material_slots[0].material == mat,
               f"slots={[s.material.name if s.material else None for s in obj.material_slots]}")

        # 同名材质必须复用已有数据块：反复调用不能在场景里堆 P4_Red.001 / .002
        for extra in ("P4_A", "P4_B"):
            writer.call_pumped("create_primitive", {"type": "plane", "name": extra})
        reuse_one = writer.call_pumped("set_material_color",
                                       {"name": "P4_A", "color": [0.2, 0.4, 0.9], "material": "P4_Red"})
        reuse_two = writer.call_pumped("set_material_color",
                                       {"name": "P4_B", "color": [0.2, 0.4, 0.9], "material": "P4_Red"})
        reuse_result = reuse_two.get("result") or {}
        red_variants = [m.name for m in bpy.data.materials if m.name.startswith("P4_Red.")]
        record("set_material_color_reuses_by_name",
               reuse_two.get("ok") is True and reuse_result.get("reused") is True
               and reuse_result.get("material") == "P4_Red" and not red_variants,
               f"reused={reuse_result.get('reused')} name={reuse_result.get('material')} 多余数据块={red_variants}")

        camera_color = writer.call_pumped("set_material_color",
                                          {"name": "Camera", "color": [1.0, 1.0, 1.0]})
        camera_error = camera_color.get("error") or {}
        record("set_material_color_no_slots",
               camera_color.get("ok") is False and camera_error.get("code") == "BAD_REQUEST",
               f"code={camera_error.get('code')}")

        camera_delete = writer.call_pumped("delete_object", {"name": "Camera"})
        camera_delete_error = camera_delete.get("error") or {}
        record("delete_camera_requires_force",
               camera_delete.get("ok") is False
               and camera_delete_error.get("code") == "REQUIRES_FORCE"
               and bpy.data.objects.get("Camera") is not None,
               f"code={camera_delete_error.get('code')}")

        deleted = writer.call_pumped("delete_object", {"name": "P4_Cube"})
        record("delete_object",
               deleted.get("ok") is True and bpy.data.objects.get("P4_Cube") is None,
               json.dumps((deleted.get("result") or {}).get("scene"), ensure_ascii=False)[:120])
        record("delete_object_keeps_material",
               bpy.data.materials.get("P4_Red") is not None,
               "删对象不删材质数据块（这是既定行为，文档里写明了）")
    except Exception:  # noqa: BLE001
        record("stage_four", False, traceback.format_exc(limit=4))
    finally:
        writer.close()


def stage_five() -> None:
    """写文件（阶段 4D）：真 Blender 里把场景存成 .blend、导成 .glb，并验白名单拒绝。"""
    import tempfile

    root = Path(tempfile.mkdtemp(prefix="blmcp_p5_"))
    outside = Path(tempfile.mkdtemp(prefix="blmcp_p5_out_"))
    roots = [str(root)]
    writer = Conn()
    try:
        writer.call_pumped("hello", {})
        blend = root / "stage5.blend"
        saved = writer.call_pumped("save_blend", {"path": str(blend), "roots": roots})
        saved_result = saved.get("result") or {}
        size = os.path.getsize(blend) if blend.exists() else 0
        record("save_blend",
               saved.get("ok") is True and str(blend) == saved_result.get("path") and size > 0,
               f"bytes={size}")

        glb = root / "stage5.glb"
        exported = writer.call_pumped("export_glb", {"path": str(glb), "roots": roots})
        exported_result = exported.get("result") or {}
        glb_size = os.path.getsize(glb) if glb.exists() else 0
        record("export_glb",
               exported.get("ok") is True and str(glb) == exported_result.get("path")
               and glb_size > 1000,
               f"bytes={glb_size}")

        escape = writer.call_pumped("save_blend",
                                    {"path": str(outside / "escape.blend"), "roots": roots})
        record("save_rejects_outside",
               escape.get("ok") is False and (escape.get("error") or {}).get("code") == "PATH_NOT_ALLOWED",
               json.dumps(escape.get("error"), ensure_ascii=False)[:120])

        dotdot = writer.call_pumped("save_blend",
                                    {"path": str(root / ".." / "escape.blend"), "roots": roots})
        record("save_rejects_dotdot",
               dotdot.get("ok") is False and (dotdot.get("error") or {}).get("code") == "BAD_REQUEST",
               json.dumps(dotdot.get("error"), ensure_ascii=False)[:120])

        wrong = writer.call_pumped("export_glb", {"path": str(root / "x.txt"), "roots": roots})
        record("export_rejects_suffix",
               wrong.get("ok") is False and ".glb" in json.dumps(wrong.get("error"), ensure_ascii=False),
               json.dumps(wrong.get("error"), ensure_ascii=False)[:120])
    except Exception:  # noqa: BLE001
        record("stage_five", False, traceback.format_exc(limit=4))
    finally:
        writer.close()


def stage_six() -> None:
    """阶段 6：装载已有 .blend —— 真 Blender 里开一个文件，验内容 / pump 重注册 / 开完还能干活。

    最容易假绿的是 pump：`open_mainfile` 把 `bpy.app.timers` 清空后，socket 还活着但没人取活。
    所以这里既看「打开后的返回证据」，也直接查 `bpy.app.timers.is_registered`，
    并且**用同一条连接**继续发请求 —— 连接活着 + 有应答才算数。
    """
    import tempfile

    from blender_mcp_bridge.blmcp import runtime  # 只为查 timer 注册状态

    root = Path(tempfile.mkdtemp(prefix="blmcp_p6_"))
    roots = [str(root)]
    writer = Conn()
    try:
        writer.call_pumped("hello", {})

        # ---- 先造一个自有文件（不依赖用户机器上有什么）
        created = writer.call_pumped("create_primitive",
                                     {"type": "cube", "name": "OpenMarker", "location": [1.0, 2.0, 0.0]})
        record("stage6_marker_created", created.get("ok") is True,
               json.dumps(created.get("error"), ensure_ascii=False)[:120])
        before_file = root / "before_open.blend"
        saved = writer.call_pumped("save_blend", {"path": str(before_file), "roots": roots})
        record("stage6_saved_source", saved.get("ok") is True and before_file.exists(),
               f"bytes={os.path.getsize(before_file) if before_file.exists() else 0}")
        source_objects = len(bpy.data.objects)

        # ---- dirty 闸：再造一个对象让场景变脏，不带 force 必须拒
        writer.call_pumped("create_primitive", {"type": "cube", "name": "DirtyProbe"})
        dirty_now = bool(bpy.data.is_dirty)
        refused = writer.call_pumped("open_blend", {"path": str(before_file), "roots": roots})
        refused_error = refused.get("error") or {}
        record("stage6_dirty_refused",
               refused.get("ok") is False and refused_error.get("code") == "DIRTY_FILE"
               and refused_error.get("is_dirty") is True
               and int(refused_error.get("object_count") or 0) == len(bpy.data.objects)
               and dirty_now,
               json.dumps(refused_error, ensure_ascii=False)[:160])

        # ---- force=True：真的换掉整个 bpy.data
        opened = writer.call_pumped("open_blend",
                                    {"path": str(before_file), "roots": roots, "force": True})
        opened_result = opened.get("result") or {}
        names = {obj.name for obj in bpy.data.objects}
        record("stage6_open_force_ok",
               opened.get("ok") is True and opened_result.get("applied") is True
               and opened_result.get("filepath_matches") is True
               and opened_result.get("previous_dirty") is True,
               f"filepath={opened_result.get('filepath')} objects={opened_result.get('object_count')}")
        record("stage6_content_swapped",
               "OpenMarker" in names and "DirtyProbe" not in names,
               f"objects={sorted(names)[:8]} 期望只剩 OpenMarker（存盘时是 {source_objects} 个对象）")
        record("stage6_object_count_matches_return",
               opened_result.get("object_count") == len(bpy.data.objects),
               f"return={opened_result.get('object_count')} actual={len(bpy.data.objects)}")

        # ---- pump 重注册：这条是「桥接仍活着」的根。没重注册，后面所有调用都会哑
        tick = runtime.dispatcher().tick_ref
        registered = bool(bpy.app.timers.is_registered(tick))
        record("stage6_pump_reregistered",
               registered and (opened_result.get("pump") or {}).get("timer_registered") is True
               and (opened_result.get("self_check") or {}).get("ok") is True,
               f"is_registered={registered} pump={opened_result.get('pump')} "
               f"self_check={(opened_result.get('self_check') or {}).get('ok')}")

        # ---- 打开后桥接仍应答（同一条连接、同一批请求）
        state = writer.call_pumped("get_scene_state", {})
        state_result = state.get("result") or {}
        record("stage6_bridge_alive_after_open",
               state.get("ok") is True
               and os.path.normcase(os.path.abspath(state_result.get("filepath") or ""))
               == os.path.normcase(os.path.abspath(str(before_file))),
               f"filepath={state_result.get('filepath')}")

        # ---- 打开后还能读、能写、能另存
        listing = writer.call_pumped("list_objects", {"limit": 500})
        listing_result = listing.get("result") or {}
        listed = [item.get("name") for item in (listing_result.get("objects") or [])]
        record("stage6_list_after_open",
               listing.get("ok") is True and "OpenMarker" in listed
               and len(listed) == len(bpy.data.objects),
               f"listed={len(listed)} actual={len(bpy.data.objects)}")

        after_create = writer.call_pumped("create_primitive",
                                          {"type": "cube", "name": "AfterOpen", "location": [0.0, 0.0, 1.5]})
        record("stage6_write_after_open", after_create.get("ok") is True
               and bpy.data.objects.get("AfterOpen") is not None,
               json.dumps(after_create.get("error"), ensure_ascii=False)[:120])
        after_mod = writer.call_pumped("add_modifier",
                                       {"name": "AfterOpen", "type": "subsurf", "params": {"levels": 2}})
        record("stage6_modifier_after_open", after_mod.get("ok") is True,
               json.dumps(after_mod.get("error"), ensure_ascii=False)[:120])

        re_saved = writer.call_pumped("save_blend",
                                      {"path": str(before_file), "roots": roots})
        record("stage6_save_overwrite_after_open",
               re_saved.get("ok") is True and before_file.exists(),
               f"bytes={os.path.getsize(before_file) if before_file.exists() else 0}")
        anew = writer.call_pumped("save_blend",
                                  {"path": str(root / "after_open.blend"), "roots": roots})
        record("stage6_save_as_after_open",
               anew.get("ok") is True and (root / "after_open.blend").exists(),
               f"bytes={os.path.getsize(root / 'after_open.blend') if (root / 'after_open.blend').exists() else 0}")

        # ---- 负向：白名单外 / .. / 错后缀 / 不存在 / 坏文件
        outside = Path(tempfile.mkdtemp(prefix="blmcp_p6_out_"))
        # 白名单外那一条要真有个文件，否则会先被 NOT_FOUND 挡住，验不到 PATH_NOT_ALLOWED
        (outside / "x.blend").write_bytes(b"BLENDER-placeholder\n")
        escape = writer.call_pumped("open_blend", {"path": str(outside / "x.blend"), "roots": roots})
        record("stage6_reject_outside",
               escape.get("ok") is False and (escape.get("error") or {}).get("code") == "PATH_NOT_ALLOWED",
               json.dumps(escape.get("error"), ensure_ascii=False)[:120])
        dotdot = writer.call_pumped("open_blend",
                                    {"path": str(root / ".." / "x.blend"), "roots": roots})
        record("stage6_reject_dotdot",
               dotdot.get("ok") is False and (dotdot.get("error") or {}).get("code") == "BAD_REQUEST",
               json.dumps(dotdot.get("error"), ensure_ascii=False)[:120])
        wrong = writer.call_pumped("open_blend", {"path": str(root / "x.txt"), "roots": roots})
        record("stage6_reject_suffix",
               wrong.get("ok") is False and (wrong.get("error") or {}).get("code") == "BAD_REQUEST",
               json.dumps(wrong.get("error"), ensure_ascii=False)[:120])
        missing = writer.call_pumped("open_blend", {"path": str(root / "nope.blend"), "roots": roots})
        record("stage6_reject_missing",
               missing.get("ok") is False and (missing.get("error") or {}).get("code") == "NOT_FOUND",
               json.dumps(missing.get("error"), ensure_ascii=False)[:120])

        # 坏文件：随便一个非 blend 内容，扩展名对、文件存在 —— 只能由 Blender 自己判
        broken = root / "broken.blend"
        broken.write_bytes(b"not a blend at all\n" * 10)
        bad = writer.call_pumped("open_blend", {"path": str(broken), "roots": roots, "force": True})
        bad_error = bad.get("error") or {}
        record("stage6_reject_broken_file",
               bad.get("ok") is False and bad_error.get("code") == "OPEN_FAILED"
               and "RuntimeError" in json.dumps(bad_error, ensure_ascii=False),
               json.dumps(bad_error, ensure_ascii=False)[:200])
        record("stage6_alive_after_bad_file", writer.call_pumped("get_scene_state", {}).get("ok") is True,
               "坏文件之后桥接哑了")

        # ---- 真样例文件（机器上有就给，没有就跳过 —— 公开仓里不许写死本机路径）
        sample = os.environ.get("BLMCP_SAMPLE_BLEND") or ""
        if sample and os.path.isfile(sample):
            if os.path.normcase(os.path.dirname(sample)) not in {os.path.normcase(r) for r in roots}:
                roots_with_sample = roots + [os.path.dirname(sample)]
            else:
                roots_with_sample = roots
            sample_open = writer.call_pumped(
                "open_blend", {"path": sample, "roots": roots_with_sample, "force": True}
            )
            sample_result = sample_open.get("result") or {}
            record("stage6_sample_open",
                   sample_open.get("ok") is True and sample_result.get("filepath_matches") is True
                   and int(sample_result.get("object_count") or 0) > 0,
                   f"file={os.path.basename(sample)} objects={sample_result.get('object_count')} "
                   f"pump={(sample_result.get('pump') or {}).get('timer_registered')}")
            sample_listing = writer.call_pumped("list_objects", {"limit": 500})
            listed_names = [item.get("name") for item in ((sample_listing.get("result") or {}).get("objects") or [])]
            record("stage6_sample_content_matches",
                   sample_listing.get("ok") is True
                   and listed_names == [obj.name for obj in bpy.data.objects],
                   f"listed={len(listed_names)} actual={len(bpy.data.objects)}")
            record("stage6_sample_pump_alive",
                   bool(bpy.app.timers.is_registered(runtime.dispatcher().tick_ref)),
                   "打开样例后 timers 没注册上")
        else:
            record("stage6_sample_open", True, "SKIP：没有 BLMCP_SAMPLE_BLEND（公开仓不写死本机路径）")
    except Exception:  # noqa: BLE001
        record("stage_six", False, traceback.format_exc(limit=4))
    finally:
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
    stage_four()
    stage_five()
    stage_six()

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

