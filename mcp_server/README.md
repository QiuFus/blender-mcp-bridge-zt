# blender-mcp-bridge · MCP Server

把外部 AI Agent 接到 Blender 里的 MCP Bridge 扩展上。传输走 stdio，`pyproject.toml` 里声明的 `readme` 指向本文件。

## 安装

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
```

装完 `-m blender_mcp_bridge_mcp.server` 在任意工作目录都能启动——连接器/客户端拉起子进程时通常不保证 cwd，
只靠 cwd 能导入的写法在别人的机器上必然失败。

## 启动

```powershell
<本项目>\.venv\Scripts\python.exe -m blender_mcp_bridge_mcp.server
```

默认连 `127.0.0.1:8765`，并在 `127.0.0.1:8766` 起宿主页面（`--no-web` 可关）。

前提：Blender 已打开，侧边栏 MCP Bridge 面板点了「启动桥接」。
