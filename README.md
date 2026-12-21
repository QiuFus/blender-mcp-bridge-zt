# Blender MCP Bridge

给外部 AI Agent 用的 Blender 桥接：**边建模边看视口**，并且能随时**暂停交接**。

当前进度：**阶段 1 / 2 / 4A + 4B-min + 4D / 5 / 5.1 / 6 / 7 批 A / 7 批 B 已完成** —— 场景查询、视口抓帧、低帧率实时推流、
最小宿主页面；暂停交接（`RUNNING → PAUSE_REQUESTED → PAUSED`）、写操作门控 `AI_PAUSED`、
结构化写 `set_object_transform`（含 `relative` 局部轴增量）、单独的 `execute_blender_code` 开关；「一句话拉起 Blender」
（`open_blender`）、建模与组装工具（7 种图元 / 批量删除 / 复制 / 改名 / 选择 / 设父 / 材质颜色 / 修改器及其参数 / 着色）；
存盘与导出（`save_blend` / `export_glb`，带路径白名单）；运行中补充要求能真正送达模型
（工具返回夹带 + 写操作硬闸）；装载已有 `.blend`（`open_blend` 到当前实例 / `open_blender(file=…)`
冷启动带文件）。4C 视口状态条还没做。
阶段 3 方向已定：**不**做 MCP over HTTP。豆包客户端的「新建自定义连接器」支持 STDIO 直接拉起本地进程，
所以本项目的定位就是 **本地 stdio MCP + 宿主页面观察**，连接器怎么填见 [`CONNECTOR.md`](CONNECTOR.md)。
`get_human_changes` 尚未实现。

## 已验证范围

| 项 | 状态 |
| --- | --- |
| Blender 5.3.1（Windows，图形界面） | **已实测**：抓帧、推流、场景查询、暂停交接、写操作全部通过 |
| Blender 4.2 / 4.5 LTS | 只是 `blender_version_min = 4.2.0` 的声明，**没有实测过** |
| macOS / Linux | 未测 |
| Python（MCP Server） | 3.11 实测通过；`pyproject.toml` 要求 >=3.10 |

安装前请按上表理解兼容性：本仓库在 5.3.1 上验证，4.2 上若报错欢迎带 traceback 提 issue。

**如何确认版本**：以 `bridge_status` 为准 —— 它一次返回插件侧 `addon.version` 与服务侧
`server_info.version`，是唯一能同时看见两端的地方，两边应一致，当前为 **0.9.3**。
也可以直接在 Blender 的 `编辑 > 偏好设置 > 扩展` 里看 **Blender MCP Bridge** 条目上的版本号，
但那只能代表插件侧。

> **可编辑安装（`pip install -e .`）下，`pip show` 的版本不可信**：它在 `pip install` 那一刻冻结，
> 之后源码版本变了也不跟着变。`python -c "import blender_mcp_bridge_mcp as m; print(m.__version__)"`
> 读的是源码文件，只说明文件里写的值，不代表机器上装的那一份。本机实测过三者不一致：
> 源码 `0.2.0` / `pip show` `0.1.0` / Blender 里装的 `0.1.0`（当时那次实测）。

> 重装**同一个版本号**在 Blender 里不可靠（可能看似成功但文件没换）。升级时先
> `extension remove blender_mcp_bridge` 再装新包；版本号变了就不用管这条。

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
     & "<Blender 安装目录>\blender.exe" --command extension install-file -r user_default .\blender_mcp_bridge-0.9.3.zip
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
      "args": ["-X", "utf8", "-m", "blender_mcp_bridge_mcp.server", "--bridge-port", "8765", "--web-port", "8766"]
    }
  }
}
```

`-X utf8` 是**双保险**里客户端那一半：server 自己启动时已把 stdin/stdout 的文本层改写为 UTF-8，
但有些不带这层保证的对端会跟 Windows 代码页（cp936）走，中文对象名（如「顽皮少年」）在那条路上会
变成 `��Ƥ����`。两端都钉 UTF-8 最省事，所以推荐参数里默认带上。

启动后浏览器打开 `http://127.0.0.1:8766/` 就能看实时视口。不想起宿主页面加 `--no-web`。

`execute_blender_code`（执行任意 Python）默认关闭，要显式加 `--allow-execute-code` 才可用。

## 可用工具

| 工具 | 作用 | 性质 |
| --- | --- | --- |
| `bridge_status` | 连接状态、端口、插件版本、暂停相位、任意代码开关 | 只读 |
| `scene_sync` | 读取场景完整状态（恢复后必须先调） | 只读 |
| `list_objects` | 列对象，可按类型过滤 | 只读 |
| `get_object` | 单个对象的变换、材质、修改器、网格统计 | 只读 |
| `get_viewport_snapshot` | 按需抓一张高分辨率视口快照（JPEG）；有待读补充指令时额外返回一个文本块 | 只读 |
| `get_pause_state` | 查询暂停相位、在飞的写操作数、最近一次写的结果 | 只读 |
| `get_human_instructions` | 取走宿主页面输入的补充指令，**任何时刻可调**（取走即清空） | 只读 |
| `set_object_transform` | 改一个对象的 location / rotation_euler / rotation_deg / scale；`rotation_euler` 是**弧度**，`rotation_deg` 是度（两者只能给一个）；`relative=true` 时位置相加、旋转按**对象局部轴**加增量（弧度）、缩放逐轴相乘 | 写（结构化，原子） |
| `create_primitive` | 建 cube / sphere / cylinder / plane / cone / icosphere / circle，按类型开放参数（`params`），重名报 `NAME_EXISTS` | 写（结构化，原子） |
| `delete_object` | 按 `name` 单删或按 `names` 批量删（1–500 条）；相机/灯光要 `force=true`；批量里允许部分不存在，一次调用只压一次 undo | 写（结构化，原子） |
| `duplicate_object` | 复制对象到同一 collection，可带新的 loc/rot/scale；`linked=false` 时网格数据独立，修改器与父级一并复制 | 写（结构化，原子） |
| `rename_object` | 只改对象名；mesh 数据名与材质名不跟改 | 写（结构化，原子） |
| `select_objects` | 选中一批对象（`mode=replace/add`），最后一个设为 active，可接 `export_glb(selection=true)` | 写（结构化，原子） |
| `set_parent` | 设父级 / `parent=null` 解父；`keep_transform=true` 用 `matrix_parent_inverse` 保住世界矩阵 | 写（结构化，原子） |
| `set_visibility` | 改 `hide_viewport` / `hide_render`（原生属性，不是 `hide_set()`）；`name` 或 `names`，至少给一个开关 | 写（结构化，原子） |
| `set_view` | 3D 视口切到 front/back/left/right/top/bottom（`preset`），或按 `azimuth` / `elevation` / `distance` / `target` 定位任意机位；两种方式互斥；后台模式报 `NO_VIEWPORT` | 只读（不改场景、不置脏） |
| `set_viewport_shading` | 改视口 shading：`light`（STUDIO/MATCAP/FLAT）、`color_type`、`show_cavity` / `show_shadows` / `show_specular_highlight`；至少给一个 | 只读（不改对象/材质、不置脏） |
| `set_material_color` | 建/改材质并设 `diffuse_color`（Solid 模式看的就是它） | 写（结构化，原子） |
| `add_modifier` | 加修改器：subsurf / mirror / array / decimate / bevel / boolean（布尔只挂不 apply），可带初始参数 | 写（结构化，原子） |
| `set_modifier_param` | 改修改器参数，键名用 Blender 原生名；任意类型都可用 `show_viewport` / `show_render` 临时停用 | 写（结构化，原子） |
| `remove_modifier` | 删除单个修改器，返回被删的名字/类型和剩余修改器快照；修改器名不存在时报 `NOT_FOUND` 并列出已有名字 | 写（结构化，原子） |
| `set_shading` | 切 smooth / flat；给 `auto_smooth_angle` 时加一个 `Smooth by Angle` 修改器（5.3.1 实测） | 写（结构化，原子） |
| `save_blend` | 另存为 `.blend`，**受白名单约束**，返回绝对路径与大小。存盘**不算场景变化**，`scene.changed` 仍是 `false`，是否落盘看 `path` 与 `bytes` | 写盘 |
| `export_glb` | 导出 `.glb`（只导选中或整个场景），**受白名单约束**。同上，不产生 `scene.changed` | 写盘 |
| `execute_blender_code` | 执行任意 Python，**默认关闭** | 写（高风险） |
| `open_blender` | 没桥接就拉起本机 Blender（自动装扩展、启用、`start_server`）并等 hello；已有就复用（此时若带 `file` 会转成 `open_blend`，不重启 Blender）。**不会关闭 Blender** | 本地进程 |
| `open_blend` | 把**当前正在跑的** Blender 切到另一个 `.blend`；**读也受同一套白名单**，`dirty` 时要 `force=true`，返回装载证据 | 写（结构化） |

## 建模工具怎么用

建模与组装工具都走同一套规矩：**暂停期间拒绝（`AI_PAUSED`）、不设超时、先校验再落地、失败还原、
结果里带 `scene.changed`**。几个刻意的选择：

- `create_primitive` 重名**报错**，不静默改成 `Cube.001` —— 后面按名字找对象时会找不到，比报错难查。
- `create_primitive` 支持 7 种图元，参数走 `params`（不传就用默认值，**默认值等于 0.7.1 的旧行为**，
  所以旧调用结果不变）：cube `size`；sphere `segments=32/rings=16/radius`；cylinder
  `vertices=32/radius/depth`；plane `x_segments=1/y_segments=1/size`；cone
  `vertices=32/radius1/radius2=0/depth`；icosphere `subdivisions=2/radius`；circle
  `vertices=32/radius/fill=true`。计数边界 `3≤vertices/segments≤256`、`2≤rings≤128`、
  `1≤subdivisions≤6`，越界一律 `BAD_REQUEST` 并回显实际收到的值（不静默夹到边界）。
  低多边形多面体就用 `icosphere(subdivisions=1)`（12 顶点 / 20 面）或再叠 decimate。
- `add_modifier` / `set_modifier_param` 开放细分（`SUBSURF`）、镜像（`MIRROR`）、阵列（`ARRAY`）、
  减面（`DECIMATE`）、倒角（`BEVEL`）的常用属性，键名就是 Blender 原生名
  （`levels`、`count`、`use_axis`、`ratio`、`width`…），不认识的键直接报错并列出可用项。
  `decimate_type` 对外收 `COLLAPSE / PLANAR / UNSUBDIV`，5.3.1 原生值为
  `COLLAPSE / UNSUBDIV / DISSOLVE`，`PLANAR` 会映射成 `DISSOLVE`（返回里报原生值）；
  `bevel` 的 `angle_limit` 用**度**（内部转弧度），`limit_method` 的 `VCOORD` 映射成 `VGROUP`。
- `boolean` 走同一条 `add_modifier` 路径（不另起 op）：`operation` 取 `DIFFERENCE / UNION /
  INTERSECT`，`solver` 取 `EXACT / FAST`，`object` 必填且必须是另一个 MESH，另有 `use_self` /
  `use_hole_tolerant`。5.3.1 的原生 solver 是 `FLOAT / EXACT / MANIFOLD`（没有 `FAST`），
  `FAST` 在返回里如实映射成 `FLOAT`。主对象/操作数非 MESH、操作数缺失或与主对象同名（自挖）
  都报 `BAD_REQUEST` / `NOT_FOUND`，且**先校验再建修改器**，失败不会留下半成品。
  布尔**只挂修改器、不 apply**，保留后续按件可改的粒度（和「不做 join」同一原则）。
- `remove_modifier` 删单个修改器（`obj.modifiers.remove`），一次调用只压一次 undo，返回被删的
  名字/类型与删除后的 `remaining` 快照。修改器名不存在报 `NOT_FOUND`，报错正文带现有修改器列表。
  停用一把布尔刀用 `set_modifier_param` 的 `show_viewport` / `show_render`（bool）—**不要**再把
  刀体挪到远处凑停用。这两个开关对任意修改器开放，不进各类型的参数白名单；不做上移/下移，也不 apply。
- `set_visibility` 改的是原生 `obj.hide_viewport` / `obj.hide_render`，**不是** `obj.hide_set()`
  （那个是绑选择集的视口算子，语义不一样）。`name` 与 `names` 二选一（1–500 条），
  部分不存在进 `not_found`，全部不存在才报 `NOT_FOUND`；`hide_viewport` / `hide_render`
  至少给一个，返回每个对象的现值。
- `set_view` 是**只读**：只动当前 3D 视口，不改对象/材质、不置脏、不进 `WRITE_OPS`。
  两种用法：`preset` 取 front/back/left/right/top/bottom（映射到 `view_axis`，`frame_all=true`
  再取景全部）；或给 `azimuth` / `elevation` / `distance` 定位任意机位（三者必须一起给，
  `target` 可选）。`azimuth=0` 朝 -Y（角色正面），从 +Z 俯视逆时针为正；`elevation=0` 水平视线，
  正值抬高俯视、负值压低仰视；单位都是**度**，`distance` 是视点到目标的米数（>0）。
  `target` 可给对象名或 `[x,y,z]`；缺省取场景全部 MESH 的世界包围盒中心。`preset` 与自由机位
  参数同给报 `BAD_REQUEST`；自由模式忽略 `frame_all`。`blender -b` 没有视口，统一报 `NO_VIEWPORT`。
- `set_viewport_shading` 只改**视口显示**，不碰对象/材质：`light` 取 `STUDIO / MATCAP / FLAT`，
  `color_type` 取 `MATERIAL / OBJECT / RANDOM / VERTEX / TEXTURE / SINGLE`，另有
  `show_cavity` / `show_shadows` / `show_specular_highlight`；参数至少给一个。
  材质 roughness / specular 本轮不做（Solid 模式不渲染材质高光）；最终静帧渲染归渲染/相机阶段。
  STUDIO 会按面法线打出明暗差，FLAT 给每面均匀本色 — 低多边形角色要看“本色/轮廓”时用 FLAT。
- `set_shading` 的自动平滑在 5.3.1 里落的是修改器：它会给对象加一个
  **`Smooth by Angle`（NODES）**，角度在 node_group 的 `Input_1` 上；重复设置复用同一个。
  返回的 `auto_smooth.method="modifier"` 与 `modifiers` 列表如实反映它（用户和后续工具都看得见）。
- `delete_object` 删相机/灯光要显式 `force=true`：删掉相机，抓帧和渲染就直接废了。
  批量删除用 `names`（1–500 条，和 `name` 二选一）：中间有不存在的名字不整体回滚，返回
  `deleted` / `not_found` / `count` / `remaining`；全部不存在才报 `NOT_FOUND`。
  **只压一次 undo**，一次 `Ctrl+Z` 能把整批删掉的对象一起拿回来（103 个实测）。
  不做通配、正则或「删全部」。
- 组装类四个工具：
  `duplicate_object` 的 `linked=false` 会复制一份独立 mesh（修改器、父级一起复制），
  给的 loc/rot/scale 是**覆盖**不是偏移；`rename_object` 只改对象名，mesh 数据名与材质名不跟改；
  `select_objects` 只是给 `export_glb(selection=true)` 一个入口，选不中的名字进 `not_found` 不整体失败；
  `set_parent` 默认 `keep_transform=true`，用 `matrix_parent_inverse` 保住世界矩阵，`parent=null` 解父。
  不做 `join`（不可逆、毁按件修改粒度）。
- **删对象不删材质**：`obj.data.materials` 里的材质数据块会留在 `bpy.data.materials` 里
  （可能被别的对象共用，贸然删会连带弄坏别人）—— 想清干净得自己用 `execute_blender_code`
  或 Blender 的 Outliner 手动删。
- `set_object_transform` 的旋转口径：`rotation_euler` **一律是弧度**（绝对/相对都一样）；
  要按度给就用 `rotation_deg`（内部 ×π/180），两种输入同给报 `BAD_REQUEST`。
  `relative=true` 时位置相加、旋转是**对象局部轴**上的弧度增量、缩放逐轴相乘；
  `relative=false`（默认）是绝对覆盖，旧行为不变。返回的 `rotation_input` 标明本次用的是
  `deg` / `rad` / `none`。**不要把度当弧度塞进 `rotation_euler`**：小角度会静默偏小。
- `set_material_color` 写的是 `material.diffuse_color`（Solid 模式视口颜色），
  **不是**节点里的 Base Color；只改节点在 Solid 下什么都看不见。
  材质**按名字复用**：先查 `bpy.data.materials`，有就把槽绑到那个已有数据块，没有才新建 ——
  否则同名第二次会悄悄多出 `验收蓝_zt.001`、`.002`。返回里 `created` / `reused` 说明这次是新建还是复用。
- `set_modifier_param` 的 `modifier` 要填**修改器自己的名字**（默认是类型的首字母大写形式，
  如 `Subsurf`），不是类型名（`subsurf` / `Subdivision`）。名字填错会回 `NOT_FOUND`，
  报错正文里直接给出「现有：['Subsurf']」，照抄即可：

  ```json
  {"name": "Cube", "modifier": "Subsurf", "params": {"levels": 3}}
  ```


`open_blender` 的探测顺序：`BLENDER_EXE` → 仓库上层 `Tools\Blender-*\blender.exe`（本项目惯例，
不装 Program Files）→ `Program Files\Blender Foundation\Blender*`。**不走 PATH**。
8765 上已经在跑桥接（能收到 hello）就直接复用；端口被别的程序占着会立刻报错，不会白等 90 秒。

## 存盘与导出（阶段 4D）

`save_blend(path)` 与 `export_glb(path, selection=False)` 是唯一会往磁盘写文件的两个工具，所以路径受
**白名单**约束：启动 MCP Server 时用 `--allow-save-root <绝对目录>` 声明允许写的根目录（**可多次**）。
没配白名单时两个工具直接报 `NO_SAVE_ROOT` 并说明怎么配，不会去猜一个目录。

被拒的四种情况（报错文案稳定，自检会断言）：

- 相对路径 → `BAD_REQUEST`（落点取决于启动目录，不可控）；
- 路径里出现 `..` → `BAD_REQUEST`（即便算下来还在白名单内也拒，这是最好绕的写法）；
- 规范化后落在所有根目录之外 → `PATH_NOT_ALLOWED`（用 `realpath` 比，挡符号链接与大小写差异）；
- 后缀不对（`save_blend` 只收 `.blend`，`export_glb` 只收 `.glb`）→ `BAD_REQUEST`。

两个工具都会返回 `path`（实际写入的绝对路径）、`bytes`、`size`；写失败会把这次写出的残文件删掉，
不留半截 `.glb`。它们同样是写操作：暂停期间拒绝（`AI_PAUSED`）、不设超时。
`export_glb` 的 `selection=True` 只导选中对象；一个都没选会直接报错，不会悄悄导成空文件。

> **白名单是谁在守**：真正生效的是 MCP Server 侧（`CONFIG` 里那份 `--allow-save-root`）。插件端的
> `blmcp/paths.py` 只按请求里传进来的 `roots` 校验，它拦的是「路径写错」，不是防绕过 —— 任何能直接连
> 8765 的本地进程都能自带一份 `roots`。这条边界与"要变成硬墙该怎么做"写在 `NOTES.md`。

## 装载已有 .blend（阶段 6）

两个入口，**读文件、列目录不归这里管** —— 那是 Agent 自带的能力，连接器不重复提供（没有
`list_blends` 这类工具）。

| 入口 | 用在哪 | 行为 |
| --- | --- | --- |
| `open_blender(file="...")` | Blender 还没起来 | 冷启动时先把 `.blend` 装好再起桥接，起来就是那个场景 |
| `open_blend(path, force=False)` | Blender 已经在跑 | 把当前实例切到那个文件，不重启进程 |

规矩：

- **读也受白名单约束**。`open_blend` 的 `path` 走的是和 `save_blend` 同一套 `--allow-save-root`，
  不配就直接 `NO_SAVE_ROOT`。不然等于开放全盘读：任何能连上 8765 的进程都能让你把任意文件
  装进 Blender 再导出。
- 相对路径、含 `..`、后缀不是 `.blend`、文件不存在，都在落地前拒（`BAD_REQUEST` / `NOT_FOUND` /
  `PATH_NOT_ALLOWED`），不会把半截错误交给 Blender。
- **不预检文件头 magic**。坏文件交给 `wm.open_mainfile` 自己判，异常原样回显成
  `OPEN_FAILED: RuntimeError: ...` —— 手写 magic 判断只会比 Blender 更容易猜错。
- **`dirty` 硬闸**：当前场景有未保存修改、又没给 `force=True` 时直接拒（`DIRTY_FILE`），返回
  `is_dirty` / `dirty_source` / `dirty_since_save` / `filepath` / `object_count` / `hint_force`。
  判断是**两本账取或**：`dirty = bpy.data.is_dirty or 插件自记账 dirty_since_save`。
  注意 `is_dirty` 是异步刷新的：GUI 里保存后**同一拍**读到的仍是陈旧的 `True`（下一拍才回落），
  刚存完立刻 `open_blend` 可能被多拦一次（保守、不丢数据）；`-b` 下它一旦脏过就再也不回落 `False`，
  所以真正的判据是自记账那本。
  GUI 下打开文件会弹「保存修改？」，那个弹窗 Agent 看不见、也点不了，所以这道闸只能放在工具侧。
- **`dirty` 闸靠自记账，不能只看 `is_dirty`**（0.7.1 修的就是这个）：插件所有写操作都走 bmesh 直写 /
  属性直赋，绕过 undo 系统，`bpy.data.is_dirty` 会一直是 `False`。实测：启动 `False` → 保存 `False`
  → 建对象 `False` → `view_layer.update()` `False` → `bpy.ops.ed.undo_push()` `True`。所以每个改场景的
  工具在成功后都会 `undo_push`（返回里带 `undo_pushed`）并把自己那本账置脏；`save_blend` / `open_blend`
  成功后清账。副作用是**你的 Ctrl+Z 能撤回 Agent 的改动了**，退出 Blender 也会提示保存。
- **打开后补一次 pump 注册**。`open_mainfile` 换掉整个 `bpy.data`；5.3.1 实测原 timer 仍注册着，
  但不保证每个版本都如此，所以 `open_blend` 打开后仍调一次 `runtime.ensure_pump()`（幂等），
  并把证据放进返回里：

  ```json
  {
    "filepath": "…\\低多边形树_九种_v1.blend", "filepath_matches": true,
    "object_count": 31, "objects": ["…"], "objects_truncated": false,
    "dirty": false, "dirty_source": "none", "addon_version": "0.9.3", "blender_version": "5.3.1",
    "pump": {"timer_registered": true, "timer_interval": 0.02, "server_running": true},
    "self_check": {"ok": true, "filepath_matches": true, "objects_readable": 31,
                   "scenes_readable": 1, "timer_registered": true, "addon_version": "0.9.3"}
  }
  ```

  另有 `previous_file` / `previous_dirty` / `previous_object_count` / `force` / `bytes` / `size`。
  **不许只说「已打开」**：装的是不是真内容、桥接还活不活，都得能从返回里看出来。
- 当前文件路径在 `bridge_status.current_file` 与 `scene_sync` 的 `filepath` 里都有，用户能看出
  你正在改哪个文件。

> 实测备注（Blender 5.3.1）：`-b` 下 `open_mainfile` 之后，用**稳定引用**查 `is_registered`
> 仍是 `True`；但 `bpy.app.timers.is_registered(self._tick)` 这种「每次新取的 bound method」
> 恒为 `False`（会导致重复注册 tick）。所以重注册一律走 `dispatcher().tick_ref`，
> GUI 用例 `tests/gui_open_blend.py` 会在打开后让 Blender 自己的事件循环驱动一次任务，
> 证明 pump 真的在跑（手动 pump 会把这个洞盖住）。

## 暂停与原子性

暂停由人在 Blender 侧边栏点按钮发起，Agent 侧**没有任何协议能恢复**。

| 相位 | 含义 | 写操作 | 读操作 |
| --- | --- | --- | --- |
| `RUNNING` | 正常运行 | 允许 | 允许 |
| `PAUSE_REQUESTED` | 已请求暂停，但还有写操作在跑 | 拒绝 `AI_PAUSED` | 允许 |
| `PAUSED` | 已停下，干净停点，可注入补充指令 | 拒绝 `AI_PAUSED` | 允许 |

- **粒度 = 一次 MCP 调用**：已经被服务端接受的写调用一定跑完，之后再来的写调用一律拒绝。
  中途掐断才会留下半截场景，所以宁可让手上这次做完。
- **写调用不设超时**：一旦客户端超时放弃而服务端还在跑，就会得到"以为没做、其实做了"的假象。
  连接意外断开时，用 `get_pause_state` 里的 `last_write` 查上一次写到底成没成。
- `set_object_transform` 的原子性靠"先全量校验、再逐项落地、失败按旧值还原"，不依赖 undo。
- `execute_blender_code` 没法通用回滚：抛异常时尽力 undo 一步，**再用场景指纹验收**，
  指纹回到调用前才算 `rolled_back: true`；否则如实返回 `atomic: false` 并给出 `scene.changed`。
- 每次写的结果里都带 `applied` / `rolled_back` / `atomic` / `scene.changed`，
  用来回答"被打断时场景改了没有"。
- 每次写成功后还会 `undo_push` 一步并带 `undo_pushed`（push 失败只记字段，不影响主结果），
  再加上自记账 `dirty_since_save` —— 这样 `dirty` 能反映 bmesh 直写带来的修改，用户的 Ctrl+Z
  也退得回来。
- 恢复（`PAUSED → RUNNING`）之后，下一个写调用会先被 `NEED_SCENE_SYNC` 拦住，
  必须先调一次 `scene_sync` 重新读场景。

## 运行中补充要求怎么送达（阶段 5 / 5.1）

MCP 是**请求-响应**，服务端没法主动打断模型：它不会在你说话时把消息塞进模型的上下文。
所以这里不假装能"推送"，而是用两道防线把指令送到模型眼皮底下，三道手段保证它在
"只读、只抓图、根本不写"的阶段也别静默。

**第一道：piggyback（夹带）。** 只要还有未读指令，**任何文本工具的返回**都会多出一个字段：

```json
"human_pending": {
  "count": 1,
  "latest": "立方体改成 2 米高，位置靠左",
  "must_call": "get_human_instructions",
  "hint": "用户在你运行期间改了要求，立刻取走并按它调整，不要继续原计划"
}
```

`latest` 最多 120 字；**没有待读时这个 key 根本不出现**（不是 `null` —— 老调用方不该看见新字段）。
`must_call` 是硬指路：看到的模型没有"要不要取"的判断空间。`bridge_status` 与 `scene_sync`
的 description 里也各写了一句同名要求。

抓图（`get_viewport_snapshot`）在 5.1 起也带货：有待读时返回 **`[图片, 文本]` 两个内容块**，
文本块结构与上面完全一致；没有待读时只返回图片（老客户端行为不变）。

**第二道：硬闸。** 待读不为空时，**所有写操作直接拒绝**：

```
HUMAN_INTERRUPT: {"code":"HUMAN_INTERRUPT","mode":"write","tool":"set_object_transform","count":1,
  "instructions":[{"text":"…","received_at":"2026-12-17 14:52:21","age_s":0.0,"source":"host"}],
  "next":"先调 get_human_instructions 取走这些指令…然后重试这次调用"}
```

- **读也挡一拍**（5.1 新增）：除 `get_human_instructions` / `bridge_status` / `get_pause_state`
  三个豁免工具外，任何工具的**第一次**调用会被 `mode: "read_once"` 挡住 —— 因为上一轮实测里
  模型整段时间只读/抓图、从不写，piggyback 挂在返回里它可以一路忽略，挡一拍才逼它处理。
- **严格一拍**：同一条指令只挡一次，取走即放行，绝不会每拍都拦（那会变成死循环）。
- 写操作在取走之前**每一拍都拦**（读的"只挡一次"不影响写）。
- 顺序上**先查暂停再查待读**：人在喊停的时候，`AI_PAUSED` 比 `HUMAN_INTERRUPT` 更贴近现场。
- 开关 `--no-human-gate`（默认开）关掉两道闸，但 piggyback 仍然送 —— 它们解决的是两个问题。
- `bridge_status` 透出 `human_gate: {enabled, pending, seen_at, calls_since_pending}`。

**收件箱落盘（5.1）。** 未读指令写在 `--inbox-file` 指定的 JSON 文件里，默认
`%LOCALAPPDATA%\blender_mcp_bridge\inbox.json`（没有该变量时退 `~/.local/share`）。
连接器重启后未读还在，不会再"用户以为发了、其实没了"。多个会话同时开时给**同一个**
`--inbox-file` 即可共享未读；给不同的则是各自的队列。

**页面三态。** 宿主页面把送达过程拆成三态：`未读`（模型还没在任何返回里见过，`seen_at = 0`）→
`已送出·未取走`（见过但没调 `get_human_instructions`）→ `已读取`（显示 `HH:MM:SS`）。
未读超过 30 秒变黄，并写明"Agent 还没取走（已等 N 秒，期间调用 M 次工具）"。

**出问题时怎么判（`/state` 三个字段）：** 这三个键在**服务器刚起、模型一次工具都没调**的时候也必须存在且为 `0`
（不是缺键、不是 `null`）—— 页面拿"键在不在"判断会漏，拿 `|| 0` 兜住又是在掩盖问题。

| 现象 | 结论 |
| --- | --- |
| `calls_since_pending = 0` | 模型压根没调工具 —— 这一轮结束了，在对话框再说一句 |
| `calls_since_pending > 0` 且 `seen_at > 0`、`pending` 仍为 1 | 看到了不取，是提示强度问题 |
| `pending` 一直是 1、`last_call_at` 不动 | 是本进程没收（或页面与 server 不是同一个收件箱） |

**诚实边界（这条必须让用户知道）**：指令是在**模型下一次工具调用**时才送达的。如果这一轮已经结束、
模型不再调工具，它就躺在队列里 —— 需要用户在对话框里再说一句，把模型重新叫起来，piggyback 才会出现。
宿主页面在输入框下方写了这句提示，别把它当成"发出去就一定立刻生效"。

**页面自己连上没有，也有单独的灯。** 头部两个药丸：一个是 Blender 的暂停相位（`IDLE` / `RUNNING` / `PAUSED`），
另一个是 `SSE` 连接状态（`SSE 未连接` → `SSE 已连接` → 断开时 `SSE 断开`）。0.6.0 只有相位药丸，
而它要等第一帧才变，于是"没连上"和"连上了但还没画面"长得一模一样 —— 用户被这个骗过一次。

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
.\check.ps1 -Gui                  # 额外跑五条 GUI 用例，会短暂打开 Blender 窗口
.\check.ps1 -Blender "C:\path\to\blender.exe"   # 自动探测不到时才需要
.\check.ps1 -NodeExe "C:\path\to\node.exe"      # 第 18 步要用真 JS 引擎，给 node 路径
```

第 18 步（宿主页面脚本）需要一个 node 才能真跑。node 的解析顺序固定为：

1. `-NodeExe <路径>`
2. 环境变量 `BLMCP_NODE`
3. `PATH` 里的 `node`
4. 都没有 → 第 18 步打印 **SKIP**，其余 22 步照跑，整体退出码仍是 0

`check.ps1` 不硬依赖 node：没有时只是少验一条。但**给了路径却不给对的**不算"兼容"——`-NodeExe`
或 `BLMCP_NODE` 指到一个不存在的文件时，第 18 步直接 **FAIL**、整体返回 1，**不会悄悄回退 PATH**
（静默回退会把打错的路径当成能用，比直接跳过更坑）。

`-Gui` 的五条：抓帧推流、写链路、GUI dirty 闸、0.9.2 验收、0.9.3 验收。写链路那条**不手动推主线程队列**，让 Blender 自己的
`bpy.app.timers` 真的跑起来——和装到用户机器上的路径完全一致（后台模式的冒烟、以及 GUI dirty 闸那条都是手动 pump 的，覆盖不到 timers 这一层）。

`check.ps1` 依次校验 23 步：manifest+五处版本一致、代码可编译、Blender 后台协议冒烟（只读链路 +
暂停状态机 + 写操作 + 四个建模工具 + 存盘/导出，43 项断言）、MCP 工具冒烟、暂停门控冒烟（对着假桥接跑，
不需要 Blender，16 项断言）、大帧回归（用 `BridgeClient` 收一帧 > 64 KiB 的图，防止 asyncio
行上限把读循环打死）、宿主页面 SSE 结构、相位馈值、中文名 stdio 往返（cp936 环境下横幅必须报 UTF-8）、
建模工具协议与错误分支、`open_blender` 复用与端口占用、写文件白名单与宿主页面端口冲突、
补充指令送达与写操作硬闸（16 项断言）、读也挡一拍与收件箱落盘（22 项断言）、装载已有 `.blend`（白名单 / dirty 闸 / 证据字段 / 暂停与待读拦截）、dirty 闸真机用例（`blender -b`，靠自记账验 `force=False` 拦截与 `force=True` 覆盖）、批 C 0.9.2/0.9.3 断言（boolean / 可见性 / 标准视角；删修改器 / mute 开关 / 自由机位 / 视口 shading）、**宿主页面脚本能跑**
（`node --check` + `vm` 里用最小 DOM 桩真执行：EventSource 构造、三个回调、发送按钮 onclick、
2 秒 tick、`onopen` 之后 SSE 药丸变成"已连接"。node 按上面四条顺序解析，没有就 SKIP 不算失败）。
全部通过才返回 0。

> **"页面返回 200、HTML 里有那串字"不算验过页面。** 0.6.0 就是这样被推上去的：`index.html` 里一行
> 多余的 `};` 让整个 `<script>` SyntaxError，浏览器一行都没执行，药丸永久"未连接"、预览不出、
> 发送按钮点不动 —— 而当时 16 步自检全绿。

自检期间 `BLMCP_INBOX_FILE` 被指到临时目录，不会读到你真实的未读，也不会往真实收件箱里写东西。

真机启动那条（`open_blender` 真的拉起 Blender 并抓一张图）不进自检——它要弹窗：
`.venv\Scripts\python.exe tests\e2e_phase4.py`，产物落在工作区 `acceptance\`。

> **`check.ps1` 全绿 ≠ 机器上装的是新版。** 自检断言的是仓库里五处版本号互相一致、代码跑得通；
> 它没有活着的 Blender，查不到已安装的那份扩展副本。装完新版请按上面的「如何确认版本」再看一眼两端。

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
`TIMEOUT` / `TOO_LARGE` / `INTERNAL`，阶段 2 增加 `AI_PAUSED` / `NEED_SCENE_SYNC` /
`EXECUTE_CODE_DISABLED` / `WRITE_FAILED` / `EXECUTE_FAILED`，阶段 4 增加 `NAME_EXISTS` /
`REQUIRES_FORCE` / `MODIFIER_EXISTS`，4D 增加 `PATH_NOT_ALLOWED` / `NO_SAVE_ROOT` /
`SAVE_FAILED` / `EXPORT_FAILED`。

写操作有 `set_object_transform`、`execute_code`、`open_blend`，以及建模 / 组装 / 修改器 / 视口相关 op
（`create_primitive` / `delete_object` / `duplicate_object` / `rename_object` / `select_objects` /
`set_parent` / `set_visibility` / `set_material_color` / `add_modifier` / `set_modifier_param` /
`remove_modifier` / `set_shading`），外加两个写盘 op（`save_blend` / `export_glb`），且：

- 暂停期间直接拒（`AI_PAUSED`），**不排队等着恢复**；
- 不设请求超时，服务端不会中途放弃；
- `request_pause` 与 `get_pause_state` 由桥接服务线程直接回答，不排在写操作后面；
- **没有** `resume` 这个 op —— 恢复只能由人在 Blender 侧边栏点按钮。

## 路线图

- ~~阶段 2：暂停状态机（`RUNNING → PAUSE_REQUESTED → PAUSED`）、写操作门控 `AI_PAUSED`、
  `execute_blender_code`~~ 已完成
- ~~阶段 4A：`open_blender`（探测 → 装扩展 → 启用 → 起桥接 → 等 hello，已有则复用，不自动关 Blender）~~
  已完成
- ~~阶段 4B-min：`create_primitive` / `delete_object` / `set_material_color` /
  `add_modifier` / `set_modifier_param`~~ 已完成
- ~~阶段 4D：`save_blend` / `export_glb`（`--allow-save-root` 白名单、`PATH_NOT_ALLOWED`）、
  `--no-web` 不占 8766、宿主页面端口冲突回到工具返回里~~ 已完成
- ~~阶段 5：补充指令送达 —— piggyback 字段 `human_pending` + 写操作硬闸 `HUMAN_INTERRUPT`
  （取走即放行，`--no-human-gate` 可关），宿主页面显示未读数与「已被 Agent 读取」~~ 已完成
- ~~阶段 6：`open_blend`（装载到当前实例，读也走白名单、`dirty` 闸、打开后重注册 timers 并回证据）、
  `open_blender(file=…)` 冷启动带文件、当前 filepath 暴露到 `bridge_status` / `scene_sync`~~ 已完成
- 阶段 3：人工修改同步 `get_human_changes`、恢复后强制 `scene_sync`
- 阶段 4C：视口内状态条（IDLE / RUNNING / PAUSED）与一键暂停

## 许可

GPL-3.0-or-later。Blender 插件需与 Blender 本体许可兼容。
