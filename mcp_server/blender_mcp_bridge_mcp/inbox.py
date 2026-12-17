"""补充指令收件箱：落盘 + 跨进程文件锁。

为什么要落盘：连接器（MCP Server）是随客户端会话起的进程，一重启内存里的未读就全没了，
用户以为发出去了、其实没送到。这里把指令写到 `--inbox-file` 指定的 JSON，
起进程时读回，push / peek / drain / mark_seen 全部走同一次加锁读写。

锁用系统级 advisory lock（Windows `msvcrt.locking`、POSIX `fcntl.flock`），
两个实例共用一个文件时也不会互相截断成半个 JSON。写入先写临时文件再 `os.replace`，
保证读的一方永远看到完整文件。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = 1


def default_inbox_path() -> Path:
    """`%LOCALAPPDATA%\\blender_mcp_bridge\\inbox.json`；没有 LOCALAPPDATA 时退到家目录。

    `BLMCP_INBOX_FILE` 可以整份覆盖（自检靠它把收件箱指到临时目录，别碰真实的未读）。
    """
    override = os.environ.get("BLMCP_INBOX_FILE")
    if override:
        return Path(override)
    base = os.environ.get("LOCALAPPDATA")
    root = Path(base) if base else Path.home() / ".local" / "share"
    return root / "blender_mcp_bridge" / "inbox.json"


@contextmanager
def _file_lock(lock_path: Path):
    """跨进程互斥。拿不到锁也不能把进程带走 —— 退化成「只写不锁」并打一行 stderr。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = None
    locked = False
    try:
        handle = open(lock_path, "a+b")
        if os.name == "nt":  # pragma: no cover - 只在 Windows 上走这支
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:  # pragma: no cover
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        locked = True
    except OSError as exc:
        print(f"[blender-mcp-bridge] 收件箱加锁失败，退化为不加锁：{exc}", file=sys.stderr, flush=True)
    try:
        yield
    finally:
        if handle is not None:
            try:
                if locked:
                    if os.name == "nt":  # pragma: no cover
                        import msvcrt

                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:  # pragma: no cover
                        import fcntl

                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            handle.close()


class Inbox:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else default_inbox_path()
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        # 同一进程里 HTTP 线程与 asyncio 线程都会进来，先加一层线程锁
        self._thread_lock = threading.Lock()

    # ---- 读写 ---------------------------------------------------------------
    def _empty(self) -> dict:
        return {"schema": SCHEMA, "next_id": 1, "items": []}

    def _load(self) -> dict:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return self._empty()
        except OSError as exc:
            print(f"[blender-mcp-bridge] 读收件箱失败，当空处理：{exc}", file=sys.stderr, flush=True)
            return self._empty()
        try:
            data = json.loads(raw or "{}")
        except ValueError:
            # 文件坏了也不能让工具全挂：留个备份再当空处理
            try:
                self.path.replace(self.path.with_suffix(".corrupt"))
            except OSError:
                pass
            return self._empty()
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            return self._empty()
        data.setdefault("schema", SCHEMA)
        data.setdefault("next_id", 1)
        return data

    def _store(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        fd, temp = tempfile.mkstemp(prefix="inbox_", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(temp, self.path)
        except OSError:
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise

    def _read(self) -> dict:
        with self._thread_lock, _file_lock(self.lock_path):
            return self._load()

    def _mutate(self, mutate) -> dict:
        """加锁读 → 改 → 写，返回改完的数据。"""
        with self._thread_lock, _file_lock(self.lock_path):
            data = self._load()
            mutate(data)
            self._store(data)
            return data

    # ---- 对外 API -----------------------------------------------------------
    def push(self, text: str, source: str = "host") -> dict:
        item = {"id": 0, "text": text, "at": time.time(), "seen_at": 0.0, "source": source}
        state: dict = {}

        def _apply(data: dict) -> None:
            item["id"] = int(data.get("next_id") or 1)
            data["next_id"] = item["id"] + 1
            data["items"].append(item)
            state.update(item)

        self._mutate(_apply)
        return state

    def peek(self) -> list[dict]:
        return list(self._read().get("items") or [])

    def drain(self) -> list[dict]:
        items: list[dict] = []

        def _apply(data: dict) -> None:
            items.extend(list(data.get("items") or []))
            data["items"] = []

        self._mutate(_apply)
        return items

    def mark_seen(self, ids: list[int] | None = None) -> float:
        """把「第一次出现在某次工具返回」的时间记下来，返回最近一条的 seen_at。

        只在确实有没记过的条目时才写文件，避免每次工具返回都落一次盘。
        """
        stamp = time.time()
        latest = 0.0
        touched = False

        def _apply(data: dict) -> None:
            nonlocal latest, touched
            for item in data.get("items") or []:
                if not item.get("seen_at") and (ids is None or int(item.get("id") or 0) in ids):
                    item["seen_at"] = stamp
                    touched = True
                latest = max(latest, float(item.get("seen_at") or 0))

        if not self._read().get("items"):
            return 0.0
        self._mutate(_apply)
        return latest

    def stats(self) -> dict:
        items = self.peek()
        return {
            "pending": len(items),
            "pending_since": float(items[0]["at"]) if items else 0.0,
            "seen_at": max((float(item.get("seen_at") or 0) for item in items), default=0.0),
        }
