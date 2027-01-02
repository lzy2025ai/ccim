"""任务面板重画（#809）：内容没变不碰页面；变了只换变了的条目，别的节点留着、在块之间挪位置；正在回复、多选时整页重写。"""
from pathlib import Path
import shutil
import subprocess
import unittest

MOCK = r"""
const assert = require("node:assert/strict");
let replaced = 0, parsed = 0;
class N {                                   // 够用的假节点：元素（有 tag）和文字
  constructor(tag, attrs, kids, text){ this.tag = tag; this.attrs = attrs || {}; this.kids = kids || []; this.nodeValue = text ?? null; this.parent = null; for (const k of this.kids) k.parent = this; }
  get nodeType(){ return this.tag ? 1 : 3; }
  get tagName(){ return this.tag; }
  get className(){ return this.attrs.class || ""; } set className(v){ this.attrs.class = v; }
  get classList(){ return {contains: c => (this.attrs.class || "").split(" ").includes(c)}; }
  get dataset(){ return {k: this.attrs["data-k"]}; }
  get attributes(){ return Object.entries(this.attrs).map(([name, value]) => ({name, value})); }
  hasAttribute(n){ return n in this.attrs; } getAttribute(n){ return this.attrs[n] ?? null; }
  setAttribute(n, v){ this.attrs[n] = v; } removeAttribute(n){ delete this.attrs[n]; }
  get childNodes(){ return this.kids; } get children(){ return this.kids.filter(k => k.tag); }
  get firstElementChild(){ return this.children[0] || null; } get lastElementChild(){ return this.children.at(-1) || null; }
  get isConnected(){ let n = this; while (n.parent) n = n.parent; return n === DOC; }
  isEqualNode(o){ return this.tag === o.tag && this.nodeValue === o.nodeValue && JSON.stringify(Object.entries(this.attrs).sort()) === JSON.stringify(Object.entries(o.attrs).sort())
    && this.kids.length === o.kids.length && this.kids.every((k, i) => k.isEqualNode(o.kids[i])); }
  remove(){ if (this.parent) { this.parent.kids.splice(this.parent.kids.indexOf(this), 1); this.parent = null; } }
  replaceWith(o){ replaced++; const p = this.parent; o.remove(); p.kids[p.kids.indexOf(this)] = o; o.parent = p; this.parent = null; }
  insertBefore(n, ref){ n.remove(); this.kids.splice(ref ? this.kids.indexOf(ref) : this.kids.length, 0, n); n.parent = this; return n; }
  querySelector(sel){ const c = sel.slice(1); for (const k of this.children) { if (k.classList.contains(c)) return k; const hit = k.querySelector(sel); if (hit) return hit; } return null; }
  text(){ return this.tag ? this.kids.map(k => k.text()).join("") : this.nodeValue; }
}
const h = (tag, attrs, ...kids) => new N(tag, attrs, kids.map(k => typeof k === "string" ? new N(null, null, null, k) : k));
const card = ([id, title, doing]) => h("A", {"data-k": id, class: "brow"}, h("B", {}, title), h("SPAN", {class: "kbd"}, doing || ""));
const DOC = h("BODY", {}), document = {createElement: tag => new N(tag.toUpperCase(), {})};
// 假的「页面内容」：{"kpi":"…","bed":<条目的 JSON>}；去掉条目那一段剩下的就是框架
const bedHtml = rows => { let s = ""; for (let i = 0; i < rows.length; i += 16) s += rows.length > 16 ? "<" + rows.slice(i, i + 16).map(r => JSON.stringify(r)).join("") + ">" : rows.slice(i, i + 16).map(r => JSON.stringify(r)).join(""); return s; };
const view = rows => ({rows: rows.map(r => [r[0], JSON.stringify(r)]), html: bedHtml(rows),
                       chunks: rows.length > 16 ? Array.from({length: Math.ceil(rows.length / 16)}, (_, i) => [78 * Math.min(16, rows.length - i * 16), Math.min(16, rows.length - i * 16)]) : null});
const pageOf = (kpi, rows) => `{"kpi":"${kpi}","bed":${bedHtml(rows)}}`;
const build = str => {                      // 整页或框架 → 节点
  const kpi = /"kpi":"(.*?)"/.exec(str)[1], bed = str.slice(str.indexOf('"bed":') + 6, -1);
  const items = [], boxes = [];
  for (const part of bed.split(/[<>]/).filter(Boolean)) { const rows = part.split("][").map((x, i, a) => JSON.parse((i ? "[" : "") + x + (i < a.length - 1 ? "]" : ""))); boxes.push(rows.map(card)); }
  const chunked = bed.startsWith("<");
  return h("DIV", {class: "board"}, h("P", {class: "kpi"}, kpi),
    h("DIV", {class: "glass-bed"}, ...(chunked ? boxes.map(b => h("DIV", {class: "bchunk", style: `--estimate:${78 * b.length}px`}, ...b)) : boxes.flat())));
};
const many = (n, from = 0) => Array.from({length: n}, (_, i) => ["w" + (from + i), "对话" + (from + i), ""]);
const flat = bed => bed.children.flatMap(c => c.classList.contains("bchunk") ? c.children : [c]);
"""


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class BoardPaintTests(unittest.TestCase):
    def source(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        self.assertIn("if (!boardPaint(page, quick || fromStats)) return;", html)
        self.assertIn('<a data-k="${esc(c.id)}" class="brow ', html)           # 条目带着标识，和 waitBlocks 记的对得上
        self.assertIn('<div data-k="g:${esc(g.k)}" class="bstk ', html)
        i = html.index("function domSync(")
        return html[i:html.index("async function renderBoard(", i)]

    def run_js(self, script):
        run = subprocess.run(["node", "-e", self.source() + MOCK + script], capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr[-3000:])

    def test_doing_is_plain_text(self):            # 执行步骤是灰字，不套键帽（#903）
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        row = html[html.index("function boardRow("):html.index("let boardReply = null;")]
        self.assertNotIn("kbd", row)
        self.assertIn('<span class="bdoing">${esc(doing)}</span>', row)
        self.assertIn("个任务在跑${c.bg[0].desc ? `：${esc(c.bg[0].desc)}` : \"\"}</span>", row)
        self.assertIn(".brow.work .bside:has(>.bwho:empty){display:none}", html)

    def test_head_outside_scroller(self):         # 标题和切换不跟着滚（#1200）：概览、某一天都在滚动区 .board 外面
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        for start, end in (("function renderBoardDay(", "const tplMachines"), ("async function renderBoard(", "function renderBoardTodo(")):
            page = html[html.index(start):html.index(end)]
            self.assertLess(page.index('<div class="bpage"><div class="bhead'), page.index('<div class="board"><div class="bgrid">'))
        self.assertNotIn('<div class="board"><div class="bhead', html)
        self.assertNotIn(":has(>.board)", html)

    def test_rounds_follow_open_age(self):        # 等你处理：轮数是小字，跟在开了多久后面，不再单独占一列（#1184）
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        row = html[html.index("function boardRow("):html.index("let boardReply = null;")]
        run = subprocess.run(["node", "-e", r"""
const REASON = {}, boardReply = null, BSEL = null, ICON = {}, q = JSON.stringify, esc = s => s;
const agentOf = id => ({name: id}), iconOf = () => "", boardHref = c => "#/" + c.id, shipOf = () => null, when = () => "16:23", ansAt = () => "", issueTag = () => "";
const waitView = "flat", openAge = () => "开了 4 小时", runFor = () => [5, "分钟"], busyNow = c => c.busy, activeNow = c => c.busy, crewIds = () => [], bgRun = () => null;
""" + row + r"""
const assert = require("node:assert/strict"), c = {id: "a", title: "标题", brief: "汇报", agent: "x", rounds: 18};
const text = h => h.replace(/<[^>]*>/g, "");
const one = boardRow(c, "wait");
assert(text(one).includes("开了 4 小时 · 18 轮") && !one.includes("bround"));
assert(text(boardRow({...c, members: ["b"]}, "wait")).includes("开了 4 小时 · 18 轮 · 群聊 2 人"));
assert(!text(boardRow({...c, rounds: 0}, "wait")).includes("轮"));
const work = boardRow({...c, busy: true}, "work");
assert(work.includes('<span class="bround"><b>5</b><small>分钟</small></span>') && !text(work).includes("18 轮"));
"""], capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr[-3000:])

    def test_frame_sync_keeps_unchanged_nodes(self):
        self.run_js(r"""
const sect = (cls, title, body) => h("DIV", {class: "bsec " + cls}, h("H2", {}, title), body);
const tree = (kpi, work) => h("DIV", {class: "bleft"}, "\n  ", h("P", {class: "kpi"}, kpi), "\n  ",
  ...(work.length ? [sect("", "正在干活", h("DIV", {class: "bwork"}, ...work.map(card))), "\n  "] : []),
  sect("waiting", "等你处理", h("DIV", {class: "glass-bed"}, card(["x", "不归这里管", ""]))), "\n");
const live = tree("5 条", [["a", "甲", "读文件"], ["b", "乙", "跑测试"]]);
DOC.insertBefore(live, null);
const els = () => live.children, [kpi, workSec, waitSec] = els(), work = workSec.kids[1], cards = [...work.kids];
const bed = waitSec.kids[1], kept = bed.kids[0];
domSync(live, tree("5 条", [["a", "甲", "读文件"], ["b", "乙", "跑测试"]]));
domSync(live, tree("6 条", [["a", "甲", "读文件"], ["b", "乙", "写代码"]]));       // 数字和一条进度变了：只改那两处的字
assert.deepEqual(els(), [kpi, workSec, waitSec]);
assert.deepEqual([...work.kids], cards);
assert.deepEqual([kpi.text(), cards[1].text()], ["6 条", "乙写代码"]);
const fresh = tree("6 条", [["a", "甲", "读文件"], ["b", "乙", "写代码"]]); fresh.children[1].attrs["data-x"] = "1";
domSync(live, fresh);                                                             // 属性变了：改属性
assert.equal(workSec.attrs["data-x"], "1");

domSync(live, tree("6 条", [["b", "乙", "写代码"]]));                               // 少了一条在干活的：只拿掉那一条
assert.deepEqual([...work.kids], [cards[1]]);
domSync(live, tree("6 条", [["c", "丙", "新来的"], ["b", "乙", "写代码"]]));          // 多了一条：只插进这一条
assert.deepEqual([work.kids.length, work.kids[1]], [2, cards[1]]);

domSync(live, tree("6 条", []));                                                  // 没有在干活的了：整栏拿掉，「等你处理」那一栏不受牵连
assert.deepEqual(els(), [kpi, waitSec]);
domSync(live, tree("6 条", [["d", "丁", "又开始了"]]));                              // 又有了：插回来
assert.deepEqual([els().length, els()[0], els()[2]], [3, kpi, waitSec]);
assert.equal(els()[1].text(), "正在干活丁又开始了");
assert.equal(waitSec.kids[1], bed);
assert.equal(bed.kids[0], kept);                                                  // 「等你处理」那一串原样没动（由 bedSync 管）
assert.equal(replaced, 0);
const other = h("SECTION", {class: "bleft"}, "别的"); domSync(live, other);        // 根的标签都不一样：整棵换
assert.equal(DOC.kids[0], other);
""")

    def test_bed_sync_by_key(self):
        self.run_js(r"""
htmlNode = html => { parsed++; return card(JSON.parse(html)); };
let rows = many(40);
const root = build(pageOf("k", rows)); DOC.insertBefore(root, null);
const bed = root.querySelector(".glass-bed");
bedSync(root, view(rows), true);                                // 整页刚写进来：只登记
const first = flat(bed);
assert.deepEqual(bed.children.map(c => c.children.length), [16, 16, 8]);

bedSync(root, view(rows), false);                               // 一样：不解析、节点不变
assert.equal(parsed, 0);
assert.deepEqual(flat(bed), first);

rows = rows.map(r => [...r]); rows[20][2] = "写代码";             // 一条的内容变了：只解析这一条
bedSync(root, view(rows), false);
assert.equal(parsed, 1);
const now = flat(bed);
assert.equal(now.filter((n, i) => n === first[i]).length, 39);
assert.equal(now[20].text(), "对话20写代码");

rows = rows.slice(1);                                           // 最上面那条开始干活、离开列表：后面的都往前挪一位，不解析
bedSync(root, view(rows), false);
assert.equal(parsed, 1);
assert.deepEqual(bed.children.map(c => c.children.length), [16, 16, 7]);
assert.deepEqual(flat(bed), now.slice(1));
assert.equal(bed.children[2].attrs.style, "--estimate:546px");

rows = [["new", "刚答完的", ""], ...rows];                        // 答完回到最上面：只解析它
bedSync(root, view(rows), false);
assert.equal(parsed, 2);
assert.deepEqual(flat(bed).slice(1), now.slice(1));
assert.deepEqual(bed.children.map(c => c.children.length), [16, 16, 8]);

rows = rows.slice(0, 10);                                       // 少到不用分块了：直接放在外层
bedSync(root, view(rows), false);
assert.deepEqual([bed.children.length, bed.children.every(c => c.classList.contains("brow")), parsed], [10, true, 2]);
rows = [...rows, ...many(12, 100)];                             // 又多到要分块
bedSync(root, view(rows), false);
assert.deepEqual(bed.children.map(c => c.children.length), [16, 6]);
assert.deepEqual(flat(bed).map(n => n.attrs["data-k"]), rows.map(r => r[0]));
assert.equal(replaced, 0);
""")

    def test_paint_rules(self):
        self.run_js(r"""
let writes = 0, boardReply = null, BSEL = null, WAITV = null;
const main = h("MAIN", {}); DOC.insertBefore(main, null);
Object.defineProperty(main, "innerHTML", {set(v){ writes++; for (const k of [...this.kids]) k.remove(); this.insertBefore(build(v), null); }});
const $ = sel => sel === "#main" ? main : main.firstElementChild;
htmlNode = html => { parsed++; return html.startsWith('{"kpi"') ? build(html) : card(JSON.parse(html)); };
const paint = (kpi, rows, quick) => { WAITV = rows.length ? view(rows) : null; return boardPaint(pageOf(kpi, rows), quick); };
let rows = many(20);

assert.equal(paint("5", rows, true), true);                     // 页面上还没有：整页写
const root = main.firstElementChild, nodes = flat(root.querySelector(".glass-bed"));
assert.equal(paint("5", rows, true), false);                    // 内容一样：不碰，连解析都不用
assert.deepEqual([writes, parsed], [1, 0]);

rows = rows.map(r => [...r]); rows[3][2] = "写代码";
assert.equal(paint("5", rows, true), true);                     // 一条变了：框架没变不解析，只解析这一条
assert.deepEqual([writes, parsed, main.firstElementChild === root], [1, 1, true]);
assert.equal(flat(root.querySelector(".glass-bed")).filter((n, i) => n === nodes[i]).length, 19);

assert.equal(paint("6", rows, true), true);                     // 只有上面的数字变了：解析框架（很小），条目一个都不解析
assert.deepEqual([writes, parsed, root.querySelector(".kpi").text()], [1, 2, "6"]);
assert.equal(paint("6", rows, true), false);

assert.equal(paint("6", rows, false), true);                    // 刚进到任务面板：整页写
boardReply = {id: "w1"};
assert.equal(paint("6", rows, true), true);                     // 正在回复：整页写（输入框要重建）
boardReply = null; BSEL = new Set();
assert.equal(paint("6", rows, true), true);                     // 正在多选：整页写
BSEL = null;
assert.equal(writes, 4);
const other = h("DIV", {class: "board"}, "某一天"); main.kids[0].remove(); main.insertBefore(other, null);
assert.equal(paint("6", rows, true), true);                     // 页面上是别的子页面画的（没有快照）：整页写
assert.equal(writes, 5);
rows = rows.slice(2);
assert.equal(paint("6", rows, true), true);                     // 整页写之后接着能按条目对
assert.deepEqual([writes, flat(main.firstElementChild.querySelector(".glass-bed")).length], [5, 18]);
""")


if __name__ == "__main__":
    unittest.main()
