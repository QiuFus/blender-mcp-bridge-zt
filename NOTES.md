# 开发笔记（坑）

写给下一个改这个插件的人。踩过的都记在这里，别重复踩。

## Blender 抓帧

- **`bpy.ops.render.opengl` 没有 `filepath` 参数**（4.2 与 5.3 都没有），只能用
  `view_context=True` 渲染到 `Render Result`，再 `Image.save_render(path)` 落盘。
- **`save_render` 用的是「场景渲染分辨率」**，不是视口尺寸。所以抓帧期间要临时把
  `scene.render.resolution_x/y` 改成目标尺寸（`resolution_percentage=100`），抓完立刻还原。
  忘记还原会改掉用户的输出设置。
- **`Render Result.size` 首帧可能是 `(0, 0)`**，此时 `save_render` 其实仍能写出完整图像。
  不要用 `.size` 判失败，用「文件存在且字节数 > 0」。
- 抓帧会临时动 `image_settings.file_format/quality`，同样要还原。
- 抓帧必然把 `.blend` 标成已修改（`bpy.data.is_dirty = True`），这是预期副作用。
- 后台模式（`blender -b`）没有 window / area，抓帧一定失败，统一返回 `NO_VIEWPORT`。
  `tests/smoke_bridge.py` 就是靠这条断言来验证错误码的。

## 主线程与并发

- `bpy` 只能在主线程碰。网络线程通过 `blmcp/dispatcher.py` 的队列把可调用对象交给
  `bpy.app.timers`（20 ms 一拍，每拍最多占用 8 ms）。
- `-b` 模式下 timers 不会跑，测试必须手动 `addon.pump()` 喂队列。
- 抓帧是同步操作，5 fps 时每帧约 90 ms，占主线程约 45%，再往上加帧率会明显拖慢交互。

## MCP SDK（2.x）

- 2.x 把 `FastMCP` 改名成 `MCPServer`：`from mcp.server.mcpserver import MCPServer, Image`。
  网上大量教程还是 1.x 的 `mcp.server.fastmcp`，直接照抄会 `ModuleNotFoundError`。
- 工具里**抛普通异常**会变成 `UnexpectedToolError`（消息被吞成 "Error executing tool X"）。
  要拿到结构化错误必须 `raise ToolError("AI_PAUSED: ...")`，客户端才会看到 `isError` 且消息完整。
- 返回图片用 `Image(data=..., format="jpeg")`，客户端收到 `type == "image"`。

## 依赖与解释器

- MCP Server 的 venv 用系统 Python 3.11 建，**不要用 PATH 里排第一的便携 Python**，
  它的 site-packages 会随运行环境消失。
- 本机 pip 默认指向内网索引，域名解析不通时会一直 retry；装包时显式
  `--index-url https://pypi.org/simple/` 更省事。

## 4.2 兼容性（未实测，改动时重点看这几处）

声明 `blender_version_min = "4.2.0"`，但只在 5.3.1 跑过。下面这些 API 是 4.2 上需要复核的：

- `bpy.context.temp_override(window=, area=, region=)`
- `bpy.ops.render.opengl(view_context=True)`
- `Image.save_render(path, scene=)`
- `bpy.app.timers.register(..., persistent=True)` / `is_registered`
- 扩展 manifest 的 `[permissions] network` 字段（4.2 起支持，但键名大小写有变过）

有 4.2 环境时优先跑 `.\check.ps1 -Gui -Blender "<4.2 的 blender.exe>"`。

## 端口

- 8765：插件侧桥接（只绑 127.0.0.1）
- 8766：宿主页面（只绑 127.0.0.1）
- 自检占用 8791 / 8792 / 8799 / 8801，正常使用不会冲突

## stdio 传输的红线

- **stdout 是 JSON-RPC 独占的**。MCP Server 里任何 `print()` 默认都走 stdout，混一行进去
  客户端的 `jsonrpc_message_adapter.validate_json` 就会失败，报
  `Failed to parse JSONRPC message from server`。日志一律 `print(..., file=sys.stderr)`（见
  `server.py` 的 `log()`）。
- 这个错在 PowerShell 7 下只是 stderr 里一条警告，脚本照常过；在 **Windows PowerShell 5.1** 下
  会被 `$ErrorActionPreference = 'Stop'` 升级成 `NativeCommandError` 终止整步 —— 也就是
  “7 过了 5.1 挂”，排查时先看是不是这个。

## check.ps1 的两条硬约束

- **必须存成 UTF-8 带 BOM**。5.1 对无 BOM 文件按 ANSI(GBK) 读，中文注释会把引号吃掉，直接
  `The string is missing the terminator`。改完脚本请确认前三字节是 `EF BB BF`。
- **调用原生程序一律走 `Invoke-Capture`**（内部 `*> $tmpfile`）。直接
  `(& $exe ... 2>&1 | Out-String)` 在 5.1 下会被子进程的 stderr 打断。

## 大帧回归

`tests/client_frame_test.py` 用 `fake_bridge.py --frame-bytes 200000` 造出约 200 KB 的帧，
经由 `BridgeClient` 收帧，断言 base64 长度 > 64 KiB，并额外用 `limit=65536` 的裸
`StreamReader` 做灵敏度对照（必须抛 `ValueError`），确保这条用例真能抓到行上限的问题。
它不是可有可无的：GUI 用例走裸 socket，永远碰不到 `BridgeClient` 的读循环。
