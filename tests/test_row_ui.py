"""网页收到推送来的那一行（#798）：就地改、不整份取；整份的回来时补回更新的行并核对；该来的行没来照旧整份取。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class RowUITests(unittest.TestCase):
    def test_rows(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")

        def block(start, end):
            i = html.index(start)
            return html[i:html.index(end, i)]

        code = block("let stateReq =", "function afterState()") + block("function refreshSoon(", "// =================")
        # 推送处理里，原来整份取的几处都先问一句「这一行会不会推过来」
        on_event = block("function onEvent(ev){", "// ================= 路由")
        self.assertEqual(on_event.count("rowsComing(ev)"), 4)
        self.assertIn('if (ev.type === "row") { rowEvent(ev); return; }', on_event)
        self.assertNotIn("\n    refreshSoon();", on_event.replace('if (ev.type === "schedule") refreshSoon();', ""))
        script = r"""
const assert = require("node:assert/strict");
let now = 1000, draws = 0;
const performance = {now: () => now};
const timers = [], setTimeout = (fn, ms) => { const t = {fn, ms}; timers.push(t); return t; };
const clearTimeout = t => { const i = timers.indexOf(t); if (i >= 0) timers.splice(i, 1); };
const fire = ms => { for (const t of timers.filter(t => t.ms === ms)) { clearTimeout(t); t.fn(); } };
const reads = [], marks = [], noop = () => {};
const api0 = path => new Promise(resolve => reads.push({path, resolve})), api = api0;
const afterState = () => { draws++; }, snapSoon = noop, pocketWin = () => null, tdWin = () => null, toast = noop;
const perfMark = (k, n) => marks.push(k + "|" + n), agentSig = id => "sig:" + S.chats.filter(c => c.agent === id).map(c => c.busy).join();
const EMBED_IN = false, EMBED_APP = false, EMBED = false, current = {view: "chats"}, detail = null;
const MORE = {rows: {}, known: {}, found: null};
let STALE = null, refreshTimer = null, booted = true, boardStats = null;
const a = {id: "a", machine: "m", title: "A", busy: true, agent: "ag", last_active: "t1"}, far = {id: "far", machine: "other", busy: false};
const sub = {id: "a", machine: "m", title: "群名", member: true, busy: true, agent: "ag"};
let agentSide = {id: "ag", chats: [sub], sig: "old"};
const IM = {rows: []}, imNavCount = () => {}, imSoon = () => {};
let S = {me: "m", chats: [a, far], agents: [{id: "ag", machine: "m", busy: true, doing: "x"}, {id: "ag", machine: "other", busy: false}]};
const tick = () => new Promise(r => setImmediate(r));
(async () => {
  // 还没收到过行：照旧整份取。
  assert.equal(rowsComing({type: "answer", chat: "a"}), false);

  // 收到一行：就地改（对象还是那个），Agent 的状态跟着改，新对话补进列表，不取整体状态。
  rowEvent({type: "row", chat: "a", row: {id: "a", title: "A2", busy: false, agent: "ag", last_active: "t2"}, agent: {id: "ag", busy: false, doing: null}});
  assert.equal(S.chats[0], a);
  assert.deepEqual([a.title, a.busy, a.machine, a.last_active], ["A2", false, "m", "t2"]);
  assert.deepEqual([S.agents[0].busy, S.agents[1].busy, S.agents[0].machine], [false, false, "m"]);
  assert.deepEqual([sub.title, sub.busy, agentSide.sig], ["群名", false, "sig:false"]);   // Agent 页里那一行也改了，显示的群名留着
  rowEvent({type: "row", chat: "new", row: {id: "new", busy: true}});
  assert.deepEqual(S.chats.map(c => [c.id, c.machine]), [["a", "m"], ["far", "other"], ["new", "m"]]);
  fire(30);
  assert.equal(draws, 1);                                   // 两行前后脚到：只重画一次
  assert.equal(reads.length, 0);

  // 之后这台电脑的对话推送不再整份取；别的电脑、定时任务这些照旧。
  assert.equal(rowsComing({type: "answer", chat: "a"}), true);
  assert.equal(rowsComing({type: "answer", chat: "far", _m: "other"}), false);
  assert.equal(rowsComing({type: "schedule", chat: "a"}), false);
  assert.equal(rowsComing({type: "skills", chat: null}), false);
  rowEvent({type: "row", chat: "a", row: {id: "a", title: "A2", busy: true, agent: "ag", last_active: "t3"}});
  assert.equal(timers.filter(t => t.ms === 3000).length, 0);   // 行到了：不用等了
  fire(30);

  // 该来的行 3 秒没来（对面换回旧版本、推送丢了）：整份取。
  assert.equal(rowsComing({type: "answer", chat: "new"}), true);
  fire(3000); fire(400);
  assert.equal(reads.length, 1);
  now = 5000;                                                // 取的途中又推来一行：比整份的新，回来后要留着
  rowEvent({type: "row", chat: "new", row: {id: "new", busy: false, last_active: "t9"}});
  reads.shift().resolve({me: "m", chats: [{id: "a", machine: "m", busy: true, last_active: "t3", agent: "ag"}, {id: "new", machine: "m", busy: true, last_active: "t8"}], agents: []});
  await tick(); await stateReq; await tick();
  assert.deepEqual(S.chats.find(c => c.id === "new").last_active, "t9");
  assert.equal(S.chats.find(c => c.id === "new").busy, false);
  assert.deepEqual(marks.filter(m => m.startsWith("diff")), []);   // a 的行刚改过不到 3 秒：不核对

  // 每个人看到的不一样的：后台不给内容，自己取。删掉的：从列表拿掉。正在保存标记的那条：不动。
  rowEvent({type: "row", chat: "a", row: null});
  assert.equal(timers.filter(t => t.ms === 400).length, 1);
  fire(400); reads.shift().resolve({me: "m", chats: S.chats.map(c => ({...c})), agents: []}); await tick(); await tick();
  rowEvent({type: "row", chat: "new", gone: true});
  assert.ok(!S.chats.some(c => c.id === "new"));
  marking.set("a", Promise.resolve());
  rowEvent({type: "row", chat: "a", row: {id: "a", title: "不该生效"}});
  assert.notEqual(S.chats.find(c => c.id === "a").title, "不该生效");
  marking.clear();

  // 兜底：按推送改过之后 2 分钟没整份取过就取一次；取回来和按推送改出来的不一样，记下来。
  now = 20000;
  rowEvent({type: "row", chat: "a", row: {id: "a", title: "A3", busy: false, unread: true, last_active: "t10"}});
  assert.equal(timers.filter(t => t.ms === 120000).length, 1);
  S.chats.find(c => c.id === "a").unread = false;   // 页面自己改的（点开对话清未读）：不算推送和整份不一样（#924）
  now = 150000; fire(120000);
  assert.equal(reads.length, 1);
  reads.shift().resolve({me: "m", chats: [{id: "a", machine: "m", title: "A3", busy: true, unread: true, last_active: "t10"}], agents: []});
  await tick(); await tick();
  assert.deepEqual(marks.filter(m => m.startsWith("diff")), ["diff|推送的行和整份取的不一样 · busy"]);
  assert.equal(S.chats.find(c => c.id === "a").busy, true);   // 以整份的为准
  assert.equal(timers.filter(t => t.ms === 120000).length, 0);
  console.log("done");
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
        run = subprocess.run(["node", "-e", code + script], capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.strip(), "done")

    def test_embed_page_skips_hidden_list(self):          # #924：嵌入页里对话列表是藏起来的，不画
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        i = html.index("function renderList(){")
        fn = html[i:html.index("// ================= 对话列表", i)]
        self.assertIn("html.embed .rail,html.embed .list,", html)
        script = r"""
const assert = require("node:assert/strict");
let drawn = 0, EMBED = true;
const renderChatList = () => { drawn++; }, imList = renderChatList, current = {view: "chats"};
""" + fn + r"""
renderList(); assert.equal(drawn, 0);
EMBED = false; renderList(); assert.equal(drawn, 1);
current.im = true; renderList(); assert.equal(drawn, 2);
console.log("done");
"""
        run = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.strip(), "done")


if __name__ == "__main__":
    unittest.main()
