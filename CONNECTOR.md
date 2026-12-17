# 连接豆包客户端（自定义连接器 · STDIO）

豆包客户端的「新建自定义连接器」支持 **STDIO**：直接拉起本地进程，不需要 HTTP、不需要公网地址。
本项目的传输层就定在 stdio（宿主页面只是给人看的观察窗，不是连接器入口）。

## 填什么

| 字段 | 值 |
| --- | --- |
| 名称 | `Blender MCP Bridge`（随便起，自己认得就行） |
| 传输类型 | **STDIO** |
| 命令 | `<仓库根>\mcp_server\.venv\Scripts\python.exe` —— 必须写**绝对路径**，且指向 venv 里的 python |
| 参数 | `-X utf8 -m blender_mcp_bridge_mcp.server --bridge-port 8765 --web-port 8766` |
| 环境变量 | 一般留空。需要时：`PYTHONIOENCODING=utf-8`、`PYTHONUNBUFFERED=1` |

参数说明：

- `-X utf8`：客户端那一半的编码保险。server 启动时已把 stdin/stdout 改成 UTF-8，
  但两端都钉死最省事（不带它、对端又跟 Windows 代码页走时，中文对象名会变成 `��Ƥ����`）。
- `--bridge-port 8765`：Blender 插件里的桥接端口，默认就是它，改了这边也要跟着改。
- `--web-port 8766`：宿主页面端口。**不要**加 `--no-web`，否则浏览器看不到实时视口。
- **不要**加 `--allow-execute-code`，那会打开执行任意 Python 的开关，默认关着是有意的。

> `0.3.1` 起新增了 `open_blender` 工具，**连接器不需要为此加任何参数**：它用的是上面这几个参数
> 推导出的端口（`--bridge-port`）和本机探测到的 blender.exe。想指定某个 Blender，设环境变量
> `BLENDER_EXE` 即可（不设就依次找仓库上层 `Tools\Blender-*` 与 Program Files）。
> 它只会把 Blender 叫起来，**不会替你关掉**。

> venv 的位置注意：它在 `mcp_server\` 下面（`mcp_server\.venv\Scripts\python.exe`），
> 不在仓库根目录。写 `.\venv\...` 会报「找不到文件」。

## 首次保存提示「运行失败」

第一次保存连接器时，客户端会试着拉起进程并握手，**经常报一次「运行失败」**——原因通常是
第一次拉起时 venv 里的包还在初始化，或者端口上残留着上一个进程。

处理：去**连接器列表**里点这个连接器的「**重新启动**」，再等几秒。通常第二次就正常。
连着失败两次以上再查：命令是不是绝对路径、解释器里 `pip show mcp` 在不在、8765 端口有没有被占。

## 验收三步

1. **传输通不通**：连接器刚保存/重启后，先让 Agent 调 `bridge_status`。
   此时 `connected` 应该还是 `false`（Blender 插件没启动，这是**正常**的）——
   能看到这份返回，就说明 stdio 握手和工具调用这条路是通的。
2. **桥接通不通**：打开 Blender，3D 视图按 `N` → 侧栏 **MCP Bridge** → 点「启动桥接」。
   再调一次 `bridge_status`，`connected` 应变成 `true`，`addon.version` 与 `server_info.version`
   都是当前版本（`0.3.1`）。两边不一致 = 装的不是新版，去 `编辑 > 偏好设置 > 扩展` 核对。
3. **中文不乱码**：让 Agent 建一个中文名物体（例如「顽皮少年」），再 `list_objects` 读回来，
   名字要逐字等于「顽皮少年」。看到 `??`、`��`、`\u` 转义，就是编码没对上——
   检查参数里有没有 `-X utf8`，环境变量里有没有把 `PYTHONIOENCODING` 设成 cp936。

三步都过，才算连接器可用。之后浏览器打开 `http://127.0.0.1:8766/` 就能看到实时视口。
