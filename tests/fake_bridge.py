"""假的 Blender 端：不启动 Blender 也能测 MCP Server。

用法：
    python tests/fake_bridge.py --port 8799
就绪时打印 READY，然后一直服务到被 Ctrl+C 或父进程杀掉。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import time

# 1x1 的合法 JPEG，仅用于验证 base64 编解码与内容类型，不校验画面。
TINY_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQEAYABgAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRof"
    "Hh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAAB"
    "AAAAAAAAAAAAAAAAAAAACv/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AVN//2Q=="
)


def scene_state() -> dict:
    return {
        "file": "//fake.blend",
        "dirty": False,
        "frame": 1,
        "frame_range": [1, 250],
        "fps": 24,
        "engine": "BLENDER_EEVEE",
        "camera": "Camera",
        "object_count": 2,
        "selected": ["Cube"],
        "active": "Cube",
        "mode": "OBJECT",
        "unit_scale": 1.0,
        "collections": [{"name": "Collection", "objects": 2}],
        "pause": pause_state(),
        "addon_version": "0.1.0",
        "blender_version": "5.3.1",
    }


def pause_state() -> dict:
    return {
        "status": "IDLE",
        "pause_requested": False,
        "paused": False,
        "paused_at": None,
        "resumed_at": None,
        "last_agent_object": None,
        "clients": 1,
        "frames_sent": 0,
    }


OBJECTS = [
    {"name": "Camera", "type": "CAMERA", "location": [0, -5, 2], "dimensions": [0, 0, 0],
     "hide_viewport": False, "hide_render": False, "visible": True},
    {"name": "Cube", "type": "MESH", "location": [0, 0, 0], "dimensions": [2, 2, 2],
     "hide_viewport": False, "hide_render": False, "visible": True},
]

# --frame-bytes 设成大于 0 时，把帧填充到这个体量，用来压 StreamReader 的行上限。
FRAME_PAYLOAD = TINY_JPEG


def snapshot(params: dict) -> dict:
    width = int(params.get("width") or 640)
    height = int(params.get("height") or 480)
    return {
        "format": "jpeg",
        "width": width,
        "height": height,
        "bytes": len(FRAME_PAYLOAD),
        "capture_ms": 12.5,
        "captured_at": time.time(),
        "image": base64.b64encode(FRAME_PAYLOAD).decode("ascii"),
    }


async def push_frames(writer: asyncio.StreamWriter) -> None:
    for seq in range(1, 4):
        await asyncio.sleep(0.05)
        message = {
            "event": "frame",
            "seq": seq,
            "data": snapshot({"width": 320, "height": 240}),
            "pause": pause_state(),
        }
        writer.write(json.dumps(message).encode("utf-8") + b"\n")
        await writer.drain()


async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        writer.write(
            json.dumps({"event": "hello", "addon": "blender_mcp_bridge", "version": "0.1.0",
                        "protocol": 1}).encode("utf-8") + b"\n"
        )
        await writer.drain()
        while True:
            line = await reader.readline()
            if not line:
                break
            request = json.loads(line.decode("utf-8"))
            op = request.get("op")
            request_id = request.get("id")
            params = request.get("params") or {}

            if op == "subscribe":
                payload = {"id": request_id, "ok": True, "result": {"subscribed": True}}
                asyncio.create_task(push_frames(writer))
            elif op == "unsubscribe":
                payload = {"id": request_id, "ok": True, "result": {"subscribed": False}}
            elif op == "get_scene_state":
                payload = {"id": request_id, "ok": True, "result": scene_state()}
            elif op == "get_pause_state":
                payload = {"id": request_id, "ok": True, "result": pause_state()}
            elif op == "list_objects":
                payload = {"id": request_id, "ok": True,
                           "result": {"total": len(OBJECTS), "returned": len(OBJECTS), "objects": OBJECTS}}
            elif op == "get_object":
                name = params.get("name")
                if name == "Cube":
                    payload = {"id": request_id, "ok": True, "result": {
                        "name": "Cube", "type": "MESH", "location": [0, 0, 0],
                        "rotation_mode": "XYZ", "rotation_euler": [0, 0, 0], "scale": [1, 1, 1],
                        "dimensions": [2, 2, 2], "parent": None, "collections": ["Collection"],
                        "materials": [], "modifiers": [], "hide_viewport": False,
                        "hide_render": False, "data": "Cube",
                        "mesh": {"vertices": 8, "polygons": 6, "materials": []},
                    }}
                else:
                    payload = {"id": request_id, "ok": False,
                               "error": {"code": "NOT_FOUND", "message": f"场景里没有名为 {name} 的对象"}}
            elif op == "snapshot":
                payload = {"id": request_id, "ok": True, "result": snapshot(params)}
            else:
                payload = {"id": request_id, "ok": False,
                           "error": {"code": "UNKNOWN_OP", "message": f"未知操作：{op}"}}
            writer.write(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
            await writer.drain()
    except (ConnectionResetError, BrokenPipeError):
        pass
    finally:
        try:
            writer.close()
        except OSError:
            pass


async def main(port: int) -> None:
    server = await asyncio.start_server(handle, "127.0.0.1", port)
    print("READY", flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8799)
    parser.add_argument(
        "--frame-bytes",
        type=int,
        default=0,
        help="把每帧填充到约这么多字节（>0 时用于压测行上限）",
    )
    args = parser.parse_args()
    if args.frame_bytes > len(TINY_JPEG):
        FRAME_PAYLOAD = TINY_JPEG + b"\x00" * (args.frame_bytes - len(TINY_JPEG))
    asyncio.run(main(args.port))
