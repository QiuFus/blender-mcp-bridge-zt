<#
.SYNOPSIS
    Blender MCP Bridge 无人值守自检。
.DESCRIPTION
    依次检查：文件齐备 → 定位 Blender → manifest → 代码可编译 → Blender 后台协议冒烟
    → MCP 工具冒烟 → 暂停门控 → 大帧回归 → 宿主页面 SSE 结构 → bridge_status 相位馈值。
    加 -Gui 额外跑一次 GUI 抓帧验证（会短暂弹出 Blender 窗口）。
    全部通过返回 0，任一失败返回 1。

    Blender 按下面的顺序自动探测，任一条命中就用：
      1. -Blender 参数
      2. 环境变量 BLENDER_EXE
      3. PATH 里的 blender
      4. 本仓库及其上 5 层父目录下的 Tools\Blender-*\blender.exe（便携安装惯例）
      5. Windows 常规安装位置 C:\Program Files\Blender Foundation\Blender*\blender.exe
      6. macOS / Linux 常见路径（/Applications/Blender.app/...、/usr/bin/blender 等）

    node 只用于第 17 步（宿主页面脚本自检），解析顺序：
      1. -NodeExe 参数
      2. 环境变量 BLMCP_NODE
      3. PATH 里的 node
      4. 都没有 → 第 17 步打印 SKIP，整体仍返回 0（**不硬依赖 node**）
    参数或环境变量**明确给了路径但文件不存在** → 第 17 步直接 FAIL 并返回 1，
    **不回退 PATH**（静默回退会把打错的路径当成"能用"，等于没验）。
.EXAMPLE
    .\check.ps1
.EXAMPLE
    .\check.ps1 -Gui
.EXAMPLE
    .\check.ps1 -Blender "D:\apps\blender-4.2\blender.exe"
.EXAMPLE
    .\check.ps1 -NodeExe "C:\Tools\node\node.exe"
#>
[CmdletBinding()]
param(
    [string]$Blender = '',
    [string]$Python = '',
    [string]$NodeExe = '',
    [switch]$Gui
)

$ErrorActionPreference = 'Stop'
$Root = $PSScriptRoot
$ExtDir = Join-Path $Root 'blender_mcp_bridge'
$McpRoot = Join-Path $Root 'mcp_server'
$Tests = Join-Path $Root 'tests'
$VenvPython = Join-Path $McpRoot '.venv\Scripts\python.exe'

# 收件箱 0.6.0 起落盘。自检必须把它指到临时目录，否则会读到你真实的未读指令
# （有未读时每步第一次读都会被 HUMAN_INTERRUPT 挡住），也会把自己的测试指令写进真实收件箱。
$env:BLMCP_INBOX_FILE = Join-Path ([System.IO.Path]::GetTempPath()) 'blmcp_check_inbox.json'
Remove-Item -LiteralPath $env:BLMCP_INBOX_FILE -ErrorAction SilentlyContinue

$failures = @()

function Write-Step([string]$name) { Write-Host "`n== $name ==" -ForegroundColor Cyan }
function Write-Pass([string]$msg) { Write-Host "  [ok]   $msg" -ForegroundColor Green }
function Write-Fail([string]$msg) {
    Write-Host "  [FAIL] $msg" -ForegroundColor Red
    $script:failures += $msg
}
function Write-Skip([string]$msg) { Write-Host "  [skip] $msg" -ForegroundColor Yellow }
function Show-Tail([string]$text, [int]$lines = 12) {
    ($text -split "`r?`n" | Select-Object -Last $lines) | ForEach-Object { Write-Host "         $_" -ForegroundColor DarkGray }
}

# Windows PowerShell 5.1 在 $ErrorActionPreference='Stop' 下，原生程序往 stderr 写一行
# 就会被当成终止错误抛出来（NativeCommandError），把整步结果吞掉。全部改走临时文件收口，
# 7 和 5.1 行为一致。
function Invoke-Capture([string]$Exe, [string[]]$Arguments) {
    $tmp = [System.IO.Path]::GetTempFileName()
    $previous = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        & $Exe @Arguments *> $tmp
        $text = Get-Content -LiteralPath $tmp -Raw
        if ($null -eq $text) { return '' }
        return $text
    } finally {
        $ErrorActionPreference = $previous
        Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
    }
}

function Find-NewestMatch([string[]]$patterns) {
    foreach ($pattern in $patterns) {
        $hits = @(Get-ChildItem -Path $pattern -ErrorAction SilentlyContinue |
            Where-Object { -not $_.PSIsContainer } |
            Sort-Object Name -Descending)
        if ($hits.Count -gt 0) { return $hits[0].FullName }
    }
    return $null
}

function Resolve-Blender([string]$explicit) {
    if ($explicit) {
        if (Test-Path -LiteralPath $explicit) {
            return @{ Path = (Resolve-Path -LiteralPath $explicit).Path; Source = '-Blender 参数' }
        }
        return @{ Error = "指定的 Blender 路径不存在：$explicit" }
    }
    if ($env:BLENDER_EXE) {
        if (Test-Path -LiteralPath $env:BLENDER_EXE) {
            return @{ Path = (Resolve-Path -LiteralPath $env:BLENDER_EXE).Path; Source = '环境变量 BLENDER_EXE' }
        }
        return @{ Error = "环境变量 BLENDER_EXE 指向的文件不存在：$env:BLENDER_EXE" }
    }
    $cmd = Get-Command blender -ErrorAction SilentlyContinue
    if ($cmd) { return @{ Path = $cmd.Source; Source = 'PATH' } }

    # 便携安装惯例：从仓库目录往上找 Tools\Blender-*\blender.exe
    $dir = Get-Item -LiteralPath $Root
    for ($depth = 0; $depth -lt 5 -and $null -ne $dir; $depth++) {
        $found = Find-NewestMatch @(
            (Join-Path $dir.FullName 'Tools\Blender-*\blender.exe'),
            (Join-Path $dir.FullName 'blender\blender.exe')
        )
        if ($found) {
            return @{ Path = $found; Source = "仓库上 $depth 层的 Tools\ 目录" }
        }
        $dir = $dir.Parent
    }

    $found = Find-NewestMatch @(
        'C:\Program Files\Blender Foundation\Blender*\blender.exe',
        'C:\Program Files (x86)\Blender Foundation\Blender*\blender.exe',
        '/Applications/Blender.app/Contents/MacOS/Blender',
        '/Applications/Blender*/Blender.app/Contents/MacOS/Blender',
        '/usr/bin/blender',
        '/usr/local/bin/blender',
        '/snap/bin/blender',
        '/opt/blender/blender'
    )
    if ($found) { return @{ Path = $found; Source = '系统常规安装位置' } }
    return @{ Error = '没找到 blender.exe' }
}

function Resolve-Python([string]$explicit) {
    if ($explicit) {
        if (Test-Path -LiteralPath $explicit) {
            return @{ Path = (Resolve-Path -LiteralPath $explicit).Path; Source = '-Python 参数' }
        }
        return @{ Error = "指定的 Python 路径不存在：$explicit" }
    }
    if (Test-Path -LiteralPath $VenvPython) {
        return @{ Path = $VenvPython; Source = 'mcp_server\.venv' }
    }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { return @{ Path = $cmd.Source; Source = 'PATH（没找到 .venv，用系统 Python）' } }
    $cmd = Get-Command py -ErrorAction SilentlyContinue
    if ($cmd) { return @{ Path = $cmd.Source; Source = 'py 启动器' } }
    return @{ Error = '没找到 Python：装一个 3.10+，或在 mcp_server 下建 .venv' }
}

function Resolve-Node([string]$explicit) {
    # 明确给了路径（参数或环境变量）就不允许回退 PATH：打错的路径要当场报出来
    if ($explicit) {
        if (Test-Path -LiteralPath $explicit -PathType Leaf) {
            return @{ Path = (Resolve-Path -LiteralPath $explicit).Path; Source = '-NodeExe 参数' }
        }
        return @{ Error = "指定的 node 不存在：$explicit（按规则不回退 PATH，请检查路径）" }
    }
    if ($env:BLMCP_NODE) {
        if (Test-Path -LiteralPath $env:BLMCP_NODE -PathType Leaf) {
            return @{ Path = (Resolve-Path -LiteralPath $env:BLMCP_NODE).Path; Source = '环境变量 BLMCP_NODE' }
        }
        return @{ Error = "环境变量 BLMCP_NODE 指向的 node 不存在：$($env:BLMCP_NODE)（按规则不回退 PATH）" }
    }
    $cmd = Get-Command node -ErrorAction SilentlyContinue
    if ($cmd) { return @{ Path = $cmd.Source; Source = 'PATH' } }
    return @{ Skip = $true; Reason = 'PATH 里没有 node（页面脚本自检不硬依赖 node）' }
}

# ---------------------------------------------------------------------------
Write-Step '1/23 文件齐备'
$required = @(
    'blender_mcp_bridge\blender_manifest.toml',
    'blender_mcp_bridge\__init__.py',
    'mcp_server\pyproject.toml',
    'mcp_server\blender_mcp_bridge_mcp\server.py',
    'mcp_server\blender_mcp_bridge_mcp\inbox.py',
    'mcp_server\blender_mcp_bridge_mcp\host\index.html',
    'README.md',
    'NOTES.md'
)
$missing = @($required | Where-Object { -not (Test-Path -LiteralPath (Join-Path $Root $_)) })
if ($missing.Count -eq 0) { Write-Pass "核心文件齐全（$($required.Count) 个）" }
else { Write-Fail "缺少文件：$($missing -join ', ')" }

# ---------------------------------------------------------------------------
Write-Step '2/23 定位 Blender'
$resolved = Resolve-Blender $Blender
if ($resolved.Error) {
    $Blender = ''  # 清空，后面的步骤统一跳过，避免拿无效路径去调用
    Write-Fail $resolved.Error
    Write-Host '         已尝试：-Blender 参数 / BLENDER_EXE / PATH / 仓库上 5 层 Tools\Blender-*\' -ForegroundColor DarkGray
    Write-Host '         / C:\Program Files\Blender Foundation\Blender* / macOS 与 Linux 常见路径' -ForegroundColor DarkGray
    Write-Host '         可用 -Blender "<你的 blender.exe 完整路径>" 指定' -ForegroundColor DarkGray
} else {
    $Blender = $resolved.Path
    $version = ((Invoke-Capture $Blender @('--version')) -split "`r?`n" | Select-Object -First 1)
    if (-not $version) { $version = '（--version 无输出）' }
    Write-Pass "$Blender（$version，来源：$($resolved.Source)）"
}

# ---------------------------------------------------------------------------
Write-Step '3/23 扩展 manifest 校验'
if ($Blender -and (Test-Path -LiteralPath $ExtDir)) {
    $output = Invoke-Capture $Blender @('--command', 'extension', 'validate', $ExtDir)
    if ($output -match 'Success parsing TOML') { Write-Pass 'manifest 合法' }
    else { Write-Fail 'manifest 校验失败'; Show-Tail $output }

    # 版本号散在 5 个文件里，最容易被忘掉一个：装上去看着是新的，其实没变。
    $versions = [ordered]@{}
    $sources = @(
        @{ Key = 'manifest'; File = (Join-Path $ExtDir 'blender_manifest.toml'); Pattern = '(?m)^version = "([^"]+)"' },
        @{ Key = 'addon'; File = (Join-Path $ExtDir 'blmcp\ops.py'); Pattern = 'ADDON_VERSION = "([^"]+)"' },
        @{ Key = 'pyproject'; File = (Join-Path $McpRoot 'pyproject.toml'); Pattern = '(?m)^version = "([^"]+)"' },
        @{ Key = 'package'; File = (Join-Path $McpRoot 'blender_mcp_bridge_mcp\__init__.py'); Pattern = '__version__ = "([^"]+)"' },
        @{ Key = 'mcpserver'; File = (Join-Path $McpRoot 'blender_mcp_bridge_mcp\server.py'); Pattern = 'version="([0-9][^"]*)"' }
    )
    foreach ($source in $sources) {
        if (Test-Path -LiteralPath $source.File) {
            $text = Get-Content -LiteralPath $source.File -Raw
            if ($text -match $source.Pattern) { $versions[$source.Key] = $Matches[1] }
        }
    }
    $distinct = @($versions.Values | Sort-Object -Unique)
    $shown = ($versions.GetEnumerator() | ForEach-Object { "$($_.Key)=$($_.Value)" }) -join ' '
    if ($distinct.Count -eq 1 -and $versions.Count -eq 5) {
        Write-Pass "版本号一致：$($distinct[0])（$shown）"
    } else {
        Write-Fail "版本号不一致：$shown"
    }
} else {
    Write-Skip '跳过：没有可用的 Blender'
}

# ---------------------------------------------------------------------------
Write-Step '4/23 代码可编译'
$resolvedPy = Resolve-Python $Python
$Py = ''
if ($resolvedPy.Error) {
    Write-Fail $resolvedPy.Error
} else {
    $Py = $resolvedPy.Path
    $output = Invoke-Capture $Py @('-m', 'compileall', '-q', $ExtDir, (Join-Path $McpRoot 'blender_mcp_bridge_mcp'))
    if ($LASTEXITCODE -eq 0) { Write-Pass "插件与 MCP Server 编译通过（$Py，来源：$($resolvedPy.Source)）" }
    else { Write-Fail '编译失败'; Show-Tail $output }
}

# ---------------------------------------------------------------------------
Write-Step '5/23 Blender 后台协议冒烟'
if ($Blender) {
    $smoke = Join-Path $Tests 'smoke_bridge.py'
    $output = Invoke-Capture $Blender @('-b', '--factory-startup', '--python-exit-code', '1', '--python', $smoke)
    if ($output -match 'SMOKE OK') {
        $passed = ([regex]::Matches($output, '"ok": true')).Count
        Write-Pass "只读链路通过（$passed 项断言）"
    } else {
        Write-Fail '后台冒烟失败'
        Show-Tail $output 25
    }
} else {
    Write-Skip '跳过：没有可用的 Blender'
}

# ---------------------------------------------------------------------------
Write-Step '6/23 MCP 工具冒烟（对着假桥接，不需要 Blender）'
if ($Py) {
    $probe = Invoke-Capture $Py @('-c', 'import mcp')
    if ($LASTEXITCODE -ne 0) {
        Write-Fail "当前 Python 里没有 mcp 包（$Py）"
        Write-Host '         修法：cd mcp_server; python -m venv .venv; .\.venv\Scripts\python.exe -m pip install -e .' -ForegroundColor DarkGray
    } else {
        $smoke = Join-Path $Tests 'mcp_smoke.py'
        $output = Invoke-Capture $Py @($smoke)
        if ($output -match 'MCP OK') {
            $passed = ([regex]::Matches($output, '\[ok\]')).Count
            Write-Pass "MCP 工具通过（$passed 项）"
        } else {
            Write-Fail 'MCP 冒烟失败'
            Show-Tail $output 25
        }
    }
} else {
    Write-Skip '跳过：没有可用的 Python'
}

# ---------------------------------------------------------------------------
Write-Step '7/23 暂停门控冒烟（对着假桥接，不需要 Blender）'
if ($Py) {
    $pauseSmoke = Join-Path $Tests 'mcp_pause_smoke.py'
    $output = Invoke-Capture $Py @($pauseSmoke)
    if ($output -match 'PAUSE OK') {
        $passed = ([regex]::Matches($output, '\[ok\]')).Count
        Write-Pass "暂停状态机与写门控通过（$passed 项）"
    } else {
        Write-Fail '暂停门控冒烟失败'
        Show-Tail $output 25
    }
} else {
    Write-Skip '跳过：没有可用的 Python'
}

# ---------------------------------------------------------------------------
Write-Step '8/23 大帧回归（BridgeClient 真实路径）'
if ($Py) {
    $frameTest = Join-Path $Tests 'client_frame_test.py'
    $output = Invoke-Capture $Py @($frameTest)
    if ($output -match 'FRAME OK') {
        $passed = ([regex]::Matches($output, '\[ok\]')).Count
        Write-Pass "BridgeClient 收到 >64 KiB 帧（$passed 项）"
    } else {
        Write-Fail '大帧回归失败（读循环可能被行上限打死）'
        Show-Tail $output 20
    }
} else {
    Write-Skip '跳过：没有可用的 Python'
}

# ---------------------------------------------------------------------------
Write-Step '9/23 宿主页面 SSE 结构（真 server + 假桥接，不需要 Blender）'
if ($Py) {
    $sseTest = Join-Path $Tests 'host_sse_test.py'
    $output = Invoke-Capture $Py @($sseTest)
    if ($output -match 'HOST SSE OK') {
        $passed = ([regex]::Matches($output, '\[ok\]')).Count
        Write-Pass "宿主页面 /events 结构正常（$passed 项断言：frame.image 嵌在 frame 里且非空）"
    } else {
        Write-Fail '宿主页面 SSE 结构不对（浏览器可能永远停在「还没有帧」）'
        Show-Tail $output 25
    }
} else {
    Write-Skip '跳过：没有可用的 Python'
}

# ---------------------------------------------------------------------------
Write-Step '10/23 相位馈值（新起 server 首调 bridge_status）'
if ($Py) {
    $gateTest = Join-Path $Tests 'gate_parity_test.py'
    $output = Invoke-Capture $Py @($gateTest)
    if ($output -match 'GATE OK') {
        $passed = ([regex]::Matches($output, '\[ok\]')).Count
        Write-Pass "gate.phase 与插件端相位一致（$passed 项断言）"
    } else {
        Write-Fail 'bridge_status 报的相位与插件端不一致（新进程可能报 IDLE）'
        Show-Tail $output 25
    }
} else {
    Write-Skip '跳过：没有可用的 Python'
}

# ---------------------------------------------------------------------------
Write-Step '11/23 中文名 stdio 往返（cp936 环境，不需要 Blender）'
if ($Py) {
    $utf8Test = Join-Path $Tests 'utf8_stdio_test.py'
    $output = Invoke-Capture $Py @($utf8Test)
    if ($output -match 'UTF8 OK') {
        $passed = ([regex]::Matches($output, '\[ok\]')).Count
        Write-Pass "中文对象名往返不乱码（$passed 项断言：横幅 stdio=utf-8 + 名字逐字相等）"
    } else {
        Write-Fail '中文名往返坏了（stdin/stdout 可能还在 cp936）'
        Show-Tail $output 25
    }
} else {
    Write-Skip '跳过：没有可用的 Python'
}

# ---------------------------------------------------------------------------
Write-Step '12/23 建模工具协议与错误分支（真 server + 假桥接，不需要 Blender）'
if ($Py) {
    $modelingTest = Join-Path $Tests 'modeling_tools_test.py'
    $output = Invoke-Capture $Py @($modelingTest)
    if ($output -match 'MODELING OK') {
        $passed = ([regex]::Matches($output, '\[ok\]')).Count
        Write-Pass "create/delete/material/modifier 全通（$passed 项断言：重名、删相机要 force、材质按名字复用、未知参数都被拦住）"
    } else {
        Write-Fail '建模工具协议或错误分支不对'
        Show-Tail $output 30
    }
} else {
    Write-Skip '跳过：没有可用的 Python'
}

# ---------------------------------------------------------------------------
Write-Step '13/23 open_blender 复用与端口占用（不需要 Blender）'
if ($Py) {
    $openTest = Join-Path $Tests 'open_blender_test.py'
    $output = Invoke-Capture $Py @($openTest)
    if ($output -match 'OPEN OK') {
        $passed = ([regex]::Matches($output, '\[ok\]')).Count
        Write-Pass "探测路径 + 已有桥接复用 + 端口被占明确报错（$passed 项断言）"
    } else {
        Write-Fail 'open_blender 的复用/端口判断不对'
        Show-Tail $output 30
    }
} else {
    Write-Skip '跳过：没有可用的 Python'
}

Write-Step '14/23 写文件白名单与宿主页面端口（不需要 Blender）'
if ($Py) {
    $saveTest = Join-Path $Tests 'save_export_test.py'
    $output = Invoke-Capture $Py @($saveTest)
    if ($output -match 'SAVE_EXPORT OK') {
        $passed = ([regex]::Matches($output, '\[ok\]')).Count
        Write-Pass "save_blend / export_glb 正向 + 白名单外 / .. / 错误后缀被拒 + 端口冲突在工具返回里可见（$passed 项断言）"
    }
    else {
        Write-Fail '写文件白名单或端口冲突处理不对'
        Show-Tail $output 30
    }
} else {
    Write-Skip '跳过：没有可用的 Python'
}

Write-Step '15/23 补充指令送达与写操作硬闸（真 server + 假桥接 + 宿主页面）'
if ($Py) {
    $humanTest = Join-Path $Tests 'human_gate_test.py'
    $output = Invoke-Capture $Py @($humanTest)
    if ($output -match 'HUMAN_GATE OK') {
        $passed = ([regex]::Matches($output, '\[ok\]')).Count
        Write-Pass "piggyback 夹带 + HUMAN_INTERRUPT 带原文 + 取走即放行 + --no-human-gate（$passed 项断言）"
    }
    else {
        Write-Fail '补充指令的送达或硬闸不对'
        Show-Tail $output 30
    }
} else {
    Write-Skip '跳过：没有可用的 Python'
}

Write-Step '16/23 读也挡一拍与收件箱落盘（真 server + 假桥接，不需要 Blender）'
if ($Py) {
    $deliveryTest = Join-Path $Tests 'human_delivery_test.py'
    $output = Invoke-Capture $Py @($deliveryTest)
    if ($output -match 'HUMAN_DELIVERY OK') {
        $passed = ([regex]::Matches($output, '\[ok\]')).Count
        Write-Pass "抓图带货 + 读挡一拍（只一次）+ 落盘扛重启 + calls_since_pending/seen_at 按事实变（$passed 项断言）"
    }
    else {
        Write-Fail '读闸或收件箱落盘不对'
        Show-Tail $output 30
    }
} else {
    Write-Skip '跳过：没有可用的 Python'
}

Write-Step '17/23 装载已有 .blend（真 server + 假桥接，不需要 Blender）'
if ($Py) {
    $openTest = Join-Path $Tests 'open_blend_test.py'
    $output = Invoke-Capture $Py @($openTest)
    if ($output -match 'OPEN_BLEND OK') {
        $passed = ([regex]::Matches($output, '\[ok\]')).Count
        Write-Pass "open_blend 白名单 / dirty 闸 / 证据字段 / 暂停与待读拦截（$passed 项断言）"
    }
    else {
        Write-Fail 'open_blend 用例没过'
        Show-Tail $output 30
    }
} else {
    Write-Skip '跳过：没有可用的 Python'
}

Write-Step '18/23 宿主页面脚本能跑（真 JS 引擎；没有 node 就跳过）'
$nodeResolved = Resolve-Node $NodeExe
if ($nodeResolved.Error) {
    # 明确给了路径却不存在：直接判失败，不回退 PATH（否则"打错的路径"也会被当成通过）
    Write-Fail $nodeResolved.Error
}
elseif ($Py) {
    $pageTest = Join-Path $Tests 'host_page_js_check.py'
    $pageArgs = @($pageTest)
    if ($nodeResolved.Path) {
        Write-Host ("  node：{0}（来源：{1}）" -f $nodeResolved.Path, $nodeResolved.Source) -ForegroundColor DarkGray
        $pageArgs = @($pageTest, '--node', $nodeResolved.Path)
    } else {
        Write-Host ("  node：未指定（{0}）" -f $nodeResolved.Reason) -ForegroundColor DarkGray
    }
    $output = Invoke-Capture $Py $pageArgs
    if ($output -match 'HOST_PAGE_JS OK') {
        Write-Pass 'node --check 语法通过 + vm 里真执行（EventSource/三个回调/onclick/2 秒 tick/onopen 信号）'
    }
    elseif ($output -match 'HOST_PAGE_JS SKIP') {
        Write-Skip '跳过：没有 node（页面脚本自检不硬依赖 node；想跑就用 -NodeExe 或设 BLMCP_NODE 指过去）'
    }
    else {
        Write-Fail '宿主页面脚本跑不起来（0.6.0 就是这样被推上去的：一行 }; 整页 SyntaxError）'
        Show-Tail $output 24
    }
} else {
    Write-Skip '跳过：没有可用的 Python'
}

# ---------------------------------------------------------------------------
Write-Step '19/23 dirty 闸真机用例（blender -b；没有 Blender 就跳过）'
if ($Blender) {
    $dirtyLog = Join-Path $env:TEMP 'blmcp_dirty_gate_step19.log'
    $output = Invoke-Capture $Blender @('-b', '--factory-startup', '--python-exit-code', '1',
        '--python', (Join-Path $Tests 'dirty_gate_real_test.py'))
    Set-Content -LiteralPath $dirtyLog -Value $output -Encoding utf8
    if ($output -match 'DIRTY_GATE OK') {
        $passed = ([regex]::Matches($output, '"ok": true')).Count
        Write-Pass "真 Blender 里 dirty 闸挡得住 agent 的写（$passed 项断言：undo 进栈、自记账单独也拦、force 后旧对象消失）"
    }
    else {
        Write-Fail 'dirty 闸真机用例没过（写操作没进 undo 栈 / 自记账没生效）'
        Show-Tail $output 30
    }
}
else {
    Write-Skip '跳过：没有可用的 Blender（这条必须真 Blender，假桥接注入 dirty 验不到）'
}

# ---------------------------------------------------------------------------
Write-Step '20/23 几何断言（真 blender -b：图元计数 / decimate 降面 / bevel 加顶点 / 着色）'
if ($Blender) {
    $geometryLog = Join-Path $env:TEMP 'blmcp_geometry_step20.log'
    $output = Invoke-Capture $Blender @('-b', '--factory-startup', '--python-exit-code', '1',
        '--python', (Join-Path $Tests 'geometry_test.py'))
    Set-Content -LiteralPath $geometryLog -Value $output -Encoding utf8
    if ($output -match 'GEOMETRY OK') {
        $passed = ([regex]::Matches($output, '"ok": true')).Count
        Write-Pass "几何计数按事实对上（$passed 项断言：ico 12/20 与 42/80、cone 13/13、circle 8/1 与 8/0、旧默认 sphere 482）"
    }
    else {
        Write-Fail '几何断言没过（图元参数/decimate/bevel/着色有一项不对）'
        Show-Tail $output 30
    }
}
else {
    Write-Skip '跳过：没有可用的 Blender（这些数字必须真 Blender 数）'
}

# ---------------------------------------------------------------------------
Write-Step '21/23 组装断言（真 blender -b：批量删/undo、复制、改名、相对变换、选择+导出、设父）'
if ($Blender) {
    $assemblyLog = Join-Path $env:TEMP 'blmcp_assembly_step21.log'
    $output = Invoke-Capture $Blender @('-b', '--factory-startup', '--python-exit-code', '1',
        '--python', (Join-Path $Tests 'assembly_test.py'))
    Set-Content -LiteralPath $assemblyLog -Value $output -Encoding utf8
    if ($output -match 'ASSEMBLY OK') {
        $passed = ([regex]::Matches($output, '"ok": true')).Count
        Write-Pass "组装断言全绿（$passed 项：103 个批量删一次 undo 回 103、复制 8/8 顶点、改名冲突、相对 5→6、相对弧度 90/180、deg 与 rad 等效、同给拒绝、绝对值仍是 1.5708、选 2 个导出、设父世界矩阵 0 偏差）"
    }
    else {
        Write-Fail '组装断言没过（批量删除 / 复制 / 改名 / 相对变换 / 选择导出 / 设父有一项不对）'
        Show-Tail $output 30
    }
}
else {
    Write-Skip '跳过：没有可用的 Blender（批量 undo 与几何计数必须真 Blender）'
}

# ---------------------------------------------------------------------------
Write-Step '22/23 批 C 断言（真 blender -b：boolean 挖洞 / set_visibility / set_view NO_VIEWPORT）'
if ($Blender) {
    $phase7cLog = Join-Path $env:TEMP 'blmcp_phase7c_step22.log'
    $output = Invoke-Capture $Blender @('-b', '--factory-startup', '--python-exit-code', '1',
        '--python', (Join-Path $Tests 'phase7c_test.py'))
    Set-Content -LiteralPath $phase7cLog -Value $output -Encoding utf8
    if ($output -match 'PHASE7C OK') {
        $passed = ([regex]::Matches($output, '"ok": true')).Count
        Write-Pass "批 C 断言全绿（$passed 项：boolean 12 顶点 / 12 面、操作数校验、FAST→FLOAT、可见性原生属性、set_view NO_VIEWPORT）"
    }
    else {
        Write-Fail '批 C 断言没过（boolean / set_visibility / set_view 有一项不对）'
        Show-Tail $output 30
    }
}
else {
    Write-Skip '跳过：没有可用的 Blender（boolean 几何变化必须真 Blender）'
}

# ---------------------------------------------------------------------------
Write-Step '23/23 批 C 断言（真 blender -b：remove_modifier / mute 开关 / 自由机位与视口 shading）'
if ($Blender) {
    $phase7dLog = Join-Path $env:TEMP 'blmcp_phase7d_step23.log'
    $output = Invoke-Capture $Blender @('-b', '--factory-startup', '--python-exit-code', '1',
        '--python', (Join-Path $Tests 'phase7d_test.py'))
    Set-Content -LiteralPath $phase7dLog -Value $output -Encoding utf8
    if ($output -match 'PHASE7D OK') {
        $passed = ([regex]::Matches($output, '"ok": true')).Count
        Write-Pass "0.9.3/0.9.4 断言全绿（$passed 项：删修改器几何回退 / mute 落盘 / 自由机位与 shading 参数校验和 NO_VIEWPORT）"
    }
    else {
        Write-Fail '0.9.3/0.9.4 断言没过（remove_modifier / mute / 自由机位 / shading 有一项不对）'
        Show-Tail $output 30
    }
}
else {
    Write-Skip '跳过：没有可用的 Blender（修改器与几何回退必须真 Blender）'
}

# ---------------------------------------------------------------------------
if ($Gui) {
    Write-Step '附加 1/5：GUI 抓帧验证（会弹出 Blender 窗口）'
    if ($Blender) {
        $resultPath = Join-Path $Tests '_gui_result.json'
        if (Test-Path -LiteralPath $resultPath) { Remove-Item -LiteralPath $resultPath -Force }
        $output = Invoke-Capture $Blender @('--factory-startup', '--python', (Join-Path $Tests 'gui_capture.py'))
        if ((Test-Path -LiteralPath $resultPath) -and -not ((Get-Content -LiteralPath $resultPath -Raw) -match '"failures": \[\s*\]')) {
            Write-Fail 'GUI 抓帧失败'
            Show-Tail (Get-Content -LiteralPath $resultPath -Raw) 20
        } elseif ($output -match 'GUI OK') {
            Write-Pass '视口抓帧与推流正常'
        } else {
            Write-Fail 'GUI 验证没有产出结果'
            Show-Tail $output 20
        }
    } else {
        Write-Skip '跳过：没有可用的 Blender'
    }

    Write-Step '附加 2/5：GUI 写链路（Blender 自己的 timers，不手动 pump）'
    if ($Blender) {
        $writeResult = Join-Path $Tests '_gui_write_result.json'
        if (Test-Path -LiteralPath $writeResult) { Remove-Item -LiteralPath $writeResult -Force }
        $output = Invoke-Capture $Blender @('--factory-startup', '--python', (Join-Path $Tests 'gui_write.py'))
        if ((Test-Path -LiteralPath $writeResult) -and -not ((Get-Content -LiteralPath $writeResult -Raw) -match '"failures": \[\s*\]')) {
            Write-Fail 'GUI 写链路失败'
            Show-Tail (Get-Content -LiteralPath $writeResult -Raw) 25
        } elseif ($output -match 'GUI WRITE OK') {
            Write-Pass '暂停交接与结构化写在真实事件循环下正常'
        } else {
            Write-Fail 'GUI 写链路没有产出结果'
            Show-Tail $output 20
        }
    } else {
        Write-Skip '跳过：没有可用的 Blender'
    }

    Write-Step '附加 3/5：GUI dirty 闸（保存之后的新改动仍要拦住 open_blend）'
    if ($Blender) {
        $dirtyGuiResult = Join-Path $Tests '_gui_dirty_gate_result.json'
        if (Test-Path -LiteralPath $dirtyGuiResult) { Remove-Item -LiteralPath $dirtyGuiResult -Force }
        $output = Invoke-Capture $Blender @('--factory-startup', '--python', (Join-Path $Tests 'gui_dirty_gate.py'))
        if ((Test-Path -LiteralPath $dirtyGuiResult) -and -not ((Get-Content -LiteralPath $dirtyGuiResult -Raw) -match '"failures": \[\s*\]')) {
            Write-Fail 'GUI dirty 闸失败'
            Show-Tail (Get-Content -LiteralPath $dirtyGuiResult -Raw) 25
        } elseif ($output -match 'GUI_DIRTY_GATE OK') {
            Write-Pass '保存清掉自己的账，下一次写又置上；force=False 仍被 DIRTY_FILE 拒'
        } else {
            Write-Fail 'GUI dirty 闸没有产出结果'
            Show-Tail $output 20
        }
    } else {
        Write-Skip '跳过：没有可用的 Blender'
    }

    Write-Step '附加 4/5：GUI 0.9.2 验收（boolean 挖洞 + set_view 六视角 + 两张截图）'
    if ($Blender) {
        $gui092Result = Join-Path $Tests '_gui_092_result.json'
        if (Test-Path -LiteralPath $gui092Result) { Remove-Item -LiteralPath $gui092Result -Force }
        $output = Invoke-Capture $Blender @('--factory-startup', '--python', (Join-Path $Tests 'gui_092.py'))
        if ((Test-Path -LiteralPath $gui092Result) -and -not ((Get-Content -LiteralPath $gui092Result -Raw) -match '"failures": \[\s*\]')) {
            Write-Fail 'GUI 0.9.2 验收失败'
            Show-Tail (Get-Content -LiteralPath $gui092Result -Raw) 25
        } elseif ($output -match 'GUI 092 OK') {
            Write-Pass 'boolean 挖洞可见、front 视线 +Y、六个 preset 全过；截图 acceptance\0.9.2_boolean_hole.png / 0.9.2_set_view.png'
        } else {
            Write-Fail 'GUI 0.9.2 验收没有产出结果'
            Show-Tail $output 20
        }
    } else {
        Write-Skip '跳过：没有可用的 Blender'
    }

    Write-Step '附加 5/5：GUI 0.9.4 验收（任意机位轴映射 + 正面 3/4 + STUDIO/FLAT 视口对比）'
    if ($Blender) {
        $gui093Result = Join-Path $Tests '_gui_093_result.json'
        if (Test-Path -LiteralPath $gui093Result) { Remove-Item -LiteralPath $gui093Result -Force }
        $output = Invoke-Capture $Blender @('--factory-startup', '--python', (Join-Path $Tests 'gui_093.py'))
        if ((Test-Path -LiteralPath $gui093Result) -and -not ((Get-Content -LiteralPath $gui093Result -Raw) -match '"failures": \[\s*\]')) {
            Write-Fail 'GUI 0.9.4 验收失败'
            Show-Tail (Get-Content -LiteralPath $gui093Result -Raw) 25
        } elseif ($output -match 'GUI 093 OK') {
            Write-Pass '任意机位 az=0/90/180/-90 落点正确、-45°/18° 视线一致、FLAT 明显压平面间明暗差；截图 acceptance\0.9.4_view_angle.png / 0.9.4_shading_flat.png'
        } else {
            Write-Fail 'GUI 0.9.4 验收没有产出结果'
            Show-Tail $output 20
        }
    } else {
        Write-Skip '跳过：没有可用的 Blender'
    }
}

if ($failures.Count -eq 0) {
    Write-Host 'CHECK OK —— 全部通过' -ForegroundColor Green
    exit 0
}
Write-Host "CHECK FAIL —— $($failures.Count) 项失败" -ForegroundColor Red
$failures | ForEach-Object { Write-Host "  - $_" -ForegroundColor Red }
exit 1
