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
- 自检占用 8791 / 8792 / 8793 / 8794 / 8795 / 8796 / 8797 / 8798 / 8799 / 8801，正常使用不会冲突
  （8797 建模工具、8798 中文往返、8796 open_blender；各自「默认优先、占用则顺延」）
- `--web-port` 早先静默失效（永远监听 8766），已修：`main()` 里回填 `HOST_WEB.port`。
  自检第 9 步用 8795 起宿主页面，端口若又被忽略会立刻连不上而 FAIL

## stdio 传输的红线

- **stdout 是 JSON-RPC 独占的**。MCP Server 里任何 `print()` 默认都走 stdout，混一行进去
  客户端的 `jsonrpc_message_adapter.validate_json` 就会失败，报
  `Failed to parse JSONRPC message from server`。日志一律 `print(..., file=sys.stderr)`（见
  `server.py` 的 `log()`）。
- 这个错在 PowerShell 7 下只是 stderr 里一条警告，脚本照常过；在 **Windows PowerShell 5.1** 下
  会被 `$ErrorActionPreference = 'Stop'` 升级成 `NativeCommandError` 终止整步 —— 也就是
  “7 过了 5.1 挂”，排查时先看是不是这个。

## 编码：中文对象名与 cp936

- Windows 下 Python 的 `sys.stdin/stdout` 默认跟控制台代码页走（常见 **cp936**），而工具要收发
  「顽皮少年」这类中文名。server 的 `main()` 第一行调 `_force_utf8_stdio()`，把两个文本流
  `reconfigure(encoding="utf-8", errors="strict")`；横幅里会打印 `stdio=utf-8`，自检靠它断言。
- **删掉这层改写，自检端到端仍然会绿**：本仓库 `.venv` 里的 MCP SDK 在
  `mcp/server/stdio.py` 已经用 `_UnownedTextWrapper(stdin_buffer, encoding="utf-8")` 包住 fd 的
  二进制缓冲，客户端 `StdioServerParameters.encoding` 默认也是 `"utf-8"`。也就是说 SDK-to-SDK
  本来就强制 UTF-8，`reconfigure` 属于兜底层（防 SDK 版本回退、防直接写 `sys.stdout` 的路径）。
  负向证据因此落在两处：横幅变成 `stdio=gbk`（自检立刻红），以及**对端跟 cp936 走时**中文名
  整段变成 `��Ƥ����`（这正是 README 要求参数里带 `-X utf8` 的原因）。
- 断代码别用 `cp936`（那是代码页号，Python 认的编码名是 `gbk`）：`PYTHONIOENCODING=cp936` 时
  `sys.stdout.encoding` 打印出来是 `gbk`。
- `tests/utf8_stdio_test.py` 起 server 时**必须留一个空的 stdin 管道**。管道立刻 EOF，进程起来
  就退，横幅照打但端口没在听，后面连接会像是「端口不通」。

## 建模写操作（阶段 4 踩的）

- **`material.diffuse_color` 才是 Solid 模式的视口颜色**，节点里的 Base Color 只管渲染。
  只改节点颜色，Solid 模式下看着「什么都没变」——阶段 4 的 `set_material_color` 因此只写前者。
  实测落值：`(0.9, 0.45, 0.1)` 写进去读回来是 `[0.9, 0.45, 0.1, 1.0]`，视觉上橙色可见。
- **重名必须报错，不能让 Blender 自己加后缀**：`obj.name = "Cube"` 在已有 `Cube` 时会静默变成
  `Cube.001`，之后按名字找不到对象，比报错难查得多。`op_create_primitive` 先查 `bpy.data.objects`，
  赋值后再比对 `obj.name`，不一致就删掉新对象并报 `NAME_EXISTS`。
- **`bpy.data.materials.new(name)` 不会报重名，它会悄悄建 `name.001`**。用户连跑两次
  `set_material_color` 就发现场景里堆了 `验收蓝_zt`、`验收蓝_zt.001`。正确做法：先
  `bpy.data.materials.get(wanted)`，命中就复用（必要时重绑材质槽），没有才 `new()`；
  返回值用 `created` / `reused` / `rebound_to_slot` 说清这次到底干了什么。
- **删对象不删材质数据块**：`bpy.data.objects.remove()` 之后，材质还留在 `bpy.data.materials`
  里（可能被别的对象共用）。这是既定行为，README 已写明；要清得自己用 `execute_blender_code`。
- **修改器的默认名是 `type.title()`**（`SUBSURF` → `Subsurf`）。`set_modifier_param` 的
  `modifier` 参数要填这个名字而不是类型名；填 `Subdivision` 会 `NOT_FOUND`，报错里会列「现有：['Subsurf']」。
- 修改器参数只开放白名单（`MODIFIER_PARAMS`），未知键直接 `BAD_REQUEST` 并回 `supported` 列表；
  比「静默忽略」好排查得多。向量属性（`use_axis` 等）直接 `setattr(mod, key, tuple)` 就行。
- **Blender 5.x 的 `blender.exe` 可能是启动器**：`subprocess.Popen` 拿到的 pid 会在真正窗口出现前退出，
  `taskkill /PID <pid>` 会报 "There is no running instance"。要关实例按**端口占用者**找 pid
  （`netstat -ano | findstr :8765`），别只信记录下来的 pid。
- `extension install-file` 的输出最后一行常是 `[blender_mcp_bridge] 已注销`（因为命令会加载一次扩展再退出），
  不是安装结果；取结果要挑含 `install` 的那行。

## check.ps1 的两条硬约束

- **必须存成 UTF-8 带 BOM**。5.1 对无 BOM 文件按 ANSI(GBK) 读，中文注释会把引号吃掉，直接
  `The string is missing the terminator`。改完脚本请确认前三字节是 `EF BB BF`。
- **调用原生程序一律走 `Invoke-Capture`**（内部 `*> $tmpfile`）。直接
  `(& $exe ... 2>&1 | Out-String)` 在 5.1 下会被子进程的 stderr 打断。

## 暂停与写操作（阶段 2 踩的）

- **`bpy.ops.ed.undo()` 在 `-b` 下的可用性不可靠**：`undo.poll()` 恒为 False，直接调用
  有时抛 `Operator bpy.ops.ed.undo.poll() failed, context is incorrect`，有时却能成功；
  `undo_push()` 本身不报错。实测在「先 undo_push、再改属性、再 undo」的序列里能回滚成功，
  但**不能把它当成保证**。所以 `execute_code` 的回滚走「尽力 undo + 场景指纹验收」：
  指纹回到调用前才报 `rolled_back: true`。
- **undo 之后 `matrix_world` 可能是陈旧的**（即使调用过 `view_layer.update()`），拿它算指纹会
  把「已回滚」误判成「场景变了」。指纹只读 `location / rotation_euler / scale`。
- **写操作不能设超时**。超时放弃 + 服务端仍在执行 = 「以为没做，其实做了」。现在写调用一直等到
  结果；连接断了就用 `get_pause_state` 的 `last_write` 查真相。
- **`request_pause` 必须绕开主线程队列**，否则用户点了暂停还要排在正在跑的写操作后面，
  相位迟迟进不了 `PAUSE_REQUESTED`。它和 `get_pause_state` 都在桥接服务线程里直接回答。
- **`resume` 不进协议**。只要协议里有这个 op，Agent 就能自己解除暂停，那「人在环上」就是假的。
  它只作为插件内部函数存在，由侧边栏按钮调用。
- 相位是推出来的，不是存出来的：`pause_requested=True` 且 `inflight>0` → `PAUSE_REQUESTED`；
  `inflight==0` → `PAUSED`。这样两个状态天然可区分，不用额外维护状态机。

## 大帧回归

`tests/client_frame_test.py` 用 `fake_bridge.py --frame-bytes 200000` 造出约 200 KB 的帧，
经由 `BridgeClient` 收帧，断言 base64 长度 > 64 KiB，并额外用 `limit=65536` 的裸
`StreamReader` 做灵敏度对照（必须抛 `ValueError`），确保这条用例真能抓到行上限的问题。
它不是可有可无的：GUI 用例走裸 socket，永远碰不到 `BridgeClient` 的读循环。

## 测试分层（哪一层抓什么）

| 用例 | 跑法 | 抓什么 |
| --- | --- | --- |
| `smoke_bridge.py` | `blender -b` | 协议与写操作逻辑，主线程靠手动 `pump()` 喂 |
| `mcp_smoke.py` / `mcp_pause_smoke.py` | 纯 Python + 假桥接 | MCP 工具、门控相位，不需要 Blender |
| `client_frame_test.py` | 纯 Python + 假桥接 | `BridgeClient` 收大帧，压 asyncio 行上限 |
| `gui_capture.py` | `blender`（GUI） | 视口抓帧、推流间隔 |
| `gui_write.py` | `blender`（GUI） | **真实 `bpy.app.timers` + 真实 undo** 下的写链路 |

`-b` 与 GUI 不是二选一：`-b` 里 timers 不跑、undo 不稳，所以「暂停交接 + 写」必须再有一条
GUI 用例，否则又是「每个部件单独能跑」的假安全。`gui_write.py` 故意不 pump，脚本立刻返回，
把控制权交还给 Blender 事件循环。

## 场景指纹的能力边界

`blmcp/fingerprint.py` 只回答"这次调用改没改场景"，不保证全覆盖：

- 覆盖：对象增删、`location/rotation_euler/scale`、网格顶点数、修改器数量。
- 覆盖不到：材质与节点、动画曲线、形态键、修改器内部参数、点/边/面坐标的具体数值。
- 超过 500 个对象只算前 500 个，结果里 `truncated=true`，此时 `changed=false` 不能当作"没改"。
- 想覆盖更多就得读几何数据，那会拖慢主线程——宁可说清边界，不假装全能。

## 写文件白名单（4D 踩到的）

- **Windows 上 `SO_REUSEADDR` 会把「端口被占」伪装成绑定成功**：`ThreadingHTTPServer` 默认
  `allow_reuse_address = True`，两个进程能同时绑 8766 且都不报错，于是「宿主页面端口冲突」这条用例
  一直撞不出来。改用一个 `allow_reuse_address = False` 的子类后，第二次绑定立刻抛
  `[WinError 10048]`。**做端口冲突测试时必须先确认监听方没开 SO_REUSEADDR**，否则测的是假象。
- 白名单校验的顺序是「绝对路径 → 拒绝 `..` → 后缀 → 父目录存在 → `realpath` 归一后比根」。
  `..` 即便算下来还在根内也拒：这是最容易写错的一类绕过，宁可误拒。
- 不比父目录也建：白名单只授权「写到已有的目录下」，不会替用户 `mkdir`，少一个权限来源。
- `bpy.ops.wm.save_as_mainfile(copy=False)` 会改掉当前文件路径（`bpy.data.filepath`），返回里带
  `previous_file` 就是为了让人知道原点在哪。
- `export_scene.gltf` 失败时会留下一截不完整文件，所以两条写盘 op 都「失败即删残文件」。
- `blmcp/paths.py` 刻意不 import bpy：这样 `tests/save_export_test.py` 能用 `importlib` 直接载入它
  跑单测，不需要 Blender。

### 这条白名单到哪为止（边界必读）

**插件端不是硬墙，server 端才是。** `validate_output_path(path, roots, suffix)` 的 `roots` 是
**每次调用由 MCP 客户端传进来**的：server 从 `--allow-save-root` 读出列表，`op_save_blend` /
`op_export_glb` 原样透传，插件自己不持有、也不检查白名单。

后果：**8765 端口本身不等于「只能往白名单里写」**。任何本地进程只要直接连上 8765、在请求里
自带一份 `roots`（哪怕是 `C:\`），校验就会按那份 `roots` 放行。当前这是可接受的 —— 真正拦住模型、
让人配白名单的是 server 侧的 `CONFIG`，而插件端这套校验的作用是「让人传错路径时立刻被拒、
不产生半截文件」，不是防越权。

要把它变成硬墙，做法是在扩展偏好设置里存一份允许根目录，校验时与传入的 `roots` **取交集**
（交集为空即拒）。注意兼容性：这样做之后，旧的调用方不配偏好就会全部被拒，所以得同时改
`bridge_status` 把偏好里的根报出来。**没做，先记着。**

- 顺带一个语义提醒：`save_blend` 成功后返回 `applied: true` 但 `scene.changed: false`，这不是
  bug —— 存盘不改场景内容，指纹自然认为没变。判断是否真的落盘要看 `path` 与 `bytes`。

## 宿主页面本身也得被验（0.6.0 那次）

- **"服务器返回 200 + HTML 里有那串字"不算验过页面。** 0.6.0 的 `index.html` 里 `connect()` 收尾多了一行
  `};`，整个 `<script>` SyntaxError，浏览器一行都不执行：药丸永久"未连接"、预览不出、发送按钮没绑。
  而接口层（`/events`、`/say`、`/state`、MCP 工具）同时全部正常 —— 所以 16 步自检全绿，页面是死的。
- 现在的第 17 步 `tests/host_page_js_check.py` 做两件事：`node --check` 抽出来的脚本（抓语法），
  再在 `vm` 里用最小 DOM 桩**真的执行**它（抓"语法对但没跑起来"）：断言 `EventSource("/events")`
  恰好构造一次、`onopen/onerror/onmessage` 都绑上、发送按钮 `onclick` 绑上、2 秒 tick 注册了、
  并且 `onopen()` 之后 SSE 药丸真的变成"已连接"。
- `node` 不在 PATH 时打印 `HOST_PAGE_JS SKIP` 并退出 0 —— 刻意不硬依赖 node；但**跳过的步骤等于没验**，
  换机器跑自检时先看一眼这一行是不是 skip。
- 负向自检（做过的）：把那一行 `};` 注回去 → 报 `Unexpected token '}'`；删掉 `onopen` 里给药的赋值
  → 报"药丸没变成已连接"。两条都能抓住，说明这两层不是摆设。
- **连接状态必须单独一个灯**：相位药丸要等第一帧才变，"没连上"和"连上了但还没画面"长得一模一样，
  用户正是被这个骗了。现在 `#link` 药丸三态：`SSE 未连接` / `SSE 已连接` / `SSE 断开`。
- **`/state` 的键不能随"调没调过工具"变化**：`last_call_at` / `calls_since_pending` / `seen_at`
  在 `HostWeb.__init__` 里就给了初值 0。缺键时页面用 `|| 0` 兜住，看着不炸，但"数字必须是事实"没做到。

## 补充指令的信道（阶段 5 踩的，5.1 补的）

- **MCP 没有服务端 → 模型的主动通道。** 唯一能保证模型读到的位置是「它下一次拿到的工具返回」，
  所以 `_dumps`（16 个文本工具的统一出口）里注入 `human_pending`。**别指望 notification / 日志 /
  stderr**：模型都不读。
- **piggyback 会被"一路忽略"。** 真实实测：模型在"读/抓图为主"的阶段连续跑 7.7 分钟，收件箱里
  第二条指令一直没被取走 —— 它每次返回都带着 `human_pending`，只是它从不写、也从不取。
  结论：**光挂提示不够**，5.1 加了「读也挡一拍」和 `must_call` 的陈述式要求。
- **`get_viewport_snapshot` 曾经漏在信道外**（5.1 已修）：它返回 `Image`，不走 `_dumps`。
  现在改成有待读时返回 `[Image, TextContent]` 两块，文本块与 `_dumps` 同结构；没有待读只返回
  `[Image]`，老客户端看不到任何变化。**回来的是列表，不是单个 `Image`** —— 改签名时注意
  `_convert_to_content` 对 list/tuple 的支持（实测 `mcp` 2.3.0 支持，且两个块都真的发出去）。
- **读闸必须严格"一拍"**：同一批指令只挡一次读（`HUMAN.read_blocked` 记 id），否则每次工具调用
  都拦 = 死循环，模型连取指令的前置动作都做不了。取走后 `read_blocked` 要清。
- **计数器必须在取走时归零**：`calls_since_pending` / `seen_at` 若不清，`/state` 会出现
  "pending=0 但 calls_since_pending=6"的自相矛盾 —— 页面三态靠这三个数判断，数字必须是事实。
- 硬闸拦写要**每一拍都拦**，读闸只拦一次：语义不同，别合并成一个判断。
- 顺序是先暂停后待读。这两件事撞在一起时，`AI_PAUSED` 更贴近现场（人正在看场景）。
- `--no-human-gate` 关掉两道闸，**piggyback 照常送**：闸是"不许动"，piggyback 是"告诉你"。
- **收件箱必须落盘**（5.1）：连接器重启会把内存队列清空，用户以为发了、其实没了。
  `inbox.py` 用 mkstemp + `os.replace` 原子写，配 `msvcrt.locking` / `fcntl.flock` 文件锁；
  多个 server 实例共用同一个 `--inbox-file` 时才安全。锁拿不到时退化为不加锁并打 stderr ——
  宁可有竞态也不要直接崩，但这时**不要把同一个文件喂给多个实例**。
- 收件箱文件是**用户数据**：自检一律把 `BLMCP_INBOX_FILE` 指到临时目录，别把测试指令写进真实的
  未读里（`check.ps1` 已全局设置）。
- `HostWeb.inbox` 会被 HTTP 线程（`/say`）与 asyncio 线程（工具调用）同时碰，
  `ThreadingHTTPServer` 是多线程的；`Inbox` 内部有线程锁 + 文件锁两层，`peek_inbox` 只读不取走。

## 装载已有 .blend（阶段 6 踩的）

- **`bpy.app.timers.is_registered(self._tick)` 恒为 False**：bound method 每次取出来都是新对象，
  Blender 按对象身份比，于是 `ensure_timer()` 每次都当「没注册」再注册一份，tick 越堆越多；
  `remove_timer()` 也永远摘不掉。修法是在 `__init__` 里留一份稳定引用 `tick_ref`，注册 / 注销 /
  查询全用它（探针实测：新取的 bound method → False，存引用 → True）。
- **探测 open 前后的注册态要用 `dispatcher().tick_ref`**。`runtime.ensure_pump()` 与冒烟断言
  都改成它；否则「打开后重注册」会永远显示 False，把真问题盖成假绿。
- **`-b` 下 `open_mainfile` 并不会注销已注册的 timer**（5.3.1 实测稳定引用前后都是 True），
  GUI 下才可能被清。所以别写「打开后 timers 一定被清空」这种断言，只断言「打开后它注册着、
  并且真的在跑」—— 后者靠 `tests/gui_open_blend.py`：交回 Blender 自己的事件循环，让 timer
  驱动一次 dispatcher 任务，手动 pump 验不出来（手动 pump 会掩盖 timer 死掉）。
- **`bpy.context.selected_objects` 在无 3D 视口上下文里不存在**：GUI 用例抓出来
  `AttributeError: 'Context' object has no attribute 'selected_objects'`。改用
  `bpy.context.view_layer.objects.selected`（与上下文无关）。
- **`validate_load_path` 的顺序会把「白名单外」伪装成「文件不存在」**：先查 `isfile` 再查白名单，
  测试里随便造个不存在的 outside 路径就会拿到 `NOT_FOUND`。做负向用例时**先在那个目录里放一个
  真的 `.blend` 占位文件**，才验得到 `PATH_NOT_ALLOWED`。顺序本身不动：先报「不存在」不泄露白名单。
- **不预检文件头 magic**：坏文件交给 `wm.open_mainfile`，捕获后原样回显
  （`OPEN_FAILED: RuntimeError: …`）。手写的 magic 判断只会比 Blender 更容易猜错，
  而且 `.blend` 允许压缩/不同版本，magic 不是唯一判据。
- **dirty 闸不是可选项**：GUI 打开文件会弹「保存修改？」模态框，Agent 既看不见也点不了，
  只能靠 `force=True` 显式确认。返回里必须带 `is_dirty` / `dirty_source` / `filepath` /
  `object_count`，否则模型无从判断要不要覆盖。
- **`bpy.data.is_dirty` 靠不住（0.7.1 修的坑）**：插件所有写操作走 bmesh 直写 / 属性直赋，
  绕过 undo 系统，`is_dirty` 一直是 `False` —— 也就是说 `create_primitive` 之后
  `open_blend(force=False)` 会**直接放行**，agent 刚建的对象静默消失，用户的 Ctrl+Z 也撤不回。
  实测（5.3.1，GUI 逐条）：启动 `False` → 保存 `False` → bmesh 建对象 `False`
  → `view_layer.update()` `False` → `bpy.ops.ed.undo_push()` `True`。
  对策是两本账：写成功后 `undo_push` + 自记账 `dirty_since_save=True`，
  `dirty = bpy.data.is_dirty or dirty_since_save`，`save_blend` / `open_blend` 成功清账，
  各返回里给 `dirty_source`（`own` / `is_dirty` / `both` / `none`）。
- **`is_dirty` 的刷新是异步的，两个方向都靠不住**：
  - `-b`：`undo_push` 确实生效（`{'FINISHED'}`，随后 `is_dirty` 变 `True`），但 `save_as_mainfile`
    **不会把它清回 `False`**（连存三次、`save_mainfile` 也一样）——一旦脏过就粘住。
  - GUI：保存后**同一拍**读到的仍是陈旧的 `True`，等事件循环转一圈（实测 0.5 s）才变 `False`。
    所以 `save_blend` 刚返回就调 `open_blend(force=False)` 可能被误拦一次（保守方向，不丢数据），
    隔一次事件循环、或下一次工具往返就正常。
  - 因此 `-b` 用例只断言自记账那本账（`dirty_since_save is False`），`is_dirty` 如实记录不断言；
    也正因为这样，自记账不是锦上添花，是这条闸唯一可靠的那本账。
- **`undo_push` 在 GUI 的脚本主循环里会失败**：`gui_dirty_gate.py` 手动 `pump()` 时
  `undo_pushed=false`；但真 timer 上下文里是 `{'FINISHED'}` + `is_dirty=True`（`probe_gui_push.py` 实测）。
  所以脚本驱动的 GUI 用例只记录 `undo_pushed` 的事实，不当断言；真机该验的在真机上验。
- **旧的 dirty 用例为什么是假绿**：`open_blend_test.py` 的 dirty 由假桥接 `_test_set_file` 注入，
  从未在真 Blender 里被写操作触发过。现在 `dirty_gate_real_test.py` 走真 `blender -b`，
  假桥接那几条的注释里也标明了「只验逻辑分支」。
- **打开后要重注册 pump**：`open_mainfile` 换掉整个 `bpy.data`，socket 还活着但可能没人取活，
  表现是「connected=true，调什么都超时」。`op_open_blend` 里 `from . import runtime`
  局部导入调 `ensure_pump()`，并把 `pump` / `self_check` 塞进返回 —— 证据优先。
- **读也走同一套白名单**：`open_blend` 能打开任意路径 = 能读全盘（打开后导出即可）。
  server 侧 `_require_save_root` + `_check_blend_request_path` 与写盘共用 `--allow-save-root`，
  没有第二套配置。
- **`open_blender(file=…)` 的顺序**：自启脚本里是「启用扩展 → `open_mainfile` → `start_server`」。
  顺序反了会先起桥接再换文件，`-b` 冷启动那条用例就抓不到「起来就是那个场景」。
  已有实例在跑时**不重启**，转成 `open_blend(force=False)`：dirty 就拒，让模型显式 `force=True`。
- **待复现：冷启动带文件后 `current_file.dirty` 偶发 `true`**。3 轮全 `false`，尝试 1 次出现 `true`；
  怀疑是强杀上一轮 Blender 后马上重跑、复用了旧实例（旧实例里还有未清的账），**没有复现路径，未定性**。
  下次遇到先看 `dirty_source`（`own` / `is_dirty` / `both`）和 `previous_file`，能区分是自记账没清还是复用。
- **`_probe_open_state` 是同步 socket 探针**，独立于 `BridgeClient`（那时 asyncio 循环还没起来），
  它返回 `matches_request`（不是 `filepath_matches`），别把插件 op 与启动器探针的键名混用。
- 端口：open_blend 自检 8820/8821，冷启动 8816/8817，GUI 8815（都不撞用户的 8765/8766）。

## 图元 / 修改器 / 着色（阶段 7 批 A 实测，0.8.0）

- **自动平滑在 5.3.1 不是算子标记，是修改器**。三种调用实测：
  - `bpy.ops.object.shade_auto_smooth(angle=…)` → `{'FINISHED'}`，往对象上加一个
    **`Smooth by Angle`（type=`NODES`）** 修改器，`node_group` 同名 `GeometryNodeTree`，
    角度输入标识 `Input_1`（interface 输入项：`Mesh/Input_0`、`Angle/Input_1`、
    `Ignore Sharpness/Socket_1`）；**重复调用复用同一个，不会叠第二个**。
  - `bpy.ops.object.shade_smooth_by_angle(angle=…)` → `FINISHED` 但**不加修改器**，把角度烘成
    mesh 的 `sharp_edge` 属性（4.1+ 的行为），顶点仍全 smooth。
  - `bpy.ops.object.shade_flat()` → `use_smooth` 全 False，并加 `sharp_face` 属性。
  所以 `set_shading` 的自动平滑走 `shade_auto_smooth`，返回 `auto_smooth.method="modifier"`，
  并在 `modifiers` 里如实列出 `Smooth by Angle`——它会出现在用户的修改器列表里，不是隐形的。
  需要上下文：调用前 `_select_only()` 清选择集、把目标设 active。
- **decimate 的原生枚举与上游口径不一致**：5.3.1 `DecimateModifier.decimate_type` 实际值是
  `COLLAPSE / UNSUBDIV / DISSOLVE`（**没有 `PLANAR`**，那是 4.x 旧名）。对外仍收
  `COLLAPSE / PLANAR / UNSUBDIV`，`PLANAR` 由 `MODIFIER_ENUM_ALIASES` 映射成 `DISSOLVE`，
  返回快照报原生值 `DISSOLVE`。`ratio` hard 0..1，校验 `0<ratio≤1`（`ratio=1.5` 报 `BAD_REQUEST`）。
- **bevel 的原生属性**：`BevelModifier.limit_method` 实际枚举 `NONE / ANGLE / WEIGHT / VGROUP`
  （**不是 `VCOORD`**，别名映射成 `VGROUP`）；`width` 默认 0.1、`segments` 默认 1（hard 1..1000）、
  `angle_limit` **属性是弧度**（hard 0..π）。所以对外 `angle_limit` 用**度**（0<角度≤180），
  内部 `math.radians`，快照再 `math.degrees` 转回（round 4 位，30° 读回 `30.0`）。
- **图元默认值必须逐字节可比**：`PRIMITIVE_DEFAULTS` 写死 0.7.1 的硬编码值（cube size 2.0；
  sphere 32/16/1；cylinder 32/1/2 且 `cap_ends=True, cap_tris=False`；plane 1/1/1；
  cone 32/1/0/2；icosphere 2/1；circle 32/1/fill True）。`geometry_test.py` 用真 Blender 断言
  旧档（不传参）sphere 仍是 482 顶点、cylinder 仍是 96 边/34 面。
- **实测计数**（`geometry_test.py`，5.3.1）：icosphere sub1 = 12 顶点 / 20 面，sub2 = 42 / 80；
  cone(12, r1=1, r2=0) = 13 顶点 / 13 面（12 侧三角 + 1 个 n-gon 底）；
  circle(8, fill=True) = 8 顶点 / 1 面，(fill=False) = 8 / 0；
  cube+subsurf(2) 98 顶点/96 面 → decimate(ratio=0.1) 后 11/13 面；
  cube bevel(width=0.1, segments=2, ANGLE 30°) 后 8/6 → 56 顶点/54 面。
- **低多边形多面体不要硬造 dodecahedron**：Blender 无原生十二面体图元，手写拓扑等于自己维护一份
  几何库。要就用 `icosphere(subdivisions=1)`（12 顶点 / 20 面）或再叠 `decimate`。
- `check.ps1` 第 20 步直接跑 `geometry_test.py`（真 `blender -b`），判据 `GEOMETRY OK`；
  没有 Blender 时 SKIP 并退出 0，与其它依赖 Blender 的步骤一致。
## 批 B 组装（0.9.0）实测

- **批量删除一次 undo 能整体回退**（`blender -b` 5.3.1 实测）：建 103 个对象 → 一次
  `delete_object(names=[...103...])` 返回 `count=103, remaining=0` → 一次 `bpy.ops.ed.undo()`
  返回 `FINISHED`，对象数回到 103。中间夹一个不存在的名字只进 `not_found`，不整体失败；
  全部不存在才报 `NOT_FOUND`。批量路径只在成功末尾 `_write_epilogue()` 一次，不逐对象压栈。
- **duplicate 的 mesh 独立性**：`linked=False` 时复制出的 mesh 数据名会变成 `SrcTree.001`
  （Blender 自动加后缀），之后再 `rename_object` 只改对象名，数据名仍是 `SrcTree.001`。
  顶点数源/副本 8/8；修改器（`Subsurf`）与父级一并复制；改副本 scale 不影响源对象矩阵。
- **旋转的单位（0.9.1 已统一）**：`rotation_euler` 无论绝对还是相对，**一律是弧度**；
  要度数用 `rotation_deg`（内部 ×π/180，两种只能给一个，同给 `BAD_REQUEST`），返回
  `rotation_input` 标明 `deg` / `rad` / `none`。**0.9.0 的 relative 曾按度解析，与绝对（弧度）
  不一致，0.9.1 已删掉内部 `math.radians`、改为直接用 `Euler(..., "XYZ")` 构造局部轴增量。**
  实测：相对传 `1.5707963` 两次 → 90.0° / 180.0°（容差 1e-4）；`rotation_deg=30` 与
  `rotation_euler=0.5235988` 的 after 完全相同；绝对 `rotation_euler=[0,0,1.5708]` 仍原样存
  `1.5708`。位置 (5,0,0) 相对 +(1,0,0) 得 (6,0,0)；缩放逐轴相乘 2×2=2。
- **set_parent 保世界矩阵**：`keep_transform=True` 时父子建立前后世界矩阵最大偏差 0.0；
  `parent=None` 解父同样 0.0；`ParentCube → ChildCube` 的循环请求报 `BAD_REQUEST`。
- **select + export**：`select_objects` 选 2 个后 `export_glb(selection=true)` 的 GLB 里只有
  `["SelA", "SelB"]` 两个带 mesh 的节点（2388 B），明显小于全场景导出。
- `check.ps1` 第 21 步跑 `tests/assembly_test.py`（真 `blender -b`，38 项断言，判据
  `ASSEMBLY OK`）；没有 Blender 时 SKIP 并退出 0。第 20 步几何断言不退步。

## 批 C 第一小批（0.9.2）实测

- **boolean 的 5.3.1 原生枚举**：`operation = INTERSECT / UNION / DIFFERENCE`；
  `solver = FLOAT / EXACT / MANIFOLD`，**没有 `FAST`**。所以对外收 `EXACT / FAST`，
  `FAST` 在别名表里映射成原生 `FLOAT`，返回一律报原生值。`use_self` / `use_hole_tolerant`
  在 5.3.1 的 `BooleanModifier` 上都存在。
- **只挂不 apply**：立方 + 立方 DIFFERENCE（`-b`）后基础 mesh 仍是 8 顶点 / 6 面，
  求值后 12 顶点 / 12 面；GUI 里立方 + 32 边圆柱穿洞求值后 72 顶点 / 48 面。
  修改器留在 `obj.modifiers` 里，后续还能改参数或删掉。
- **先校验后建修改器**：操作数缺失/不存在报 `NOT_FOUND`，非 MESH 或自挖报 `BAD_REQUEST`；
  这些错误发生时对象上不会多出半个 boolean 修改器。
- **visibility 用原生属性**：`set_visibility` 改的是 `hide_viewport` / `hide_render`，
  不是 `hide_set()`。批量里 `VisA` + `VisB` + 不存在的名字 → `count=2`、
  `not_found=["NoSuchVis"]`，两个原生属性读回都是 `True`；全不存在才 `NOT_FOUND`。
- **set_view 的视口更新**：`bpy.ops.view3d.view_axis` 会立刻写 `region.data.view_rotation`，
  但 `region.data.view_matrix` 要等一次重绘才刷新。断言视线方向必须用
  `view_rotation @ (0,0,-1)`，读 `view_matrix` 会拿到上一帧的斜视角。
  front 实测方向 `(0, 1, 0)`（点积 1.0）。`blender -b` 下 `bpy.app.background=True`，
  即使 `window_manager` 里还挂着 screen，也统一报 `NO_VIEWPORT`。
- `check.ps1` 第 22 步跑 `tests/phase7c_test.py`（真 `blender -b`，22 项断言，判据
  `PHASE7C OK`）；`-Gui` 附加第 4 条跑 `tests/gui_092.py`（六个 preset + front 视线断言 +
  两张截图），判据 `GUI 092 OK`。

## 批 C 第二小批（0.9.3 / 0.9.4 机位修正）实测

- **删修改器会立刻回几何**：cube（8 顶点 / 6 面）+ 刀体 boolean DIFFERENCE 求值后 12 顶点 /
  12 面；`remove_modifier` 后 `obj.modifiers` 为空，求值面数回到 8 / 6。一次调用只压一次 undo
  （`undo_pushed=True`），不 apply、不 join。
- **mute 是原生开关**：`set_modifier_param` 的 `show_viewport=False` / `show_render=False`
  直接写 `Modifier.show_*`，不是把刀体挪走。关掉视口求值后，求值网格回到未布尔的 8 / 6；
  这两个键对任意修改器有效，但不进各类型的 `MODIFIER_PARAMS` 白名单，传非 bool 仍是 `BAD_REQUEST`。
- **自由机位是度、不是弧度**：`azimuth=0` 朝 -Y；从 +Z 俯视逆时针为正；`elevation=0` 水平，
  正值抬高俯视、负值压低仰视；`distance` 是视点到目标的米数。0.9.4 修正后的定位公式：
  `offset=(d·sin(az)·cos(el), -d·cos(az)·cos(el), d·sin(el))`，
  `view_location=target+offset`，`view_rotation=(target-view_location).to_track_quat('-Z','Y')`，
  `view_distance=d`。0.9.3 的 x/y 公式与契约整体偏 -90°，0.9.4 改回：
  az=0 → (0,-d,0) -Y 正面；az=90 → (+d,0,0) +X 右；az=180 → (0,+d,0) +Y 背；
  az=-90 → (-d,0,0) -X 左。`preset` 与自由参数同给是 `BAD_REQUEST`；自由模式忽略 `frame_all`。
  `target` 缺省取场景全部 MESH 的世界包围盒中心（包含隐藏对象），对象名取该对象包围盒中心，
  `[x,y,z]` 直接用；空场景没有 MESH 时报 `BAD_REQUEST`。
- **自由机位后的视线断言**：和 0.9.2 的 preset 一样，`region.data.view_rotation` 立即更新，
  `view_matrix` 要等重绘。`azimuth=-45 / elevation=18` 修正后实测视线
  `(+0.6725, +0.6725, -0.30902)`，与 `(-cos el·sin az, cos el·cos az, -sin el)` 点积 1.0；
  GUI 抓图 `acceptance\0.9.4_view_angle.png` 同时看得见正脸（眼睛/鼻子）和侧轮廓/耳朵，是正面 3/4。
- **视口 shading 的 5.3.1 枚举**：`light = STUDIO / MATCAP / FLAT`；
  `color_type = MATERIAL / OBJECT / RANDOM / VERTEX / TEXTURE / SINGLE`；
  `show_cavity` / `show_shadows` / `show_specular_highlight` 都是 `View3DShading` 原生属性。
  只改 `area.spaces.active.shading`，不碰材质、不置脏、不进 `WRITE_OPS`；`-b` 报 `NO_VIEWPORT`。
- **STUDIO 与 FLAT 的实测差异**：同一个低多边形头 + 同一机位，STUDIO 下面间明暗差明显；
  切 FLAT 后每面均匀本色，中心 40% 区域（亮度 >0.3）的亮度标准差从 **0.0622 降到 0.0145**。
  截图 `acceptance\0.9.4_shading_studio.png`（对比）与 `acceptance\0.9.4_shading_flat.png`。
  边界：本工具只改视口显示；材质 roughness / specular 本轮不做（Solid 不渲染材质高光）；
  最终静帧渲染归 N12 / N13（0.10.0）。
- `check.ps1` 第 23 步跑 `tests/phase7d_test.py`（真 `blender -b`，27 项断言，判据
  `PHASE7D OK`）；`-Gui` 附加第 5 条跑 `tests/gui_093.py`（轴映射 + 自由机位视线 + STUDIO/FLAT 对比 +
  三张真 PNG），判据 `GUI 093 OK`。`gui_093.py` 用 `os._exit` 收尾，避免 GUI 关闭时弹保存框。
