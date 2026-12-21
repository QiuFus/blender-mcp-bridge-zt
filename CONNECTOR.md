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
- 要用 `save_blend` / `export_glb` 存盘导出，得加 `--allow-save-root <绝对目录>`（可多次），
  例如 `--allow-save-root D:\models\out`。不加也能用其它工具，
  但这两个会直接报 `NO_SAVE_ROOT` 告诉你缺什么；白名单外的路径、带 `..` 的路径、
  后缀不对的路径一律拒绝（`PATH_NOT_ALLOWED` / `BAD_REQUEST`）。
  **`open_blend`（装载已有 `.blend`）也吃同一份白名单** —— 读和写是一个门；想让它能打开
  某个目录里的文件，就把那个目录加进 `--allow-save-root`，不要指望它读全盘。
- `--no-human-gate`：**不用加**。默认开着两道闸 —— 有待读补充指令时拒绝写操作（每一拍都拦），
  以及其它工具第一次调用被挡一拍；这是给你兜底的那道闸，只有在你明确不想要它时才加这个参数关掉。
- `--inbox-file <路径>`：**一般不用加**。补充指令的收件箱落在
  `%LOCALAPPDATA%\blender_mcp_bridge\inbox.json`，连接器重启后未读还在。只有想让多个会话共用
  同一份未读、或者想换存放位置时才写它。

> `0.3.1` 起新增了 `open_blender` 工具，**连接器不需要为此加任何参数**：它用的是上面这几个参数
> 推导出的端口（`--bridge-port`）和本机探测到的 blender.exe。想指定某个 Blender，设环境变量
> `BLENDER_EXE` 即可（不设就依次找仓库上层 `Tools\Blender-*` 与 Program Files）。
> 它只会把 Blender 叫起来，**不会替你关掉**。
>
> `0.8.0` 起 `open_blender(file="…")` 可以冷启动就带一个 `.blend`（文件同样要在
> `--allow-save-root` 里）；Blender 已经在跑时会转成 `open_blend`，**不重启**那个实例。
>
> `0.8.0` 的建模面也扩了：`create_primitive` 多了 cone / icosphere / circle 与按类型参数
> （旧调用不传参数结果不变），`add_modifier` 多了 decimate / bevel，新增 `set_shading`
> （自动平滑在 5.3.1 里落的是 `Smooth by Angle` 修改器）。
>
> `0.9.0` 起能批量组装：`delete_object` 增加 `names`（1–500 条，和 `name` 二选一，一次只压一次
> undo，部分不存在不整体失败）；新增 `duplicate_object` / `rename_object` / `select_objects` /
> `set_parent`；`set_object_transform` 增加 `relative=false` 参数（位置相加、旋转按**对象局部轴**
> 加增量、缩放逐轴相乘）。旋转口径统一：`rotation_euler` **是弧度**，要度数用 `rotation_deg`
> （两者只能给一个），绝对/相对都适用，返回 `rotation_input` 标明 `deg` / `rad`。
> `0.9.1` 修正：0.9.0 的 relative 曾按度解析，现改为弧度，与绝对对齐。
>
> `0.9.3` 起：`add_modifier` 的 `type` 多了 `boolean`（`operation` / `solver` / `object` /
> `use_self` / `use_hole_tolerant`；只挂修改器不 apply，`FAST` 在 5.3.1 里映射成原生 `FLOAT`）；
> 新增写工具 `set_visibility`（原生 `hide_viewport` / `hide_render`，不是 `hide_set()`；`name` 或
> `names` 1–500 条）；新增**只读**工具 `set_view`（front/back/left/right/top/bottom，后台模式报
> `NO_VIEWPORT`，不改场景、不置脏）。
>
> `0.9.3` 起：新增写工具 `remove_modifier`（删单个修改器，名不存在时报 `NOT_FOUND` 并回显现有列表）；
> `set_modifier_param` 对任意修改器开放 `show_viewport` / `show_render` 两个 bool 开关（临时停用，
> 不能上移/下移，也不 apply）；`set_view` 扩展任意机位：`azimuth` / `elevation` / `distance` 三个
> **必须一起给**（角度单位是度，`azimuth=0` 朝 -Y，`elevation` 正值抬高俯视），`target` 可选
> （对象名或 `[x,y,z]`；缺省取全部 MESH 包围盒中心），与 `preset` 互斥；新增**只读**工具
> `set_viewport_shading`（`light` = STUDIO/MATCAP/FLAT、`color_type`、`show_cavity` /
> `show_shadows` / `show_specular_highlight`，至少给一个，只改视口显示）。两个视口工具在后台模式
> 统一报 `NO_VIEWPORT`，都不改场景、不置脏。

> venv 的位置注意：它在 `mcp_server\` 下面（`mcp_server\.venv\Scripts\python.exe`），
> 不在仓库根目录。写 `.\venv\...` 会报「找不到文件」。

## 同时开多个会话（多开推荐参数）

默认端口是 8765（桥接）与 8766（宿主页面），**两个连接器/两个客户端同时跑就会撞**。
每个会话给一份独立端口即可，两边互不干扰：

```text
会话 A: -X utf8 -m blender_mcp_bridge_mcp.server --bridge-port 8775 --web-port 8776 --allow-save-root <目录>
会话 B: -X utf8 -m blender_mcp_bridge_mcp.server --bridge-port 8785 --web-port 8786 --allow-save-root <目录>
```

两个会话都想看到同一批补充指令时，再给**同一个** `--inbox-file`（默认路径不带参数就已经是共享的，
因为两边都落在 `%LOCALAPPDATA%\blender_mcp_bridge\inbox.json`）；想让它们各管各的，就各写一个不同的文件。

注意三点：

- **`--bridge-port` 必须和 Blender 插件侧栏里填的端口一致**。插件一次只服务一个端口，
  所以多开的正确姿势是「每个 Blender 实例配一个端口」，不是两个 server 抢同一个 8765。
- 宿主页面端口被别的进程占着时，server 不会崩，而是把这个错误写进 `bridge_status` 的
  `host_page_error` 字段（并非只打一行 stderr 让人看不见）——看到它就换个 `--web-port`。
- 只想接 MCP、不看页面：加 `--no-web`，这时**完全不占用** 8766，`bridge_status` 的
  `host_page_error` 为 `null`。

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
   都是当前版本（`0.9.3`）。两边不一致 = 装的不是新版，去 `编辑 > 偏好设置 > 扩展` 核对。
3. **中文不乱码**：让 Agent 建一个中文名物体（例如「顽皮少年」），再 `list_objects` 读回来，
   名字要逐字等于「顽皮少年」。看到 `??`、`��`、`\u` 转义，就是编码没对上——
   检查参数里有没有 `-X utf8`，环境变量里有没有把 `PYTHONIOENCODING` 设成 cp936。

三步都过，才算连接器可用。之后浏览器打开 `http://127.0.0.1:8766/` 就能看到实时视口。
