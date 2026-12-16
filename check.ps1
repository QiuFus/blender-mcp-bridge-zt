<#
.SYNOPSIS
    Blender MCP Bridge 无人值守自检。
.DESCRIPTION
    依次检查：文件齐备 → manifest → 代码可编译 → Blender 后台协议冒烟 → MCP 工具冒烟。
    加 -Gui 额外跑一次 GUI 抓帧验证（会短暂弹出 Blender 窗口）。
    全部通过返回 0，任一失败返回 1。
.EXAMPLE
    .\check.ps1
.EXAMPLE
    .\check.ps1 -Gui -Blender "C:\Tools\Blender-5.3.1\blender.exe"
#>
[CmdletBinding()]
param(
    [string]$Blender = $env:BLENDER_EXE,
    [string]$Python = '',
    [switch]$Gui
)

$ErrorActionPreference = 'Stop'
$Root = $PSScriptRoot
$ExtDir = Join-Path $Root 'blender_mcp_bridge'
$McpRoot = Join-Path $Root 'mcp_server'
$Tests = Join-Path $Root 'tests'
$VenvPython = Join-Path $McpRoot '.venv\Scripts\python.exe'
if (-not $Python) { $Python = $VenvPython }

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

# ---------------------------------------------------------------------------
Write-Step '1/6 文件齐备'
$required = @(
    'blender_mcp_bridge\blender_manifest.toml',
    'blender_mcp_bridge\__init__.py',
    'mcp_server\pyproject.toml',
    'mcp_server\blender_mcp_bridge_mcp\server.py',
    'mcp_server\blender_mcp_bridge_mcp\host\index.html',
    'README.md',
    'NOTES.md'
)
$missing = @($required | Where-Object { -not (Test-Path -LiteralPath (Join-Path $Root $_)) })
if ($missing.Count -eq 0) { Write-Pass "核心文件齐全（$($required.Count) 个）" }
else { Write-Fail "缺少文件：$($missing -join ', ')" }

# ---------------------------------------------------------------------------
Write-Step '2/6 定位 Blender'
if (-not $Blender) {
    $cmd = Get-Command blender -ErrorAction SilentlyContinue
    if ($cmd) { $Blender = $cmd.Source }
}
if (-not $Blender -or -not (Test-Path -LiteralPath $Blender)) {
    Write-Fail '没找到 blender.exe：用 -Blender 指定，或设置环境变量 BLENDER_EXE'
} else {
    $version = (& $Blender --version 2>&1 | Select-Object -First 1)
    Write-Pass "$Blender（$version）"
}

# ---------------------------------------------------------------------------
Write-Step '3/6 扩展 manifest 校验'
if ($Blender -and (Test-Path -LiteralPath $ExtDir)) {
    $output = (& $Blender --command extension validate $ExtDir 2>&1 | Out-String)
    if ($output -match 'Success parsing TOML') { Write-Pass 'manifest 合法' }
    else { Write-Fail 'manifest 校验失败'; Show-Tail $output }
} else {
    Write-Skip '跳过：没有可用的 Blender'
}

# ---------------------------------------------------------------------------
Write-Step '4/6 代码可编译'
if (Test-Path -LiteralPath $Python) {
    $output = (& $Python -m compileall -q $ExtDir (Join-Path $McpRoot 'blender_mcp_bridge_mcp') 2>&1 | Out-String)
    if ($LASTEXITCODE -eq 0) { Write-Pass "插件与 MCP Server 编译通过（$Python）" }
    else { Write-Fail '编译失败'; Show-Tail $output }
} else {
    Write-Fail "找不到 Python：$Python（先在 mcp_server 下建 venv）"
}

# ---------------------------------------------------------------------------
Write-Step '5/6 Blender 后台协议冒烟'
if ($Blender) {
    $smoke = Join-Path $Tests 'smoke_bridge.py'
    $output = (& $Blender -b --factory-startup --python-exit-code 1 --python $smoke 2>&1 | Out-String)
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
Write-Step '6/6 MCP 工具冒烟（对着假桥接，不需要 Blender）'
if (Test-Path -LiteralPath $Python) {
    $smoke = Join-Path $Tests 'mcp_smoke.py'
    $output = (& $Python $smoke 2>&1 | Out-String)
    if ($output -match 'MCP OK') {
        $passed = ([regex]::Matches($output, '\[ok\]')).Count
        Write-Pass "MCP 工具通过（$passed 项）"
    } else {
        Write-Fail 'MCP 冒烟失败'
        Show-Tail $output 25
    }
} else {
    Write-Skip '跳过：没有可用的 Python'
}

# ---------------------------------------------------------------------------
if ($Gui) {
    Write-Step '附加：GUI 抓帧验证（会弹出 Blender 窗口）'
    if ($Blender) {
        $resultPath = Join-Path $Tests '_gui_result.json'
        if (Test-Path -LiteralPath $resultPath) { Remove-Item -LiteralPath $resultPath -Force }
        $output = (& $Blender --factory-startup --python (Join-Path $Tests 'gui_capture.py') 2>&1 | Out-String)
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
}

# ---------------------------------------------------------------------------
Write-Host ''
if ($failures.Count -eq 0) {
    Write-Host 'CHECK OK —— 全部通过' -ForegroundColor Green
    exit 0
}
Write-Host "CHECK FAIL —— $($failures.Count) 项失败" -ForegroundColor Red
$failures | ForEach-Object { Write-Host "  - $_" -ForegroundColor Red }
exit 1
