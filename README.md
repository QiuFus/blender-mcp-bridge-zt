# Blender MCP Bridge

给外部 AI Agent 用的 Blender 桥接：**边建模边看视口**，并且能随时**暂停交接**。

当前进度：**阶段 1（只读链路）已完成** —— 场景查询、视口抓帧、低帧率实时推流、最小宿主页面。
暂停状态机与写操作门控（`AI_PAUSED` / `get_human_changes`）在阶段 2、3 实现，接口已预留在
`mcp_server/blender_mcp_bridge_mcp/state_machine.py`。

## 已验证范围

| 项 | 状态 |
| --- | --- |
| Blender 5.3.1（Windows，图形界面） | **已实测**：抓帧、推流、场景查询、MCP 工具调用全部通过 |
| Blender 4.2 / 4.5 LTS | 只是 `blender_version_min = 4.2.0` 的声明，**没有实测过** |
| macOS / Linux | 未测 |
| Python（MCP Server） | 3.11 实测通过；`pyproject.toml` 要求 >=3.10 |

安装前请按上表理解兼容性：本仓库在 5.3.1 上验证，4.2 上若报错欢迎带 traceback 提 issue。

## 组成

```
blender_mcp_bridge/          Blender 扩展（manifest + 插件代码）
  blmcp/                     内核：协议、主线程调度、抓帧、操作、TCP 服务
  ui/panel.py                3D 视图侧边栏面板
mcp_server/                  MCP Server（Python，stdio 传输）
  blender_mcp_bridge_mcp/    client / 状态机 / 宿主页面 / 工具定义
  blender_mcp_bridge_mcp/host/index.html   最小宿主页面
tests/                       冒烟测试（后台、MCP、GUI 抓帧）
check.ps1                    一键自检
```

数据流：

```
Blender 插件（TCP 127.0.0.1:8765，JSON 行协议）
        ▲ 请求/帧
        │
MCP Server（stdio 对接 Agent；本地 HTTP 8766 把帧转成 SSE）
        │
宿主页面 http://127.0.0.1:8766/    ← 浏览器看实时视口、发补充指令
```

## 安装插件

先打包，再装进 Blender（扩展形式，Blender 4.2+）：

```powershell
# 在仓库根目录
& "<Blender 安装目录>\blender.exe" --command extension build --source-dir blender_mcp_bridge
& "<Blender 安装目录>\blender.exe" --command extension install-file -r user_default .\blender_mcp_bridge-0.1.0.zip
```

装好后在 Blender 里：`编辑 > 偏好设置 > 扩展` 确认 **Blender MCP Bridge** 已启用；
3D 视图按 `N` → 侧栏 **MCP Bridge** → 点「启动桥接」。默认端口 8765。

## 安装 MCP Server

```powershell
cd mcp_server
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
```

> Windows 上用系统 Python（3.10+）建 venv；不要用某些软件自带的便携 Python，
> 它的依赖会随运行环境消失。

在 MCP 客户端里登记（以 stdio 为例，路径换成你的实际位置）：

```json
{
  "mcpServers": {
    "blender": {
      "command": "<仓库路径>\\mcp_server\\.venv\\Scripts\\python.exe",
      "args": ["-m", "blender_mcp_bridge_mcp.server", "--bridge-port", "8765", "--web-port", "8766"]
    }
  }
}
```

启动后浏览器打开 `http://127.0.0.1:8766/` 就能看实时视口。不想起宿主页面加 `--no-web`。

## 可用工具（阶段 1）

| 工具 | 作用 | 性质 |
| --- | --- | --- |
| `bridge_status` | 连接状态、端口、插件版本、暂停相位 | 只读 |
| `scene_sync` | 读取场景完整状态（恢复后必须先调） | 只读 |
| `list_objects` | 列对象，可按类型过滤 | 只读 |
| `get_object` | 单个对象的变换、材质、修改器、网格统计 | 只读 |
| `get_viewport_snapshot` | 按需抓一张高分辨率视口快照（JPEG） | 只读 |
| `get_pause_state` | 查询暂停相位 | 只读 |
| `get_human_instructions` | 取走宿主页面输入的补充指令 | 只读 |

## 实时预览怎么工作

- 只有宿主页面**有人打开**时，MCP Server 才让 Blender 开始推流（`subscribe`），关掉就停，
  不空转渲染。
- 默认 640×480、5 fps；抓帧保持视口宽高比，只缩不放（例如 16:9 视口输出 640×360）。
- 抓帧全部在 Blender 主线程做，实测单帧约 90 ms（渲染 39 ms + 存图 45 ms），
  后台线程只负责网络收发，不碰 `bpy` 写操作。
- 抓帧期间会临时改写场景渲染分辨率，抓完立刻还原；副作用是把 `.blend` 标记为已修改。

## 自检

```powershell
.\check.ps1                       # 只跑后台测试（不弹窗）
.\check.ps1 -Gui                  # 额外跑 GUI 抓帧验证，会短暂打开一个 Blender 窗口
.\check.ps1 -Blender "C:\path\to\blender.exe"   # 自动探测不到时才需要
```

`check.ps1` 依次校验：manifest、代码可编译、Blender 后台协议冒烟、MCP 工具冒烟（对着假桥接跑，
不需要 Blender）、大帧回归（用 `BridgeClient` 收一帧 > 64 KiB 的图，防止 asyncio 行上限把读循环
打死），全部通过才返回 0。

脚本本身兼容 Windows PowerShell 5.1 与 PowerShell 7，文件存为 UTF-8 带 BOM；调用 Blender /
Python 时统一走临时文件收口，不受子进程 stderr 影响。

**Blender 自动探测**（任一条命中就用，不需要配 PATH、不需要装进 Program Files）：

1. `-Blender` 参数
2. 环境变量 `BLENDER_EXE`
3. PATH 里的 `blender`
4. 本仓库及其上 5 层父目录下的 `Tools\Blender-*\blender.exe`（便携安装惯例，多个版本取最新的）
5. Windows 常规位置 `C:\Program Files\Blender Foundation\Blender*\blender.exe`
6. macOS / Linux 常见路径（`/Applications/Blender.app/...`、`/usr/bin/blender`、`/snap/bin/blender` 等）

**Python 自动探测**：`-Python` 参数 → `mcp_server\.venv` → PATH 里的 `python` → `py` 启动器。
前两步用于跑 MCP 冒烟；如果选中的解释器里没有 `mcp` 包，第 6 步会直接给出建 venv 的命令。

## 协议（插件 ↔ MCP Server）

TCP，一行一条 JSON：

```json
{"id": 1, "op": "get_scene_state", "params": {}}
{"id": 1, "ok": true, "result": {...}}
{"id": 1, "ok": false, "error": {"code": "NO_VIEWPORT", "message": "..."}}
```

服务端主动推的帧是 `{"event": "frame", "seq": 12, "data": {...}, "pause": {...}}`。
错误码目前有 `BAD_REQUEST` / `UNKNOWN_OP` / `NOT_FOUND` / `NO_VIEWPORT` / `CAPTURE_FAILED` /
`TIMEOUT` / `TOO_LARGE` / `INTERNAL`。

## 路线图

- 阶段 2：暂停状态机（`RUNNING → PAUSE_REQUESTED → PAUSED`）、写操作门控 `AI_PAUSED`、
  `execute_blender_code`
- 阶段 3：人工修改同步 `get_human_changes`、恢复后强制 `scene_sync`
- 阶段 4：视口内状态条（IDLE / RUNNING / PAUSED）与一键暂停

## 许可

GPL-3.0-or-later。Blender 插件需与 Blender 本体许可兼容。
