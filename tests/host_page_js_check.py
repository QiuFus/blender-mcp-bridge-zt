"""宿主页面脚本「在真 JS 引擎里能跑」的自检。

为什么单开一条：0.6.0 推上去的 `index.html` 里多了一行 `};`，整个 `<script>` 块 SyntaxError，
浏览器一行都不执行 —— 状态灯永久"未连接"、预览图不出、发送按钮点不动。而当时的 16 步自检全绿，
因为没有哪一步真的执行过页面脚本（"服务器返回 200 + HTML 里有那串字"不算验过页面）。

两层检查：
  1. `node --check` 抽出来的脚本 —— 抓语法错误（就是上面那一类）。
  2. 在 vm 里用最小 DOM 桩**真的执行**它 —— 抓"语法对但根本没跑起来"：
     断言 EventSource 构造了一次且 URL 是 /events、onopen/onerror/onmessage 都绑上、
     发送按钮的 onclick 绑上、2 秒 tick 注册了、`onopen` 之后 SSE 药丸真的变成"已连接"。

node 的解析规则（与 `check.ps1` 的 `-NodeExe` / `BLMCP_NODE` 一致，这里是同一条规则的第二道）：
  1. `--node <路径>`（check.ps1 透传）
  2. 环境变量 `BLMCP_NODE`
  3. PATH 里的 `node`
  4. 都没有 → 打印 `HOST_PAGE_JS SKIP`、退出 0
  明确给了路径但文件不存在 → `[FAIL]`、退出 1，**不回退 PATH**（静默回退等于把打错的路径当能用）。
  （`BLMCP_PAGE_INDEX` 可指定别的 HTML，负向自检靠它，不碰真实文件。）

    python tests/host_page_js_check.py [--node <node.exe>]
成功打印 HOST_PAGE_JS OK，失败非 0 退出。
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
INDEX = Path(os.environ.get("BLMCP_PAGE_INDEX")
             or (REPO / "mcp_server" / "blender_mcp_bridge_mcp" / "host" / "index.html"))
FAILURES: list[str] = []

HARNESS = r"""
const fs = require('fs');
const vm = require('vm');

const srcPath = process.argv[2];
const src = fs.readFileSync(srcPath, 'utf8');
const problems = [];
const notes = [];

const els = Object.create(null);
function mk(id) {
  return {
    id, textContent: '', className: '', value: '', disabled: false, src: '',
    isConnected: false, childElementCount: 0, onclick: null,
    style: {},
    appendChild() {}, remove() {}, prepend() {},
    get lastElementChild() { return { remove() {} }; },
  };
}
function el(id) {
  if (!els[id]) els[id] = mk(id);
  return els[id];
}

const instances = [];
class EventSource {
  constructor(url) { this.url = url; instances.push(this); }
}

const intervals = [];
const ctx = {
  EventSource,
  document: {
    getElementById: el,
    createElement: (tag) => mk(tag),
  },
  performance: { now: () => 0 },
  fetch: async () => ({ ok: true, json: async () => ({}) }),
  setInterval: (fn, ms) => { intervals.push(ms); return 1; },
  setTimeout: (fn) => 1,
  Image: class { constructor() { this.src = ''; } },
  console, JSON, Date, Math, Object, Array, String, Number, Boolean, Error,
};
ctx.window = ctx;
ctx.globalThis = ctx;

try {
  vm.createContext(ctx);
  vm.runInContext(src, ctx, { filename: 'index.html<script>' });
} catch (e) {
  console.log('  [FAIL] script_executes ' + (e && e.message ? e.message : String(e)));
  console.log('HOST_PAGE_JS FAIL');
  process.exit(1);
}

// 1) SSE 客户端真的被建出来了（脚本跑到底才会走到 connect()）
if (instances.length !== 1) problems.push('EventSource 构造次数 = ' + instances.length + '（应为 1）');
else if (instances[0].url !== '/events') problems.push('EventSource 的 URL = ' + instances[0].url + '（应为 /events）');
const es = instances[0] || {};
for (const hook of ['onopen', 'onerror', 'onmessage']) {
  if (typeof es[hook] !== 'function') problems.push('source.' + hook + ' 没绑上');
}
if (!els['send'] || typeof els['send'].onclick !== 'function') problems.push('发送按钮的 onclick 没绑上');
if (!intervals.some((ms) => ms === 2000)) problems.push('/state 的 2 秒 tick 没注册');
if (!els['link']) problems.push('SSE 药丸（#link）不存在');

// 2) 连上之后要有看得见的信号（这是 INBOX 要的第二件事）
if (typeof es.onopen === 'function') {
  es.onopen();
  if (!els['link'] || !String(els['link'].textContent).includes('SSE 已连接')) {
    problems.push('onopen 之后药丸没变成「SSE 已连接」：' + (els['link'] ? els['link'].textContent : 'missing'));
  }
}

// 3) 帧消息能走到画面与状态灯（不是只绑了不处理）
if (typeof es.onmessage === 'function') {
  es.onmessage({ data: JSON.stringify({ type: 'frame', seq: 7, frame: { image: 'AAAA', capture_ms: 9 }, pause: { status: 'RUNNING' } }) });
  notes.push('frame 之后 status=' + els['status'].textContent + ' seq=' + els['seq'].textContent);
  if (els['status'].textContent !== 'RUNNING') problems.push('处理一帧后状态灯 = ' + els['status'].textContent);
}

if (problems.length) {
  for (const p of problems) console.log('  [FAIL] ' + p);
  console.log('HOST_PAGE_JS FAIL');
  process.exit(1);
}
console.log('  [ok]   script_executes（EventSource("/events") + 三个回调 + onclick + 2 秒 tick）');
console.log('  [ok]   onopen_signal（药丸变成「SSE 已连接」）');
console.log('  [ok]   frame_renders（' + notes.join('；') + '）');
console.log('HOST_PAGE_JS OK');
"""


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'ok' if ok else 'FAIL'}] {name}{'' if ok else ' ' + detail}")
    if not ok:
        FAILURES.append(f"{name}: {detail}")


def resolve_node(explicit: str) -> tuple[str | None, str]:
    """返回 (node 路径, 说明)。显式路径不存在时抛 SystemExit —— 规则见文件头。"""
    given = explicit or os.environ.get("BLMCP_NODE") or ""
    if given:
        path = Path(given)
        if not path.is_file():
            print(f"  [FAIL] node_missing 指定的 node 不存在：{given}（按规则不回退 PATH）")
            print("HOST_PAGE_JS FAIL")
            raise SystemExit(1)
        return str(path), "显式指定"
    found = shutil.which("node")
    if not found:
        return None, "PATH 里没有 node"
    return found, "PATH"


def main() -> int:
    parser = argparse.ArgumentParser(description="宿主页面脚本自检")
    parser.add_argument("--node", default="", help="node 可执行文件路径（不填则按 PATH / BLMCP_NODE）")
    args = parser.parse_args()

    if not INDEX.is_file():
        print(f"  [FAIL] index.html 不在：{INDEX}")
        print("HOST_PAGE_JS FAIL")
        return 1

    html = INDEX.read_text(encoding="utf-8")
    blocks = re.findall(r"<script>(.*?)</script>", html, flags=re.S)
    if len(blocks) != 1:
        print(f"  [FAIL] script 块数量 = {len(blocks)}（应为 1）")
        print("HOST_PAGE_JS FAIL")
        return 1
    script = blocks[0]
    check("script_block_extracted", len(script) > 3000, f"只抽出 {len(script)} 字符")
    # 药丸的初始文案写在 HTML 里（脚本只负责改它），所以这条对着 HTML 断言
    check("link_pill_in_markup",
          'id="link"' in html and "SSE 未连接" in html, "HTML 里没有 #link 药丸或初始文案")

    node, source = resolve_node(args.node)
    if not node:
        print(f"  [skip] {source} —— 页面脚本的自检跳过（不硬依赖 node）")
        print("HOST_PAGE_JS SKIP")
        return 0
    print(f"  node = {node}（来源：{source}）")

    workdir = Path(tempfile.mkdtemp(prefix="blmcp_pagejs_"))
    script_path = workdir / "page.js"
    script_path.write_text(script, encoding="utf-8")

    syntax = subprocess.run([node, "--check", str(script_path)],
                            capture_output=True, text=True, encoding="utf-8", errors="replace")
    detail = (syntax.stderr or syntax.stdout or "").strip().splitlines()
    check("node_syntax_check", syntax.returncode == 0, " / ".join(detail[:3]))

    harness_path = workdir / "harness.js"
    harness_path.write_text(HARNESS, encoding="utf-8")
    run = subprocess.run([node, str(harness_path), str(script_path)],
                         capture_output=True, text=True, encoding="utf-8", errors="replace")
    print((run.stdout or "").rstrip())

    if FAILURES or run.returncode != 0:
        print((run.stderr or "").strip()[:600])
        print("HOST_PAGE_JS FAIL")
        return 1
    print("HOST_PAGE_JS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
