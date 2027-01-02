"""任务面板里主对话和它派出去的任务（#1167）：收在一张卡片里、进哪一栏、什么时候不用点开就露出来、角标怎么数；
后台第一屏给的整行够网页画；主对话标为已完成时停下的任务跟着标，取消时一起取消。网页函数直接取 web.html 里的用 node 跑，平台是真的（临时主目录）。"""
import json
import shutil
import subprocess
import time
import unittest

from ccim import board
from tests.contract_env import PlatformCase
from tests.test_board_page_ui import HTML, block, judge_js

FAM_JS = judge_js() + block("const FOPEN = ", "function famStrip(") + "\n"


def node(js):
    out = subprocess.run(["node", "-"], input=js, text=True, capture_output=True)
    if out.returncode:
        raise AssertionError(out.stderr)
    return out.stdout


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class FamilyUI(unittest.TestCase):
    HEAD = FAM_JS + r"""
const assert = require("node:assert/strict");
const agentOf = id => id ? {name: id} : null;
let waitView = "agent", waitOrder = "new", BSEL = null, boardReply = null;
const BGRP = {open: new Map()};
const C = (id, from, x) => ({id, title: id, agent: "x", answered: true, last_active: "2026-01-01 00:00:0" + (id.length % 10), ...(from ? {dispatched_from: {id: from}} : {}), ...x});
const split = cs => { const s = boardSplit(cs), ids = l => l.map(c => c.id); return {work: ids(s.work), wait: ids(s.wait), kids: Object.fromEntries([...s.kids].map(([k, v]) => [k, ids(v)]))}; };
"""

    def check(self, js):
        node(self.HEAD + js)

    def test_split(self):
        self.check(r"""
// 都停下了：一张卡片等你；有一个在干活：整张在「正在干活」；有一个等批准：整张在「等你处理」
assert.deepEqual(split([C("m"), C("a", "m"), C("b", "m")]), {work: [], wait: ["m"], kids: {m: ["a", "b"]}});
assert.deepEqual(split([C("m"), C("a", "m", {busy: true}), C("b", "m")]), {work: ["m"], wait: [], kids: {m: ["a", "b"]}});
assert.deepEqual(split([C("m", null, {busy: true}), C("a", "m", {busy: true, attention: "ask"})]), {work: [], wait: ["m"], kids: {m: ["a"]}});
assert.deepEqual(split([C("m", null, {busy: true}), C("a", "m", {attention: "err"})]).work, ["m"]);
// 派出它的对话不在面板上（标了完成、删了、在个人空间）：自己一行
assert.deepEqual(split([C("a", "gone"), C("b", "gone", {busy: true})]), {work: ["b"], wait: ["a"], kids: {}});
// 任务又派出去的收在最上面那个；互相派的各算各的，一个都不丢
assert.deepEqual(split([C("m"), C("a", "m"), C("b", "a")]).kids, {m: ["a", "b"]});
assert.deepEqual(split([C("a", "b"), C("b", "a")]), {work: [], wait: ["a", "b"], kids: {}});
// 没有任务的照旧：等额度又有新回答的两栏都在
const q = C("q", null, {limit: {until: 1}, attention: "done", last_by: "y"});
assert.deepEqual(split([q]), {work: ["q"], wait: ["q"], kids: {}});
""")

    def test_order_and_rows(self):
        self.check(r"""
// 等批准的任务把整张卡片带到最上面；任务的新回复不往上顶，你自己进去说过的才顶
const cs = [C("new", null, {attention: "done", unread: true}), C("m"), C("a", "m", {attention: "ask", busy: true}), C("n"), C("b", "n", {attention: "done", unread: true}),
            C("o"), C("c", "o", {attention: "done", unread: true, talked: true, last_active: "2026-01-09 00:00:00"})];
assert.deepEqual(boardWait(cs).map(c => c.id).slice(0, 1), ["m"]);
assert.deepEqual(boardWait(cs).map(c => c.id).slice(1, 3).sort(), ["new", "o"]);
assert.equal(boardWait(cs).at(-1).id, "n");
// 带着任务的不进 Agent 的组
const g = waitItems(boardWait([...cs, C("p"), C("r")]));
assert.deepEqual(g.filter(x => x.c).map(x => x.c.id).sort(), ["m", "n", "o"]);
assert.deepEqual(g.find(x => x.k).list.map(c => c.id).sort(), ["new", "p", "r"]);
// 收着时只露要你出手的；点开全部，太多的先露一页；多选时不露
const m = cs[1], kids = [C("k1", "m"), C("k2", "m", {busy: true}), C("k3", "m", {attention: "err"}), C("k4", "m", {attention: "done"}), C("k5", "m", {attention: "ask", busy: true})];
const rows = () => famRows(m, kids).map(k => k.id);
assert.deepEqual(rows(), ["k5", "k3"]);
FOPEN.add("m"); assert.deepEqual(rows(), ["k5", "k3", "k2", "k4", "k1"]);
const many = Array.from({length: 17}, (_, i) => C("t" + i, "m"));
assert.equal(famRows(m, many).length, 12); FOPEN.add("all:m"); assert.equal(famRows(m, many).length, 17);
BSEL = new Set(); assert.deepEqual(rows(), []);
""")

    def test_strip_text(self):
        self.check(block("function famStrip(", "function kidRow(") + r"""
const q = s => JSON.stringify(s), ICON = {down: ""};
const text = ks => famStrip(C("m"), ks).replace(/<[^>]*>/g, "");
const done = C("a", "m"), work = C("b", "m", {busy: true}), ask = C("c", "m", {busy: true, attention: "ask"}), fresh = C("d", "m", {attention: "done"});
assert.equal(text([done, done]), "派出 2 个，都做完了");
assert.equal(text([done, work, fresh]), "派出 3 个，1 个在干活，1 个有新回复");
assert.equal(text([done, ask, fresh]), "派出 3 个，1 个等你批准，1 个有新回复");
assert.equal(text([fresh]), "派出 1 个，有新回复");
assert.equal(text([{...work, stall: {step: "x", secs: 600}}, work]), "派出 2 个，2 个在干活");
""")

    def test_badge_counts_cards(self):
        """角标和面板标题数的是卡片：收着的任务有新回复不算，等批准、出错停下、你自己进去说过的算主对话那一条。"""
        self.check(block("const waitNew = ", "function busyCount(") + r"""
let S = {chats: []}, boardStats = {}; const withOpen = () => S.chats, n = cs => { S.chats = cs; return [waiting().map(c => c.id), busyChats().map(c => c.id)]; };
assert.deepEqual(n([C("m"), C("a", "m", {attention: "done"})]), [[], []]);
assert.deepEqual(n([C("m"), C("a", "m", {attention: "ask", busy: true}), C("b", "m", {attention: "err"})]), [["m"], []]);
assert.deepEqual(n([C("m"), C("a", "m", {attention: "done", talked: true})]), [["m"], []]);
assert.deepEqual(n([C("m", null, {busy: true}), C("a", "m", {busy: true}), C("b", "m", {busy: true})]), [[], ["m"]]);
assert.deepEqual(n([C("m", null, {attention: "done"}), C("a", "m", {busy: true})]), [["m"], ["m"]]);   // 它自己有新回答，任务还在干活
assert.deepEqual(waitRows().map(c => c.id), ["m"]);
const old = x => C("a", "m", {attention: "done", dispatched_from: {id: "m", on: true}, ...x});
assert.deepEqual(n([old()])[0], ["a"]);                          // 派出它的对话不列在面板上：自己一行，照常数
boardStats = null; assert.deepEqual(n([old()])[0], []); assert.deepEqual(n([old({talked: true})])[0], ["a"]);
""")

    def test_finish_removes_tasks(self):
        """标完主对话：同一台电脑上停下的任务由后台跟着标，网页马上从列表里拿掉；在别的电脑上的单独标；在干活的、置顶的留着。"""
        self.check(block("async function finishOpen(", "function openBoardReply(") + "const boardLeave = draw => draw();\n" + r"""
const calls = [], toasts = [], S = {me: "m1"}, MORE = {known: {}}, syncLists = false, stateReq = null;
let markVersion = 0, boardStats = {open: [C("m"), C("a", "m"), C("b", "m", {busy: true}), C("c", "m", {machine: "m2"}), C("d", "m", {pin: -1}), C("z")]};
const withOpen = () => boardStats.open, machineOfChat = c => c.machine || "m1", toast = t => toasts.push(t);
const api = async (path, body, mid) => { calls.push([body.id, mid]); return {}; }, drawAttention = () => {}, renderBoard = () => {}, renderList = () => {}, syncHead = async () => {}, refreshSoon = () => {};
boardSplit(boardStats.open);
finishOpen(["m"]).then(() => {
  assert.deepEqual(calls, [["m", "m1"], ["c", "m2"]]);
  assert.deepEqual(boardStats.open.map(c => c.id), ["b", "d", "z"]);
  assert.deepEqual(toasts, ["已标为完成，派出去的 2 个也一起标了"]);
}).catch(e => { console.error(e); process.exit(1); });
""")

    def test_keep_full_row(self):
        self.check(block("function liteKeep(", "const LITE =") + r"""
const l = {id: "a", agent: "x", dispatched_from: {id: "m", title: "旧"}}, c = {...l, title: "t", machine: "m1", answered: true};
assert.equal(liteKeep(c, l, "m1"), c);
assert.equal(liteKeep(c, {...l, dispatched_from: {id: "m", title: "新"}}, "m1"), null);
assert.equal(liteKeep(c, {...l, talked: true}, "m1"), null);
""")


class FamilyBackend(PlatformCase):
    def setUp(self):
        super().setUp()
        self.dev, self.writer = self.agent("开发"), self.agent("写作")
        self.now, self.n = time.time(), 0

    def chat(self, cid, of=None, state="done", direct=False, **m):
        self.n += 1
        t = self.now - 5000 + self.n * 10
        chats = self.pf.chats()
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))
        chats[cid] = {"agent": self.dev, "title": cid, "last_active": stamp, "created": stamp, "seen_at": self.now, **m}
        if of:
            chats[cid].update(dispatched_from=of, dispatched_by=self.dev)
        self.pf.store.write(chats)
        logs = self.pf.channel.logs
        logs.append(cid, {"type": "user", "text": "问", "at": t, **({"from_chat": of, "dispatch": True} if of and not direct else {})})
        if state == "ask":
            logs.append(cid, {"type": "card", "id": "c", "text": "批准", "buttons": [{"text": "好", "value": "y"}], "at": t + 1})
        if state:
            logs.append(cid, {"type": "answer", "text": "答", "state": "error" if state == "err" else "done", "at": t + 1})

    def board(self, q="?wait=new&view=flat"):
        self.pf.shared.changed()
        st, r = self.api("GET", "/api/board" + q)
        self.assertEqual(st, 200, r)
        return r

    def test_rows_say_where_from(self):
        self.chat("w-main")
        self.chat("w-a", "w-main")
        self.chat("w-b", "w-nope", direct=True, dispatched_by=None)
        self.chat("w-far", "w-other", dispatched_machine="m2", dispatched_title="那边的对话")
        v = self.pf.chat_view
        self.assertEqual(v("w-a")["dispatched_from"], {"id": "w-main", "title": "w-main", "agent": self.dev, "on": True})
        self.assertNotIn("talked", v("w-a"))
        self.assertTrue(v("w-b")["talked"])
        self.assertTrue(v("w-b")["dispatched_from"]["gone"])
        self.assertEqual(v("w-far")["dispatched_from"], {"id": "w-other", "title": "那边的对话", "agent": self.dev, "machine": "m2"})
        self.assertIsNone(v("w-main")["dispatched_from"])
        self.assertNotIn("talked", v("w-main"))

    def test_first_screen(self):
        """两种显示法、两种排法：网页第一屏要画的卡片、露出来的任务都有整行；收着的任务不占第一屏的位置。"""
        for i in range(50):
            self.chat(f"w-{i:02d}", agent=[self.dev, self.writer][i % 2], seen_at=0 if i % 7 == 0 else self.now)
        for i in range(0, 50, 5):
            for j in range(4):
                self.chat(f"w-{i:02d}k{j}", f"w-{i:02d}", seen_at=0 if j == 1 else self.now)
        self.chat("w-05err", "w-05", state="err", seen_at=0)
        self.chat("w-10talk", "w-10", direct=True, seen_at=0)
        self.chat("w-15run", "w-15", busy=True)
        self.chat("w-alone", "w-none")
        full = {x["id"]: x for x in self.board("")["open"]}
        st, state = self.api("GET", "/api/state")
        self.assertEqual(st, 200)
        busy = [c for c in state["chats"] if c.get("busy")]
        self.assertEqual([c["id"] for c in busy], ["w-15run"])
        for order in board.WAIT_ORDERS:
            for view in board.WAIT_VIEWS:
                r = self.board(f"?wait={order}&view={view}")
                whole = {x["id"] for x in r["open"]}
                self.assertEqual({x["id"] for x in r["open_lite"]}, set(full))
                for x in r["open_lite"]:
                    self.assertEqual({k: full[x["id"]].get(k) for k in x}, x)
                lite = [full[x["id"]] if x["id"] in whole else dict(x, answered=True, lite=True) for x in r["open_lite"]]
                if not shutil.which("node"):
                    continue
                out = json.loads(node(FAM_JS + r"""
const agentOf = id => id ? {name: id} : null;
let waitOrder = %s, waitView = %s, BSEL = null, boardReply = null; const BGRP = {open: new Map()};
const go = cs => { const w = boardWait(cs), items = waitItems(w), k = boardSplit(cs);
  return {wait: w.map(c => c.id), work: k.work.map(c => c.id), kids: k.kids.size, first: items.slice(0, WAIT_PAGE).flatMap(itemRows).map(c => c.id),
          drawn: k.work.flatMap(c => [c, ...famRows(c, k.kids.get(c.id) || [])]).map(c => c.id)}; };
console.log(JSON.stringify([go(%s), go(%s)]));
""" % (json.dumps(order), json.dumps(view), json.dumps(lite + busy), json.dumps(list(full.values()) + busy))))
                self.assertEqual(out[0], out[1], (order, view))
                o = out[0]
                self.assertEqual(o["work"], ["w-15"])
                self.assertEqual(len(o["wait"]), 50)               # 49 张卡片（w-15 在干活）+ 派出它的对话没了的那个
                self.assertEqual(o["wait"][0], "w-05")
                self.assertEqual(o["kids"], 10)
                self.assertIn("w-05err", o["first"])
                need = set(o["first"]) | set(o["drawn"]) - {"w-15run"}
                self.assertEqual(need - whole, set(), (order, view))
                if view == "flat":
                    self.assertLessEqual(len(whole), board.WAIT_PAGE + 14)

    def test_finish_together(self):
        """停下的任务跟着标，进完成记录；在干活的、等批准的、置顶的不动。取消完成：只取消那次一起标的。"""
        self.chat("w-main")
        for cid, kw in {"w-done": {}, "w-err": {"state": "err"}, "w-busy": {"busy": True}, "w-ask": {"state": None}, "w-pin": {"pin": -1},
                        "w-limit": {"limit": {"until": self.now + 99}}, "w-before": {"archived": True, "archived_at": self.now - 9}}.items():
            self.chat(cid, "w-main", **kw)
        self.pf.channel.logs.append("w-ask", {"type": "card", "id": "c", "text": "批准", "buttons": [{"text": "好", "value": "y"}], "at": self.now})
        self.chat("w-deep", "w-done")
        self.chat("w-other")
        on = lambda: {c for c, m in self.pf.chats().items() if m.get("archived")}
        st, r = self.api("POST", "/api/chat/mark", {"id": "w-main", "changes": {"archived": True, "pin": None}})
        self.assertEqual(st, 200, r)
        self.assertEqual(on(), {"w-main", "w-done", "w-err", "w-deep", "w-before"})
        self.assertEqual(set(self.pf._done_read()), {"w-main", "w-done", "w-err", "w-deep"})
        self.api("POST", "/api/chat/mark", {"id": "w-err", "changes": {"archived": None}})     # 单独取消过、又单独标上的不算那次的
        self.api("POST", "/api/chat/mark", {"id": "w-err", "changes": {"archived": True}})
        self.api("POST", "/api/chat/mark", {"id": "w-main", "changes": {"archived": None}})
        self.assertEqual(on(), {"w-err", "w-before"})
        self.assertEqual(set(self.pf._done_read()), {"w-err"})
        self.assertFalse(any(m.get("archived_with") for m in self.pf.chats().values()))


if __name__ == "__main__":
    unittest.main()
