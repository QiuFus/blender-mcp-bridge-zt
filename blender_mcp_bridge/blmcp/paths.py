"""输出路径白名单。

MCP 服务能把场景写成文件，等于给了「往磁盘任意位置写」的口子，所以路径必须被限制在
用户显式声明的根目录里。这里只做纯字符串/路径运算，**不 import bpy**，方便在没有
Blender 的环境里直接跑单测。

拒绝的三类情况（顺序固定，报错文案也要稳定，自检会断言）：

1. 不是绝对路径（相对路径的落点取决于启动目录，不可控）；
2. 路径里出现 `..` 段（即便算下来还在白名单内也拒 —— 这是最容易绕过检查的写法）；
3. 规范化之后落在所有白名单根目录之外（用 realpath 比较，挡住符号链接和大小写差异）；
4. 后缀不是要求的那个（`.blend` / `.glb`）。
"""

from __future__ import annotations

import os

# 错误码跟协议层其它错误码保持一致的风格
PATH_NOT_ALLOWED = "PATH_NOT_ALLOWED"
BAD_REQUEST = "BAD_REQUEST"
NOT_FOUND = "NOT_FOUND"


class PathRejected(ValueError):
    """路径不合规。`code` 直接进协议错误体，`message` 给人和模型看。"""

    def __init__(self, code: str, message: str, **extra) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra


def _normalized(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _has_parent_segment(path: str) -> bool:
    parts = path.replace("\\", "/").split("/")
    return any(part == ".." for part in parts)


def normalize_roots(roots) -> list[str]:
    """把白名单根目录规范化成 realpath 列表；非法项直接抛错，不静默丢弃。"""
    if not roots:
        raise PathRejected(
            BAD_REQUEST,
            "没有配置保存白名单：启动 MCP Server 时加 --allow-save-root <绝对目录>（可多次），"
            "只有这些目录下的路径才允许写文件",
        )
    result: list[str] = []
    for raw in roots:
        if not isinstance(raw, str) or not raw.strip():
            raise PathRejected(BAD_REQUEST, f"白名单项不是字符串：{raw!r}")
        if not os.path.isabs(raw):
            raise PathRejected(BAD_REQUEST, f"白名单项必须是绝对路径：{raw}")
        if not os.path.isdir(raw):
            raise PathRejected(BAD_REQUEST, f"白名单目录不存在：{raw}")
        real = os.path.realpath(raw)
        if real not in result:
            result.append(real)
    return result


def validate_output_path(path: str, roots, suffix: str) -> str:
    """校验并返回可用的绝对路径。不合格抛 `PathRejected`。"""
    if not isinstance(path, str) or not path.strip():
        raise PathRejected(BAD_REQUEST, "path 必须是非空字符串")
    path = path.strip().strip('"').strip("'")
    if not os.path.isabs(path):
        raise PathRejected(
            BAD_REQUEST,
            f"path 必须是绝对路径（收到 {path!r}）；相对路径的落点取决于启动目录，不允许",
        )
    if _has_parent_segment(path):
        raise PathRejected(
            BAD_REQUEST, f"path 里不允许出现 .. 段（收到 {path!r}），请直接写最终绝对路径"
        )
    wanted = suffix.lower()
    if not path.lower().endswith(wanted):
        raise PathRejected(BAD_REQUEST, f"path 必须以 {suffix} 结尾（收到 {path!r}）")

    real_roots = normalize_roots(roots)
    directory = os.path.dirname(path)
    if not os.path.isdir(directory):
        raise PathRejected(
            BAD_REQUEST, f"目标目录不存在：{directory}（本工具只写文件，不替你建目录）"
        )
    candidate = os.path.join(os.path.realpath(directory), os.path.basename(path))
    candidate_norm = os.path.normcase(candidate)
    for root in real_roots:
        root_norm = os.path.normcase(root)
        try:
            if os.path.commonpath([candidate_norm, root_norm]) == root_norm:
                return candidate
        except ValueError:  # 跨盘符等无法比较的情况按「不在白名单」处理
            continue
    raise PathRejected(
        PATH_NOT_ALLOWED,
        f"{candidate} 不在保存白名单里；当前允许的根目录：{real_roots}",
        allowed_roots=real_roots,
    )


def validate_load_path(path: str, roots, suffix: str = ".blend") -> str:
    """校验「要装载的文件」路径，规则与写出**同一套白名单**。

    读文件为什么不放宽：能读全盘就等于把用户的机器摊开给模型看。装载也只能落在
    用户显式声明过的根目录里（`--allow-save-root`），否则 `open_blend` 等于开放的任意读。

    比写出多一条、少两条：
    - 多：文件必须存在（写出是「文件还不存在」，装载反过来）；
    - 少：不要求父目录可写、不建目录。

    顺序与 `validate_output_path` 一致，报错文案也保持稳定（自检会断言）。
    """
    if not isinstance(path, str) or not path.strip():
        raise PathRejected(BAD_REQUEST, "path 必须是非空字符串")
    path = path.strip().strip('"').strip("'")
    if not os.path.isabs(path):
        raise PathRejected(
            BAD_REQUEST,
            f"path 必须是绝对路径（收到 {path!r}）；相对路径取决于 Blender 的工作目录，不允许",
        )
    if _has_parent_segment(path):
        raise PathRejected(
            BAD_REQUEST, f"path 里不允许出现 .. 段（收到 {path!r}），请直接写最终绝对路径"
        )
    wanted = suffix.lower()
    if not path.lower().endswith(wanted):
        raise PathRejected(BAD_REQUEST, f"path 必须以 {suffix} 结尾（收到 {path!r}）")
    if not os.path.isfile(path):
        raise PathRejected(
            NOT_FOUND, f"文件不存在：{path}（装载只能打开已经存在的 {suffix} 文件）"
        )

    real_roots = normalize_roots(roots)
    candidate = os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))
    candidate_norm = os.path.normcase(candidate)
    for root in real_roots:
        root_norm = os.path.normcase(root)
        try:
            if os.path.commonpath([candidate_norm, root_norm]) == root_norm:
                return candidate
        except ValueError:
            continue
    raise PathRejected(
        PATH_NOT_ALLOWED,
        f"{candidate} 不在白名单里；装载与写出受同一套 --allow-save-root 约束，当前允许的根目录：{real_roots}",
        allowed_roots=real_roots,
    )
