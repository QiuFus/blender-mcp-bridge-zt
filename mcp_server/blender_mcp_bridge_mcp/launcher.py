"""拉起本地 Blender 并让它自己把桥接开起来。

设计要点（别随手改）：
- 只探测、不依赖 PATH：Blender 在本项目的惯例是放进 `Tools\Blender-*\`，不是装进 Program Files。
- 8765 上已经有桥接（能收到 hello）就直接复用，不重复开 Blender。
- **永远不自动关闭 Blender**：进程交还给用户，工具只负责把它叫起来。
- 起不来要报清楚：超时错误里带上解释器路径、自启脚本、日志文件与最后几行日志。
"""

from __future__ import annotations

import asyncio
import glob
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ADDON_MODULE = "bl_ext.user_default.blender_mcp_bridge"
ADDON_DIR_NAME = "blender_mcp_bridge"
EXTENSION_ROOT_RELATIVE = ("extensions", "user_default", ADDON_DIR_NAME)
DEFAULT_TIMEOUT = 90.0
LAUNCH_LOCK = asyncio.Lock()


def _version_key(text: str) -> tuple:
    return tuple(int(part) for part in re.findall(r"\d+", text)) or (0,)


# ---- 定位 -----------------------------------------------------------------
def detect_blender(extra_candidates: list[str] | None = None) -> list[dict]:
    """按优先级返回候选（每项 {path, source}），**不走 PATH**。

    顺序：BLENDER_EXE → 仓库上若干层父目录的 Tools/Blender-* → Program Files → 系统常见路径。
    """
    found: list[dict] = []
    seen: set[str] = set()

    def add(path: str, source: str) -> None:
        resolved = os.path.abspath(path)
        key = os.path.normcase(resolved)  # Windows 上大小写不同的同一个文件不该算两条
        if key in seen or not os.path.isfile(resolved):
            return
        seen.add(key)
        found.append({"path": resolved, "source": source})

    for item in extra_candidates or []:
        if item:
            add(item, "参数")

    env_path = os.environ.get("BLENDER_EXE")
    if env_path:
        add(env_path, "BLENDER_EXE")

    roots = [Path(__file__).resolve().parents[index] for index in range(0, 7)]
    patterns = ["Tools/Blender-*/blender.exe", "tools/Blender-*/blender.exe"]
    portable: list[tuple[tuple, str, str]] = []
    for root in roots:
        for pattern in patterns:
            for hit in glob.glob(str(root / pattern)):
                portable.append((_version_key(hit), hit, f"仓库上 {roots.index(root)} 层的 Tools/"))
            for hit in glob.glob(str(root / pattern.replace("blender.exe", "blender"))):
                portable.append((_version_key(hit), hit, f"仓库上 {roots.index(root)} 层的 Tools/"))
    for _, path, source in sorted(portable, reverse=True):
        add(path, source)

    if os.name == "nt":
        program_files = [os.environ.get("ProgramFiles", r"C:\Program Files")]
        for directory in program_files:
            for hit in glob.glob(os.path.join(directory, "Blender Foundation", "Blender*", "blender.exe")):
                add(hit, "Program Files")
    else:
        for hit in (
            "/Applications/Blender.app/Contents/MacOS/Blender",
            "/usr/local/bin/blender",
            "/usr/bin/blender",
            "/snap/bin/blender",
        ):
            add(hit, "系统常见路径")
    return found


def installed_extension_dirs() -> list[Path]:
    """已安装的扩展副本在哪（用于判断要不要先 install-file）。"""
    roots: list[Path] = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        roots.extend(Path(appdata).glob(os.path.join("Blender Foundation", "Blender", "*")))
    home = Path.home()
    roots.extend(home.glob(os.path.join(".config", "blender", "*")))
    roots.extend(home.glob(os.path.join("Library", "Application Support", "Blender", "*")))
    dirs = []
    for root in roots:
        candidate = root.joinpath(*EXTENSION_ROOT_RELATIVE)
        if candidate.is_dir():
            dirs.append(candidate)
    return dirs


def installed_extension_versions() -> list[str]:
    versions = []
    for directory in installed_extension_dirs():
        manifest = directory / "blender_manifest.toml"
        try:
            text = manifest.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        match = re.search(r'(?m)^version = "([^"]+)"', text)
        if match:
            versions.append(match.group(1))
    return versions


# ---- 打包 / 安装 -----------------------------------------------------------
def extension_zip_path(version: str) -> Path:
    repo = Path(__file__).resolve().parents[2]
    return repo / f"{ADDON_DIR_NAME}-{version}.zip"


def ensure_extension_zip(blender: str, version: str) -> tuple[Path, bool]:
    """有包就用现成的；没有就现场 build 一个。返回 (zip 路径, 是否新打的)。"""
    target = extension_zip_path(version)
    if target.is_file() and target.stat().st_size > 0:
        return target, False
    repo = target.parent
    source = repo / ADDON_DIR_NAME
    proc = subprocess.run(
        [blender, "--command", "extension", "build", "--source-dir", str(source)],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=240,
    )
    if not target.is_file():
        tail = ((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()[-5:]
        raise RuntimeError(f"extension build 没有产出 {target.name}：{' / '.join(tail)}")
    return target, True


def install_extension(blender: str, zip_path: Path) -> str:
    proc = subprocess.run(
        [blender, "--command", "extension", "install-file", "-r", "user_default", str(zip_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    output = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if proc.returncode != 0:
        tail = " / ".join(output.splitlines()[-6:])
        raise RuntimeError(f"install-file 失败（退出码 {proc.returncode}）：{tail}")
    # 这行输出里最后一句往往是「已注销」之类的收尾噪音，挑真正说明安装结果的
    for line in reversed(output.splitlines()):
        if "install" in line.lower() or "安装" in line:
            return line.strip()
    return output.splitlines()[-1].strip() if output else "install-file ok"


# ---- 自启脚本 -------------------------------------------------------------
AUTOSTART_TEMPLATE = """\
# 由 MCP Server（open_blender）生成，只做一件事：把扩展启用并把桥接开在 {port}。
import addon_utils
import traceback

MODULE = "{module}"
PORT = {port}
FILE = {file_literal}


def log(message):
    print("[blmcp-autostart] " + str(message), flush=True)


try:
    addon_utils.enable(MODULE, default_set=True, persistent=True)
except Exception:
    log("enable 抛异常：")
    traceback.print_exc()

ok = addon_utils.check(MODULE)
log("addon_utils.check(%s) -> %r" % (MODULE, ok))

if FILE:
    # 先装载文件再开桥接：装载会清空 bpy.app.timers，顺序反了 pump 就白注册
    try:
        import bpy
        bpy.ops.wm.open_mainfile(filepath=FILE)
        log("open_mainfile 完成：%r，对象 %d 个" % (bpy.data.filepath, len(bpy.data.objects)))
    except Exception:
        log("open_mainfile 失败：")
        traceback.print_exc()

try:
    import bl_ext.user_default.blender_mcp_bridge as addon
    started, message = addon.start_server(PORT)
    log("start_server(%d) -> %r %r" % (PORT, started, message))
    log("addon_version=%s" % addon.ADDON_VERSION)
except Exception:
    log("启动桥接失败：")
    traceback.print_exc()
"""


def write_autostart_script(port: int, file: str = "") -> Path:
    directory = Path(tempfile.gettempdir()) / "blmcp_autostart"
    directory.mkdir(parents=True, exist_ok=True)
    suffix = "_open" if file else ""
    path = directory / f"autostart_{port}{suffix}.py"
    path.write_text(
        AUTOSTART_TEMPLATE.format(module=ADDON_MODULE, port=port, file_literal=repr(file or "")),
        encoding="utf-8",
    )
    return path


def launch_blender(blender: str, script: Path, port: int) -> dict:
    """GUI 方式拉起（不是 `-b`）：视口抓帧要窗口。进程交出去后本工具不再持有。"""
    log_path = script.parent / f"blender_{port}.log"
    log_file = open(log_path, "wb")  # noqa: SIM115 - 父子进程共用的日志句柄，故意不关
    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    process = subprocess.Popen(
        [blender, "--python", str(script)],
        stdout=log_file,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        cwd=str(Path(__file__).resolve().parents[2]),
        creationflags=creationflags,
    )
    return {"pid": process.pid, "log": str(log_path)}


def tail_log(path: str, lines: int = 8) -> str:
    try:
        content = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return " / ".join(content[-lines:])


# ---- 连接探测 -------------------------------------------------------------
def _probe_open_state(host: str, port: int, expected: str, log_path: str = "") -> dict:
    """冷启动带文件后，从桥接问一次「现在装的是哪个文件」，作为证据回给调用方。

    只用标准库 socket：这里不该为了一个查询把 BridgeClient 的异步依赖拉进 launcher。
    """
    request = json.dumps({"id": 1, "op": "get_scene_state", "params": {}}, ensure_ascii=False)
    answer: dict | None = None
    error = ""
    try:
        with socket.create_connection((host, port), timeout=10) as sock:
            sock.sendall(request.encode("utf-8") + b"\n")
            sock.settimeout(10)
            buffer = b""
            deadline = time.monotonic() + 10
            while answer is None and time.monotonic() < deadline:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    if not line.strip():
                        continue
                    try:
                        message = json.loads(line.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        continue
                    if message.get("id") == 1:
                        answer = message
                        break
    except OSError as exc:
        error = f"{type(exc).__name__}: {exc}"

    if answer is None:
        return {
            "ok": False,
            "error": error or "桥接没回 get_scene_state",
            "matches_request": False,
            "log_tail": tail_log(log_path) if log_path else "",
        }
    result = answer.get("result") or {}
    landed = result.get("filepath") or result.get("file") or ""
    matches = os.path.normcase(os.path.abspath(landed)) == os.path.normcase(os.path.abspath(expected))
    return {
        "ok": bool(answer.get("ok") and matches),
        "filepath": landed,
        "object_count": int(result.get("object_count") or 0),
        "dirty": bool(result.get("dirty")),
        "addon_version": result.get("addon_version"),
        "matches_request": bool(matches),
        "log_tail": tail_log(log_path) if log_path and not matches else "",
    }


async def probe_bridge(host: str, port: int, hello_timeout: float = 3.0) -> dict | None:
    """端口上是不是已经在跑桥接：能连上并收到 hello 才算。

    返回 hello 事件；连不上返回 None；能连上但**不是**桥接 → 抛
    `PortOccupiedByOther`，这种情况不能硬拉 Blender（它绑不上端口，只会白等 90 秒）。
    """
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=min(hello_timeout, 3.0)
        )
    except (OSError, asyncio.TimeoutError):
        return None
    try:
        line = await asyncio.wait_for(reader.readline(), timeout=hello_timeout)
    except (asyncio.TimeoutError, OSError):
        raise PortOccupiedByOther(
            f"{host}:{port} 能建立 TCP 连接，但 {hello_timeout} 秒内没有收到 hello —— "
            "这个端口被别的程序占了，不是 Blender 桥接"
        ) from None
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except (OSError, RuntimeError):
            pass
    if not line:
        return None
    try:
        message = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise PortOccupiedByOther(f"{host}:{port} 上收到不是 JSON 的首行，不是 Blender 桥接") from None
    if message.get("event") != "hello":
        raise PortOccupiedByOther(f"{host}:{port} 上首行不是 hello 事件，不是 Blender 桥接")
    return message


class PortOccupiedByOther(RuntimeError):
    pass


async def wait_for_hello(
    host: str, port: int, timeout: float, process_pid: int | None = None
) -> dict:
    """轮询直到收到 hello；超时抛出带诊断信息的异常。"""
    deadline = time.monotonic() + timeout
    last_error = ""
    while time.monotonic() < deadline:
        try:
            hello = await probe_bridge(host, port, hello_timeout=2.0)
        except PortOccupiedByOther as exc:
            last_error = str(exc)
        else:
            if hello is not None:
                return hello
        if process_pid is not None and not _pid_alive(process_pid):
            raise RuntimeError(f"Blender 进程（pid {process_pid}）启动后就退出了，桥接没起来")
        await asyncio.sleep(1.0)
    raise TimeoutError(last_error or f"{timeout:.0f} 秒内没有在 {host}:{port} 收到 hello")


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        try:
            out = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True, text=True, timeout=10,
            ).stdout
        except OSError:
            return True
        return str(pid) in (out or "")
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# ---- 总入口 ---------------------------------------------------------------
async def open_blender(
    host: str,
    port: int,
    version: str,
    timeout: float = DEFAULT_TIMEOUT,
    blender_arg: str | None = None,
    file: str = "",
) -> dict[str, Any]:
    """幂等：8765 已有桥接就复用；否则确保扩展已装、拉起 Blender、等 hello。

    `file` 只在**冷启动**时有意义：自启脚本会在开桥接之前先装载它（顺序重要 ——
    open_mainfile 会清空 bpy.app.timers，先开桥接后装载，pump 就白注册了）。
    已有实例在跑时这里直接返回 `reused=True`，由调用方转成 `open_blend`（不重启 Blender）。
    """
    async with LAUNCH_LOCK:
        started = time.monotonic()
        existing = await probe_bridge(host, port)
        if existing is not None:
            return {
                "reused": True,
                "launched": False,
                "port": port,
                "addon_version": existing.get("version"),
                "protocol": existing.get("protocol"),
                "elapsed_ms": round((time.monotonic() - started) * 1000.0, 1),
                "note": "复用现有实例：端口上已经有桥接在跑，没有重复启动 Blender",
            }

        candidates = detect_blender([blender_arg] if blender_arg else None)
        if not candidates:
            raise RuntimeError(
                "没有找到 blender.exe。open_blender 不查 PATH，请设置环境变量 BLENDER_EXE，"
                "或把 Blender 放进仓库上层的 Tools\\Blender-*\\ 目录、Program Files\\Blender Foundation\\。"
            )
        blender = candidates[0]

        installed = installed_extension_versions()
        install_info = "skipped"
        if version not in installed:
            zip_path, built = await asyncio.to_thread(ensure_extension_zip, blender["path"], version)
            detail = await asyncio.to_thread(install_extension, blender["path"], zip_path)
            install_info = f"installed {version}（{'新打包' if built else '用现成 zip'}：{zip_path.name}；{detail}）"
            installed = installed_extension_versions()  # 装完再扫一次，报告里给的是装完的状态

        script = write_autostart_script(port, file)
        launched = await asyncio.to_thread(launch_blender, blender["path"], script, port)
        try:
            hello = await wait_for_hello(host, port, timeout, process_pid=launched["pid"])
        except (TimeoutError, RuntimeError) as exc:
            tail = await asyncio.to_thread(tail_log, launched["log"])
            raise RuntimeError(
                f"{exc}｜blender={blender['path']}（来源：{blender['source']}）"
                f" pid={launched['pid']} script={script} 日志={launched['log']}"
                f"{'｜日志尾部：' + tail if tail else ''}"
            ) from exc

        opened: dict[str, Any] | None = None
        if file:
            # 自启脚本已经装载过；这里再从桥接问一次，把「装的是不是那个文件」当证据回给调用方
            opened = await asyncio.to_thread(_probe_open_state, host, port, file, launched["log"])

        return {
            "reused": False,
            "launched": True,
            "blender": blender["path"],
            "blender_source": blender["source"],
            "pid": launched["pid"],
            "port": port,
            "addon_version": hello.get("version"),
            "protocol": hello.get("protocol"),
            "elapsed_ms": round((time.monotonic() - started) * 1000.0, 1),
            "extension_install": install_info,
            "autostart_script": str(script),
            "log": launched["log"],
            "installed_extension_versions": installed,
            "requested_file": file or None,
            "open_blend": opened,
            "auto_close": False,
            "note": "Blender 保持打开，本工具不会关闭它；用完请自己关",
        }


def _main() -> int:  # 手工排查用：python -m blender_mcp_bridge_mcp.launcher
    import argparse

    parser = argparse.ArgumentParser(description="探测 Blender / 拉起桥接（调试用）")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--blender", default=None)
    args = parser.parse_args()
    print(json.dumps(detect_blender([args.blender] if args.blender else None), ensure_ascii=False, indent=2))
    from . import __version__

    try:
        result = asyncio.run(
            open_blender("127.0.0.1", args.port, __version__, args.timeout, args.blender)
        )
    except Exception as exc:  # noqa: BLE001
        print(f"失败：{exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
