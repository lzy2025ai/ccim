"""任务面板「等你处理」分页的网页部分（#1112）：直接取 web.html 里的函数用 node 跑。
轻量版和整行判断、排序、分组一样；一台电脑给的两种返回（新的 open_lite、旧的全部整行）都能合；往下翻、展开一组一次一页；
画到的轻量版按电脑分批取整行；批量标完成按轻量版自己带的电脑发。"""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")


def block(start, end):
    i = HTML.index(start)
    return HTML[i:HTML.index(end, i)]


def judge_js():
    """「等你处理」判断、排序、分项用到的网页函数（不含 DOM）。用到的外部名字：agentOf、waitView、waitOrder、BSEL、boardReply。"""
    defs = [re.search(p, HTML, re.S | re.M).group(0) for p in
            (r"^const inSpace = .*?;$", r"^const joinedOf = .*?;$", r"^const working = .*?;$", r"^const isTop = .*?;$",
             r"^const onBoard = .*?;", r"^const schedTurn = .*?;$", r"^const bgRun = .*?;", r"^const activeNow = .*?;",
             r"^const quotaPending = .*?;", r"^const busyNow = .*?;", r"^const isOpen = .*?\)\)\)\);$", r"^const openAt = .*?;$", r"^const ansAt = .*?;")]
    return ("\n".join(defs) + "\n" + block("function boardWait(", "async function renderBoard(")
            + block("function waitItems(", "function waitHtml(")
            + "\n" + "\n".join(re.search(r"^const " + k + r" = \d+;", HTML, re.M).group(0) for k in ("WAIT_SHOW", "STACK_PAGE", "WAIT_PAGE")) + "\n")


def run(js):
    return subprocess.run(["node", "-"], input=js, text=True, capture_output=True, check=True).stdout


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class BoardPageUITests(unittest.TestCase):
    def check(self, script):
        out = subprocess.run(["node", "-"], input=script, text=True, capture_output=True)
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_lite_judged_like_full_row(self):
        """轻量版补上默认值后，算不算「等你处理」、进不进「正在干活」、按 Agent 分到哪组，和整行一样。"""
        full = [
            {"id": "a", "agent": "x", "attention": "done", "unread": True, "answered": True, "crew": [], "bg": [], "busy": False, "limit": None,
             "created": "2026-01-01 00:00:00", "last_active": "2026-01-03 00:00:00", "title": "t", "brief": "b", "schedule": None, "listed": True},
            {"id": "b", "agent": None, "temp": True, "attention": None, "unread": False, "answered": True, "crew": [], "bg": [],
             "created": "2026-01-02 00:00:00", "last_active": "2026-01-02 00:00:00", "brief": "b"},
            {"id": "c", "agent": "x", "attention": None, "unread": False, "answered": True, "space_chat": True, "crew": [], "bg": [],
             "created": "2026-01-02 00:00:00", "last_active": "2026-01-04 00:00:00"},
            {"id": "d", "agent": "y", "attention": None, "unread": False, "answered": True, "schedule": "s1", "listed": True, "crew": [], "bg": [],
             "created": "2026-01-05 00:00:00", "last_active": "2026-01-05 00:00:00"},
        ]
        keys = ("id", "agent", "created", "last_active", "attention", "unread", "space_chat", "schedule", "listed")
        lite = [{k: c[k] for k in keys if k in c and (k not in ("space_chat", "schedule", "listed") or c.get("schedule") or c.get("space_chat"))}
                for c in full]
        self.check(judge_js() + block("function openOf(", "const LITE =") + r"""
const assert = require("node:assert/strict");
const agentOf = id => id ? {name: id} : null, remember = (rows, mid) => rows.map(c => ({...c, machine: mid}));
let waitView = "agent", waitOrder = "new", BSEL = null, boardReply = null;
const full = %s, lite = openOf({open: [], open_lite: %s}, "m", new Map()).map(c => ({...c}));
assert(lite.every(c => c.lite && c.machine === "m"));
const view = cs => cs.map(c => [c.id, !!(onBoard(c) && isOpen(c)), !!busyNow(c)]);
assert.deepEqual(view(lite), view(full));
for (const o of ["new", "old"]) for (const v of ["agent", "flat"]) {
  waitOrder = o; waitView = v;
  const shape = cs => waitItems(boardWait(cs.filter(c => onBoard(c) && !c.archived))).map(g => g.c ? g.c.id : g.k + ":" + g.list.map(c => c.id));
  assert.deepEqual(shape(lite), shape(full), o + v);
}
""" % (json.dumps(full), json.dumps(lite)))

    def test_merge_new_and_old_machines(self):
        """新电脑：按 open_lite 的先后，有整行的用整行；上次取过、判断用的字段没变的整行接着用。旧电脑只给 open：全部是整行。"""
        self.check(block("function openOf(", "const LITE =") + r"""
const assert = require("node:assert/strict");
const MORE = {known: {}};
function remember(rows, mid){ return (rows || []).map(c => MORE.known[c.id] = {...c, machine: c.machine || mid}); }
const L = (id, extra) => ({id, agent: "x", created: "c", last_active: "t" + id, attention: null, unread: false, ...extra});
const before = {...L("k"), title: "取过的", machine: "m", answered: true, crew: [], bg: []};
const stale = {...L("s"), title: "旧", machine: "m", answered: true};
const prev = new Map([["k", before], ["s", stale]]);
const got = openOf({open: [{...L("f"), title: "第一屏"}], open_lite: [L("k"), L("f"), L("s", {attention: "done", unread: true}), L("z")]}, "m", prev);
assert.deepEqual(got.map(c => c.id), ["k", "f", "s", "z"]);
assert.equal(got[0], before);                                  // 没变：接着用上次的整行
assert.equal(got[1].title, "第一屏"); assert.ok(!got[1].lite); assert.equal(MORE.known.f, got[1]);
assert.ok(got[2].lite && got[2].attention === "done");        // 有新回答了：旧整行不能用
assert.ok(got[3].lite && got[3].answered === true && got[3].machine === "m");
assert.ok(!("z" in MORE.known));                               // 轻量版不进按编号找的表
assert.ok(liteKeep(before, L("k"), "n") === null);             // 别的电脑上同编号的不算
assert.ok(liteKeep({...before, crew: [{agent: "b"}]}, L("k"), "m") === null);
const old = openOf({open: [{id: "o1"}, {id: "o2"}]}, "old", prev);
assert.deepEqual(old.map(c => [c.id, c.machine, !!c.lite]), [["o1", "old", false], ["o2", "old", false]]);
assert.deepEqual(openOf({recent: [{id: "r"}]}, "older", prev).map(c => c.id), ["r"]);
assert.deepEqual(openOf(null, "x", prev), []);
""")

    def test_pages_and_group_expand(self):
        """逐条先画 30 条、「还有 N 条」；按 Agent 一叠只露最上面一件（#1188），点「还有 N 件」一次多露 10 件，
        收起回到一件；收着的有没看过的才带红点；整叠选中、全部标完成算里面全部对话。"""
        self.check(judge_js() + block("function waitHtml(", "const WMORE =") + block("function waitGroup(", "function openBoardReply(") + r"""
const assert = require("node:assert/strict");
const agentOf = id => id ? {name: id} : null, esc = s => String(s), q = s => JSON.stringify(s), seal = () => "", when = s => s, ICON = {down: "", check: ""};
let waitView = "flat", waitOrder = "new", BSEL = null, boardReply = null, WAITN = WAIT_PAGE, WAITI = [], shown = [];
const BGRP = {open: new Map(), ids: {}, moving: false}, document = {querySelectorAll: () => []};
const waitBlocks = (items, render, keyOf) => items.map(render).join("");
const boardRow = (c, kind, kid, fam, pill = "") => { shown.push(c.id); return `<a data-k="${c.id}">${pill}</a>`; }, cardHtml = boardRow;
let shows = 0; const boardShow = () => { shows++; }, renderBoard = () => {};
const T = i => "2026-01-01 00:" + String(99 - i).padStart(2, "0") + ":00";
const wait = Array.from({length: 100}, (_, i) => ({id: "w" + i, agent: i < 60 ? "x" : null, last_active: T(i), created: T(i), answered: true, lite: i > 5}));
waitHtml(wait);
assert.equal(shown.length, 30); assert.equal(waitMore(), `<button class="bgmore wmore" onclick="moreWait()">还有 70 条</button>`);
WAITN += WAIT_PAGE; shown = []; waitHtml(wait); assert.equal(shown.length, 60);
WAITN = 1000; waitHtml(wait); assert.equal(waitMore(), "");
waitView = "agent"; WAITN = WAIT_PAGE; shown = [];
const html = waitHtml(wait);
assert.equal(WAITI.length, 41);                                 // 一组（60 条）+ 40 条没有 Agent 的
assert.equal(shown[0], "w0"); assert.equal(shown.length, 1 + 29);
assert.ok(html.includes("还有 59 件") && html.includes('aria-expanded="false"') && !html.includes("udot") && !html.includes("全部标为已完成"));
assert.equal(waitMore(), `<button class="bgmore wmore" onclick="moreWait()">还有 11 条</button>`);
const inX = () => { shown = []; const h = waitHtml(wait); return [shown.filter(id => +id.slice(1) < 60).length, h]; };
openGroup("x"); assert.equal(BGRP.open.get("x"), 11); assert.equal(shows, 1);
let [n, h] = inX(); assert.equal(n, 11); assert.ok(h.includes("还有 49 件") && h.includes("全部标为已完成") && h.includes('aria-expanded="true"'));
openGroup("x"); assert.equal(inX()[0], 21);
wait[40].unread = true; BGRP.open.clear(); [n, h] = inX(); assert.equal(n, 1); assert.ok(h.includes("udot"));   // 收着的里面有没看过的
wait[40].unread = false; wait[0].unread = true; assert.ok(!inX()[1].includes("udot")); wait[0].unread = false;   // 露着的那件自己有红点，不算
const ev = {preventDefault(){ this.p = 1; }, stopPropagation(){ this.s = 1; }};
stackToggle(ev, "x"); assert.ok(ev.p && ev.s && BGRP.open.has("x"));   // 按钮在卡片的链接里，不能顺带打开对话
stackToggle(ev, "x"); assert.ok(!BGRP.open.has("x"));
BSEL = new Set(); pickGroup("x"); assert.equal(BSEL.size, 60);  // 整叠选中：里面全部，不只露出来的
openGroup("x"); assert.ok(inX()[1].includes("取消选中这 60 件"));
pickGroup("x"); assert.equal(BSEL.size, 0); assert.ok(inX()[1].includes("选中这 60 件")); BSEL = null;
""")

    def test_fill_lite_by_machine(self):
        """画到的轻量版按电脑分批取（每批最多 60 个）；给回来的换成整行，没给回来的拿掉；同一个正在取的不重复取。"""
        self.check(block("const LITE =", "function withOpen(") + r"""
const assert = require("node:assert/strict");
const S = {me: "m"}, MORE = {known: {}}, calls = [], current = {view: "board"};
let draws = 0; const renderBoard = () => draws++;
function remember(rows, mid){ return (rows || []).map(c => MORE.known[c.id] = {...c, machine: c.machine || mid}); }
let api = async (path, body, mid) => {
  const ids = decodeURIComponent(path.split("ids=")[1]).split(",");
  calls.push([mid, ids.length]);
  return {rows: ids.filter(id => id !== "gone").map(id => ({id, title: "整行 " + id}))};
};
const lite = (id, machine) => ({id, machine, lite: true});
let boardStats = {open: [{id: "full", title: "已有"}, ...Array.from({length: 70}, (_, i) => lite("a" + i, "m")), lite("gone", "m"), lite("b", "n")]};
(async () => {
  const p = fillLite([...boardStats.open.slice(1), boardStats.open[5]]);
  assert.equal(await fillLite(boardStats.open.slice(1, 3)), false);      // 正在取
  assert.equal(await p, true);
  assert.deepEqual(calls.sort(), [["m", 11], ["m", 60], ["n", 1]]);
  assert.deepEqual(boardStats.open.map(c => c.id).slice(0, 3), ["full", "a0", "a1"]);
  assert.ok(boardStats.open.every(c => !c.lite) && !boardStats.open.some(c => c.id === "gone"));
  assert.equal(boardStats.open.find(c => c.id === "b").machine, "n");
  assert.equal(draws, 1);                                                  // 取到了就重画（等得不耐烦先画了占位的，也会换上）
  assert.equal(await fillLite(boardStats.open), false);                  // 都是整行了
  assert.equal(draws, 1);
  boardStats.open.push(lite("x", "down"));
  const n = calls.length, real = api;
  api = async () => { calls.push(["down"]); throw new Error("没连上"); };
  assert.equal(await fillLite(boardStats.open), false);
  assert.equal(await fillLite(boardStats.open), false);                  // 没连上的电脑 30 秒内不再问
  assert.equal(calls.length, n + 1);
  api = real;
})().catch(e => { console.error(e); process.exit(1); });
""")

    def test_leave_without_motion_just_draws(self):
        """标完成的过渡（#1197）：减少动态效果、没有列表时照常画一次；播放中的快速重画先记着，不打断。"""
        self.check(block("let BMOVE = null;", "async function finishOpen(") + r"""
const assert = require("node:assert/strict");
let bed = {}, still = true, draws = 0;
const $ = () => ({querySelector: () => bed}), tdRM = () => still;
boardLeave(() => draws++); assert.equal(draws, 1);
bed = null; still = false;
boardLeave(() => draws++); assert.equal(draws, 2);
let ended = null; BMOVE = {end: redraw => { ended = redraw; BMOVE = null; }};
boardLeave(() => draws++); assert.equal(draws, 3); assert.equal(ended, false);      // 连着标：上一次直接到位
""")
        self.assertIn("if (BMOVE && quick) { BMOVE.again = true; return; }", block("async function renderBoard(", "const tops = boardTops();"))

    def test_finish_uses_lite_machine(self):
        """批量标完成里有轻量版：发到它自己带的那台电脑。"""
        self.check(block("async function finishOpen(", "function openBoardReply(") + "const boardLeave = draw => draw();\n" + r"""
const assert = require("node:assert/strict");
const calls = [], S = {me: "m"}, MORE = {known: {}};
let boardStats = {open: [{id: "l", machine: "far", lite: true}, {id: "f", machine: "m"}]}, boardReply = null, BSEL = null, markVersion = 0;
const withOpen = () => boardStats.open, machineOfChat = c => c.lite ? "wrong" : c.machine;
const api = async (path, body, mid) => { calls.push([body.id, mid]); return {}; };
const toast = () => {}, drawAttention = () => {}, renderBoard = () => {}, renderList = () => {}, syncHead = async mid => calls.push(["head", mid]);
const syncLists = false, stateReq = null, refreshSoon = () => {}, FAM = new Map();
finishOpen(["l", "f"]).then(() => {
  assert.deepEqual(calls.slice(0, 2), [["l", "far"], ["f", "m"]]);
  assert.deepEqual(calls.slice(2).map(x => x[1]).sort(), ["far", "m"]);
  assert.deepEqual(boardStats.open, []);
}).catch(e => { console.error(e); process.exit(1); });
""")

    def test_request_carries_order_and_view(self):
        self.assertIn("api(`/api/board?wait=${waitOrder}&view=${waitView}`, undefined, m.id)", HTML)

    def test_order_by_answer_time(self):
        """「最近回答」按最后一条回答的时间排（#1205）：先问、做得久、刚答完的在前；旧版本的电脑不给回答时间，用最后发消息的时间。"""
        self.check(judge_js() + r"""
const assert = require("node:assert/strict");
let waitView = "flat", waitOrder = "new", BSEL = null, boardReply = null;
const agentOf = id => null, C = (id, last, ans) => ({id, answered: true, last_active: last, answered_at: ans});
assert.deepEqual(boardWait([C("quick", "2026-01-01 21:07:00", "2026-01-01 21:08:00"), C("long", "2026-01-01 21:02:00", "2026-01-01 21:20:00"),
  C("old", "2026-01-01 21:10:00")]).map(c => c.id), ["long", "old", "quick"]);
""")


if __name__ == "__main__":
    unittest.main()
