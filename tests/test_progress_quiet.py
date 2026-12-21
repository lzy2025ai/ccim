"""干活进度推送不碰正在打字的输入框，也不整块重建消息区（#884）：
输入框那一栏只在开始、结束干活时重画；消息区按块重画，没变的块留着原来的元素；侧边对话标签上的圈只在开始、结束时重画。"""
import json
from pathlib import Path
import shutil
import subprocess
import unittest

HTML = Path(__file__).resolve().parents[1] / "ccim/web.html"


def block(html, start, end):
    i = html.index(start)
    return html[i:html.index(end, i)]


def run(code):
    r = subprocess.run(["node", "-e", code], capture_output=True, text=True, timeout=10)
    if r.returncode:
        raise AssertionError(r.stderr)
    return r.stdout.strip()


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class ProgressQuietTests(unittest.TestCase):
    def setUp(self):
        self.html = HTML.read_text(encoding="utf-8")

    def test_progress_redraws_composer_only_on_busy_change(self):
        # 推送处理整段拿出来跑，没给的全局名字都换成记次数的空函数
        on_event = block(self.html, "function onEvent(ev){", "// ================= 路由")
        script = r"""
const assert = require("node:assert/strict");
const calls = {};
const env = {
  EMBED: false, EMBED_DESK: false, EMBED_APP: false, proj: null, sched: null, SKC: null, WS: null,
  current: {view: "chats"}, stallSeen: new Set(), S: {chats: [], me: "m"},
  LOCAL_EVENTS: new Set(), STATUS_EVENTS: new Set(["bg", "brief"]),
  detail: {id: "c", log: [], busy: false, progress: null},
  setTimeout: () => 0, clearTimeout: () => {},
};
const scope = new Proxy(env, {
  has: (t, k) => k in t || !(k in globalThis),
  get: (t, k) => k in t ? t[k] : k === Symbol.unscopables ? undefined : (...a) => { calls[k] = (calls[k] || 0) + 1; },
  set: (t, k, v) => { t[k] = v; return true; },
});
const onEvent = new Function("scope", "with (scope) { return " + SRC + " }")(scope);
const step = (n) => ({type: "progress", chat: "c", state: "working", steps: ["读取 a" + n], text: "写到第 " + n + " 句"});
onEvent(step(1));
assert.equal(calls.drawComposerState, 1);                 // 开始干活：输入框那一栏换成「停下」
for (let n = 2; n < 12; n++) onEvent(step(n));
assert.equal(calls.drawComposerState, 1);                 // 干活中的进度：不碰输入框那一栏
assert.equal(calls.drawLiveSoon, 10);                     // 只换正在写的那块
onEvent({type: "progress", chat: "c", state: "done", steps: []});
assert.equal(calls.drawComposerState, 2);                 // 做完了：换回发送
onEvent({type: "progress", chat: "other", state: "working", steps: []});
assert.equal(calls.drawComposerState, 2);                 // 别的对话（比如主对话）的进度：更不碰
console.log("ok");
"""
        self.assertEqual(run("const SRC = " + json.dumps(on_event) + ";\n" + script), "ok")

    def test_thread_patch_keeps_unchanged_blocks(self):
        draw = block(self.html, "function drawThread(){", "function patchThread(")
        self.assertIn("patchThread(t, [", draw)                 # 消息区走按块重画
        self.assertNotIn("t.innerHTML = more", draw)
        patch = block(self.html, "function patchThread(t, blocks){", "const SHOW_RECENT")
        # 极简的 DOM：一段 HTML 里用「|」分开就是几个顶层元素
        script = r"""
const assert = require("node:assert/strict");
let moves = 0;
class Node { constructor(h){ this.h = h; this.parentNode = null; } remove(){ const p = this.parentNode; if (p) { p.list.splice(p.list.indexOf(this), 1); this.parentNode = null; } } }
class Box {
  constructor(){ this.list = []; }
  get childNodes(){ return this.list.slice(); }
  get firstChild(){ return this.list[0] || null; }
  insertBefore(n, ref){
    if (n.parentNode === this) moves++;
    n.remove();
    const i = ref ? this.list.indexOf(ref) : this.list.length;
    this.list.splice(i, 0, n); n.parentNode = this;
    for (let k = 0; k < this.list.length; k++) this.list[k].nextSibling = this.list[k + 1] || null;
  }
}
Object.defineProperty(Node.prototype, "nextSibling", {get(){ const p = this.parentNode; return p ? p.list[p.list.indexOf(this) + 1] || null : null; }, set(){}});
const document = {createElement: () => { const tpl = {content: {}}; Object.defineProperty(tpl, "innerHTML", {set(h){ tpl.content.childNodes = h.split("|").map(x => new Node(x)); }}); return tpl; }};
const t = new Box();
const html = () => t.list.map(n => n.h).join("|");

patchThread(t, ["", "a1|a2", "b", "live:1", ""]);
assert.equal(html(), "a1|a2|b|live:1");
const [a1, a2, b] = t.list;

// 干活进度：只有正在写的那块变了，别的元素原样留着、不挪动
moves = 0;
patchThread(t, ["", "a1|a2", "b", "live:2", ""]);
assert.equal(html(), "a1|a2|b|live:2");
assert.deepEqual(t.list.slice(0, 3), [a1, a2, b]);
assert.equal(moves, 0);

// 中间插进一条新的：前后的都留着
patchThread(t, ["", "a1|a2", "new", "b", "live:2", ""]);
assert.equal(html(), "a1|a2|new|b|live:2");
assert.equal(t.list[0], a1); assert.equal(t.list[3], b);
assert.equal(moves, 0);

// 被别处换掉了的块（比如正在写的那块单独换过）：不再拿来用，照新的画
const live = t.list[4]; live.remove(); t.insertBefore(new Node("live:x"), null);
patchThread(t, ["", "a1|a2", "new", "b", "live:2", ""]);
assert.equal(html(), "a1|a2|new|b|live:2");
assert.notEqual(t.list[4], live);

// 同样内容的两块：各对各的；去掉一块、调换顺序也对
patchThread(t, ["b", "b", "a1|a2"]);
assert.equal(html(), "b|b|a1|a2");
assert.equal(t.list.filter(n => n === b).length, 1);
patchThread(t, []);
assert.equal(html(), "");
console.log("ok");
"""
        self.assertEqual(run(patch + script), "ok")

    def test_side_tab_spinner_only_on_busy_change(self):
        tab = block(self.html, "function sideTabEvent(ev){", "function sideGo(")
        script = r"""
const assert = require("node:assert/strict");
let heads = 0;
const drawSideHead = () => heads++;
const SIDE = {tabs: [{id: "s", busy: false, title: "x"}]};
const p = state => sideTabEvent({type: "progress", chat: "s", state});
p("working"); p("working"); p("working");
assert.equal(heads, 1);
p("done");
assert.equal(heads, 2);
console.log("ok");
"""
        self.assertEqual(run(tab + script), "ok")


if __name__ == "__main__":
    unittest.main()
