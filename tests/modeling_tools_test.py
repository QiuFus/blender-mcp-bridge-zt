"""建模工具（阶段 4B-min）的协议与错误分支：真 server + 假桥接，不需要 Blender。

覆盖每个工具至少一条正常断言 + 一条错误分支断言，外加暂停门控。
错误分支是重点：重名、删相机不带 force、改没有材质槽的对象、未知修改器参数，都不许静默通过。

    .venv\\Scripts\\python.exe tests\\modeling_tools_test.py
成功打印 MODELING OK，失败非 0 退出。
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

REPO = Path(__file__).resolve().parents[1]
MCP_ROOT = REPO / "mcp_server"
DEFAULT_PORT = 8797
PORT = DEFAULT_PORT
FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'ok' if ok else 'FAIL'}] {name}{'' if ok else ' ' + detail}")
    if not ok:
        FAILURES.append(f"{name}: {detail}")


def port_from_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        raise SystemExit(f"{name}={raw!r} 不是端口号") from None


def find_free_port(preferred: int, span: int = 20) -> int:
    for candidate in range(preferred, preferred + span):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(("127.0.0.1", candidate))
            except OSError:
                continue
            return candidate
    raise RuntimeError(f"{preferred}..{preferred + span - 1} 全被占用")


def start_fake_bridge(phase: str) -> subprocess.Popen:
    process = subprocess.Popen(
        [sys.executable, str(REPO / "tests" / "fake_bridge.py"),
         "--port", str(PORT), "--port-span", "1", "--phase", phase],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
    )
    deadline = time.time() + 15
    while time.time() < deadline:
        line = process.stdout.readline()
        if "READY" in line:
            return process
        if process.poll() is not None:
            raise RuntimeError(f"假桥接没起来（{phase}）：{(line or '').strip()[:200]}")
    raise RuntimeError(f"假桥接 15 秒内没就绪（{phase}）")


def text_of(result) -> str:
    return "".join(getattr(item, "text", "") for item in (getattr(result, "content", None) or []))


def is_error(result) -> bool:
    return bool(getattr(result, "isError", getattr(result, "is_error", False)))


def server_params() -> StdioServerParameters:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(MCP_ROOT)
    env["PYTHONUNBUFFERED"] = "1"
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "blender_mcp_bridge_mcp.server", "--bridge-port", str(PORT), "--no-web"],
        env=env,
    )


async def stage_paused() -> None:
    """暂停期间四个写工具都该被拒：门控是「一次调用」粒度，不在服务端排队等着恢复。"""
    async with stdio_client(server_params()) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            created = await session.call_tool("create_primitive", {"type": "cube", "name": "PausedCube"})
            check("create_rejected_when_paused",
                  is_error(created) and "AI_PAUSED" in text_of(created), text_of(created)[:120])
            material = await session.call_tool("set_material_color",
                                               {"name": "Cube", "color": [1, 0, 0]})
            check("material_rejected_when_paused",
                  is_error(material) and "AI_PAUSED" in text_of(material), text_of(material)[:120])
            shading = await session.call_tool("set_shading", {"name": "Cube", "mode": "smooth"})
            check("set_shading_rejected_when_paused",
                  is_error(shading) and "AI_PAUSED" in text_of(shading), text_of(shading)[:120])


async def stage_running() -> None:
    async with stdio_client(server_params()) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            tools = {tool.name for tool in (await session.list_tools()).tools}
            expected = {"open_blender", "create_primitive", "delete_object",
                        "set_material_color", "add_modifier", "set_modifier_param",
                        "set_shading", "duplicate_object", "rename_object",
                        "select_objects", "set_parent", "set_visibility", "set_view",
                        "remove_modifier", "set_viewport_shading"}
            check("tools_listed", expected <= tools, f"missing={sorted(expected - tools)}")

            created = await session.call_tool(
                "create_primitive",
                {"type": "cylinder", "name": "P4_Cylinder", "location": [2, 0, 1], "scale": [1, 1, 2]},
            )
            payload = json.loads(text_of(created)) if not is_error(created) else {}
            check("create_primitive",
                  payload.get("applied") is True and payload.get("object") == "P4_Cylinder"
                  and payload.get("type") == "MESH",
                  text_of(created)[:160])

            duplicate = await session.call_tool(
                "create_primitive", {"type": "cube", "name": "P4_Cylinder"}
            )
            check("create_primitive_duplicate_name",
                  is_error(duplicate) and "NAME_EXISTS" in text_of(duplicate), text_of(duplicate)[:160])

            bad_type = await session.call_tool(
                "create_primitive", {"type": "torus", "name": "P4_Torus"}
            )
            check("create_primitive_bad_type",
                  is_error(bad_type) and "BAD_REQUEST" in text_of(bad_type), text_of(bad_type)[:160])

            objects = await session.call_tool("list_objects", {"limit": 50})
            names = [item["name"] for item in json.loads(text_of(objects)).get("objects", [])]
            check("duplicate_not_created_twice",
                  names.count("P4_Cylinder") == 1 and "P4_Torus" not in names, f"names={names}")

            camera = await session.call_tool("delete_object", {"name": "Camera"})
            check("delete_camera_requires_force",
                  is_error(camera) and "REQUIRES_FORCE" in text_of(camera), text_of(camera)[:160])

            camera_forced = await session.call_tool("delete_object", {"name": "Camera", "force": True})
            check("delete_camera_with_force",
                  not is_error(camera_forced)
                  and json.loads(text_of(camera_forced)).get("applied") is True,
                  text_of(camera_forced)[:160])

            missing = await session.call_tool("delete_object", {"name": "不存在的对象"})
            check("delete_missing",
                  is_error(missing) and "NOT_FOUND" in text_of(missing), text_of(missing)[:160])

            deleted = await session.call_tool("delete_object", {"name": "P4_Cylinder"})
            check("delete_object",
                  not is_error(deleted) and json.loads(text_of(deleted)).get("deleted") is True,
                  text_of(deleted)[:160])

            material = await session.call_tool(
                "set_material_color", {"name": "Cube", "color": [0.8, 0.2, 0.2], "material": "P4_Red"}
            )
            material_payload = json.loads(text_of(material)) if not is_error(material) else {}
            check("set_material_color",
                  material_payload.get("applied") is True
                  and material_payload.get("after", {}).get("diffuse_color", [0])[0] == 0.8,
                  text_of(material)[:160])

            no_slot = await session.call_tool("set_material_color",
                                              {"name": "P4_Cylinder", "color": [1, 1, 1]})
            check("set_material_color_on_missing_object",
                  is_error(no_slot) and "NOT_FOUND" in text_of(no_slot), text_of(no_slot)[:160])

            # 同名材质第二次必须复用已有数据块，不能冒出 P4_Blue.001
            for extra in ("P4_Second", "P4_Third", "P4_Fourth"):
                await session.call_tool("create_primitive",
                                        {"type": "plane", "name": extra, "location": [0, 0, 0]})
            reuse = await session.call_tool("set_material_color",
                                            {"name": "P4_Second", "color": [0.1, 0.2, 0.9],
                                             "material": "P4_Red"})
            reuse_payload = json.loads(text_of(reuse)) if not is_error(reuse) else {}
            check("material_reused_by_name",
                  reuse_payload.get("reused") is True
                  and reuse_payload.get("created") is False
                  and reuse_payload.get("material") == "P4_Red",
                  text_of(reuse)[:200])

            fresh = await session.call_tool("set_material_color",
                                            {"name": "P4_Third", "color": [0.1, 0.2, 0.9],
                                             "material": "P4_Blue"})
            fresh_payload = json.loads(text_of(fresh)) if not is_error(fresh) else {}
            again = await session.call_tool("set_material_color",
                                            {"name": "P4_Fourth", "color": [0.1, 0.2, 0.9],
                                             "material": "P4_Blue"})
            again_payload = json.loads(text_of(again)) if not is_error(again) else {}
            check("material_no_dot_001",
                  fresh_payload.get("created") is True
                  and again_payload.get("reused") is True
                  and again_payload.get("material") == "P4_Blue",
                  text_of(again)[:200])


            modifier = await session.call_tool(
                "add_modifier", {"name": "Cube", "type": "subsurf", "params": {"levels": 2}}
            )
            modifier_payload = json.loads(text_of(modifier)) if not is_error(modifier) else {}
            check("add_modifier",
                  modifier_payload.get("applied") is True
                  and modifier_payload.get("type") == "SUBSURF",
                  text_of(modifier)[:160])

            again = await session.call_tool("add_modifier", {"name": "Cube", "type": "subsurf"})
            check("add_modifier_duplicate_name",
                  is_error(again) and "MODIFIER_EXISTS" in text_of(again), text_of(again)[:160])

            boolean = await session.call_tool(
                "add_modifier",
                {"name": "Cube", "type": "boolean",
                 "params": {"operation": "DIFFERENCE", "solver": "FAST",
                            "object": "P4_Second"}},
            )
            boolean_payload = json.loads(text_of(boolean)) if not is_error(boolean) else {}
            check("add_modifier_boolean",
                  boolean_payload.get("applied") is True
                  and boolean_payload.get("type") == "BOOLEAN"
                  and boolean_payload.get("params", {}).get("object") == "P4_Second",
                  text_of(boolean)[:220])

            param = await session.call_tool(
                "set_modifier_param",
                {"name": "Cube", "modifier": "Subsurf", "params": {"levels": 3}},
            )
            param_payload = json.loads(text_of(param)) if not is_error(param) else {}
            check("set_modifier_param",
                  param_payload.get("applied") is True
                  and param_payload.get("after", {}).get("levels") == 3,
                  text_of(param)[:160])

            unknown_key = await session.call_tool(
                "set_modifier_param",
                {"name": "Cube", "modifier": "Subsurf", "params": {"nonsense": 1}},
            )
            check("set_modifier_param_unknown_key",
                  is_error(unknown_key) and "BAD_REQUEST" in text_of(unknown_key),
                  text_of(unknown_key)[:160])

            muted = await session.call_tool(
                "set_modifier_param",
                {"name": "Cube", "modifier": "Subsurf",
                 "params": {"show_viewport": False, "show_render": False}},
            )
            muted_payload = json.loads(text_of(muted)) if not is_error(muted) else {}
            check("set_modifier_param_toggle",
                  muted_payload.get("applied") is True
                  and muted_payload.get("show_viewport") is False
                  and muted_payload.get("show_render") is False,
                  text_of(muted)[:200])

            removed = await session.call_tool(
                "remove_modifier", {"name": "Cube", "modifier": "Boolean"})
            removed_payload = json.loads(text_of(removed)) if not is_error(removed) else {}
            check("remove_modifier",
                  removed_payload.get("applied") is True
                  and removed_payload.get("type") == "BOOLEAN"
                  and removed_payload.get("remaining_count") == 1
                  and removed_payload.get("remaining", [{}])[0].get("name") == "Subsurf",
                  text_of(removed)[:220])

            missing_remove = await session.call_tool(
                "remove_modifier", {"name": "Cube", "modifier": "NoSuchModifier"})
            check("remove_modifier_not_found",
                  is_error(missing_remove) and "NOT_FOUND" in text_of(missing_remove)
                  and "Subsurf" in text_of(missing_remove),
                  text_of(missing_remove)[:200])

            missing_mod = await session.call_tool(
                "set_modifier_param",
                {"name": "Cube", "modifier": "Nope", "params": {"levels": 1}},
            )
            check("set_modifier_param_missing_modifier",
                  is_error(missing_mod) and "NOT_FOUND" in text_of(missing_mod),
                  text_of(missing_mod)[:160])

            ico = await session.call_tool(
                "create_primitive",
                {"type": "icosphere", "name": "P7_Ico", "params": {"subdivisions": 1}},
            )
            ico_payload = json.loads(text_of(ico)) if not is_error(ico) else {}
            check("create_icosphere_params_passed",
                  ico_payload.get("applied") is True
                  and (ico_payload.get("params") or {}).get("subdivisions") == 1,
                  text_of(ico)[:200])

            circle = await session.call_tool(
                "create_primitive",
                {"type": "circle", "name": "P7_Circle",
                 "params": {"vertices": 8, "fill": False}},
            )
            circle_payload = json.loads(text_of(circle)) if not is_error(circle) else {}
            check("create_circle_params_passed",
                  circle_payload.get("applied") is True
                  and (circle_payload.get("params") or {}).get("vertices") == 8
                  and (circle_payload.get("params") or {}).get("fill") is False,
                  text_of(circle)[:200])

            decimate = await session.call_tool(
                "add_modifier",
                {"name": "P7_Ico", "type": "decimate", "params": {"ratio": 0.1}},
            )
            decimate_payload = json.loads(text_of(decimate)) if not is_error(decimate) else {}
            check("add_decimate",
                  decimate_payload.get("applied") is True
                  and decimate_payload.get("type") == "DECIMATE"
                  and (decimate_payload.get("params") or {}).get("ratio") == 0.1,
                  text_of(decimate)[:200])

            bevel = await session.call_tool(
                "add_modifier",
                {"name": "P7_Circle", "type": "bevel",
                 "params": {"width": 0.1, "segments": 2}},
            )
            bevel_payload = json.loads(text_of(bevel)) if not is_error(bevel) else {}
            check("add_bevel",
                  bevel_payload.get("applied") is True
                  and bevel_payload.get("type") == "BEVEL"
                  and (bevel_payload.get("params") or {}).get("width") == 0.1,
                  text_of(bevel)[:200])

            shading = await session.call_tool(
                "set_shading",
                {"name": "P7_Ico", "mode": "smooth", "auto_smooth_angle": 30},
            )
            shading_payload = json.loads(text_of(shading)) if not is_error(shading) else {}
            check("set_shading_auto_smooth",
                  shading_payload.get("mode") == "smooth"
                  and (shading_payload.get("auto_smooth") or {}).get("method") == "modifier"
                  and (shading_payload.get("auto_smooth") or {}).get("modifier") == "Smooth by Angle"
                  and any(item.get("name") == "Smooth by Angle"
                          for item in shading_payload.get("modifiers") or []),
                  text_of(shading)[:260])

            flat = await session.call_tool("set_shading", {"name": "P7_Ico", "mode": "flat"})
            check("set_shading_flat", not is_error(flat)
                  and json.loads(text_of(flat)).get("mode") == "flat",
                  text_of(flat)[:160])

            conflict = await session.call_tool(
                "set_shading",
                {"name": "P7_Ico", "mode": "flat", "auto_smooth_angle": 30},
            )
            check("set_shading_flat_with_angle_rejected",
                  is_error(conflict) and "BAD_REQUEST" in text_of(conflict),
                  text_of(conflict)[:200])

            # 批 B：组装类工具（协议层，假桥接只验逻辑分支）
            for extra in ("P9_B1", "P9_B2"):
                await session.call_tool("create_primitive", {"type": "cube", "name": extra})
            batch = await session.call_tool(
                "delete_object",
                {"names": ["P9_B1", "P9_B2", "P9_Missing"]},
            )
            batch_payload = json.loads(text_of(batch)) if not is_error(batch) else {}
            check("delete_batch_partial",
                  batch_payload.get("count") == 2
                  and batch_payload.get("not_found") == ["P9_Missing"],
                  text_of(batch)[:220])

            both = await session.call_tool(
                "delete_object", {"name": "Cube", "names": ["P9_B1"]})
            check("delete_name_and_names_rejected",
                  is_error(both) and "BAD_REQUEST" in text_of(both), text_of(both)[:160])

            too_many = await session.call_tool(
                "delete_object", {"names": [f"N{i}" for i in range(501)]})
            check("delete_batch_limit",
                  is_error(too_many) and "BAD_REQUEST" in text_of(too_many)
                  and "501" in text_of(too_many), text_of(too_many)[:160])

            all_missing = await session.call_tool(
                "delete_object", {"names": ["P9_NoneA", "P9_NoneB"]})
            check("delete_batch_all_missing",
                  is_error(all_missing) and "NOT_FOUND" in text_of(all_missing),
                  text_of(all_missing)[:160])

            dup = await session.call_tool(
                "duplicate_object", {"name": "Cube", "new_name": "P9_Copy"})
            dup_payload = json.loads(text_of(dup)) if not is_error(dup) else {}
            check("duplicate_object",
                  dup_payload.get("applied") is True
                  and dup_payload.get("object") == "P9_Copy"
                  and (dup_payload.get("mesh") or {}).get("vertices") == 8,
                  text_of(dup)[:200])

            dup_conflict = await session.call_tool(
                "duplicate_object", {"name": "Cube", "new_name": "P9_Copy"})
            check("duplicate_name_exists",
                  is_error(dup_conflict) and "NAME_EXISTS" in text_of(dup_conflict),
                  text_of(dup_conflict)[:160])

            renamed = await session.call_tool(
                "rename_object", {"old_name": "P9_Copy", "new_name": "P9_Leaf"})
            check("rename_object",
                  not is_error(renamed)
                  and json.loads(text_of(renamed)).get("changed") is True,
                  text_of(renamed)[:160])

            old_name = await session.call_tool("get_object", {"name": "P9_Copy"})
            check("rename_old_name_not_found",
                  is_error(old_name) and "NOT_FOUND" in text_of(old_name),
                  text_of(old_name)[:160])

            selected = await session.call_tool(
                "select_objects", {"names": ["P9_Leaf", "P7_Circle", "P9_Missing"],
                                   "mode": "replace"})
            selected_payload = json.loads(text_of(selected)) if not is_error(selected) else {}
            check("select_objects",
                  selected_payload.get("count") == 2
                  and selected_payload.get("not_found") == ["P9_Missing"]
                  and selected_payload.get("active") == "P7_Circle",
                  text_of(selected)[:200])

            parented = await session.call_tool(
                "set_parent", {"child": "P9_Leaf", "parent": "Cube",
                               "keep_transform": True})
            parent_payload = json.loads(text_of(parented)) if not is_error(parented) else {}
            check("set_parent",
                  parent_payload.get("applied") is True
                  and parent_payload.get("parent") == "Cube"
                  and parent_payload.get("world_before") == parent_payload.get("world_after"),
                  text_of(parented)[:200])

            visible = await session.call_tool(
                "set_visibility", {"names": ["P9_Leaf", "Cube", "P9_Missing"],
                                   "hide_render": True})
            visible_payload = json.loads(text_of(visible)) if not is_error(visible) else {}
            check("set_visibility",
                  visible_payload.get("count") == 2
                  and visible_payload.get("not_found") == ["P9_Missing"]
                  and all(item.get("hide_render") is True
                          for item in visible_payload.get("objects", [])),
                  text_of(visible)[:200])

            view = await session.call_tool("set_view", {"preset": "front", "frame_all": True})
            view_payload = json.loads(text_of(view)) if not is_error(view) else {}
            check("set_view",
                  view_payload.get("axis") == "FRONT"
                  and view_payload.get("frame_all") is True,
                  text_of(view)[:160])

            free_view = await session.call_tool(
                "set_view",
                {"azimuth": -45, "elevation": 18, "distance": 1.7,
                 "target": "P9_Leaf"},
            )
            free_payload = json.loads(text_of(free_view)) if not is_error(free_view) else {}
            check("set_view_free",
                  free_payload.get("mode") == "free"
                  and free_payload.get("target_name") == "P9_Leaf"
                  and free_payload.get("distance") == 1.7,
                  text_of(free_view)[:200])

            shading = await session.call_tool(
                "set_viewport_shading", {"light": "FLAT", "show_cavity": False})
            shading_payload = json.loads(text_of(shading)) if not is_error(shading) else {}
            check("set_viewport_shading",
                  shading_payload.get("after", {}).get("light") == "FLAT"
                  and "light" in shading_payload.get("changed", []),
                  text_of(shading)[:200])

            bad_shading = await session.call_tool(
                "set_viewport_shading", {"light": "TOON"})
            check("set_viewport_shading_bad_enum",
                  is_error(bad_shading) and "BAD_REQUEST" in text_of(bad_shading),
                  text_of(bad_shading)[:160])

            relative = await session.call_tool(
                "set_object_transform",
                {"name": "P9_Leaf", "location": [1, 0, 0], "relative": True})
            relative_payload = json.loads(text_of(relative)) if not is_error(relative) else {}
            check("set_object_transform_relative",
                  relative_payload.get("applied") is True
                  and relative_payload.get("relative") is True
                  and relative_payload.get("rotation_input") == "none",
                  text_of(relative)[:200])

            degrees = await session.call_tool(
                "set_object_transform",
                {"name": "P9_Leaf", "rotation_deg": [0, 0, 30]})
            degrees_payload = json.loads(text_of(degrees)) if not is_error(degrees) else {}
            check("set_object_transform_rotation_deg",
                  degrees_payload.get("applied") is True
                  and degrees_payload.get("rotation_input") == "deg",
                  text_of(degrees)[:200])

            both_rotations = await session.call_tool(
                "set_object_transform",
                {"name": "P9_Leaf", "rotation_deg": [0, 0, 30],
                 "rotation_euler": [0, 0, 0.5235988]})
            check("set_object_transform_rotation_conflict",
                  is_error(both_rotations) and "BAD_REQUEST" in text_of(both_rotations),
                  text_of(both_rotations)[:200])


async def run_stage(phase: str, stage) -> None:
    process = start_fake_bridge(phase)
    try:
        await stage()
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()


def main() -> int:
    global PORT
    preferred = port_from_env("BLMCP_TEST_MODEL_PORT", DEFAULT_PORT)
    PORT = find_free_port(preferred)
    if PORT != preferred:
        print(f"  [note] 端口 {preferred} 被占用，顺延到 {PORT}")
    asyncio.run(run_stage("PAUSED", stage_paused))
    asyncio.run(run_stage("RUNNING", stage_running))
    print(json.dumps({"failures": FAILURES}, ensure_ascii=False))
    print("MODELING OK" if not FAILURES else "MODELING FAIL")
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    sys.exit(main())
