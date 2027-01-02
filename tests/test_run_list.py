"""临时对话里几个 Agent 一起跑时的任务列表（#1114）：一位一行、挑哪一次、没看的标记。"""
from pathlib import Path
import shutil
import subprocess
import unittest

HTML = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")


def block(start, end):
    i = HTML.index(start)
    return HTML[i:HTML.index(end, i)]


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class RunListTests(unittest.TestCase):
    def test_list(self):
        code = block("const runsOn =", "function runMenu(")
        script = r"""
const assert = require("node:assert/strict");
const EMBED = false, current = {}, ICON = {check: "", x: ""}, esc = x => String(x), q = JSON.stringify, store = {};
const localStorage = {getItem: k => store[k] ?? null, setItem: (k, v) => { store[k] = v; }};
const mmId = t => t.base + ":" + t.model + ":" + (t.effort || ""), mmName = t => t.name || t.model, effName = x => x;
const agentOf = id => id === "w" ? {id, name: "写手"} : null, agName = a => a.name;
const agentFor = (id, name) => agentOf(id) || {id, name: name ? name + "（已删除）" : "已删除的 Agent"}, seal = a => "[头像" + a.id + "]", baseLogo = b => "[标志" + b + "]", mainRecipient = () => ({name: "Claude Code"}), narrow = () => false, viewing = () => true;
const document = {hasFocus: () => true};
let width = 1060, wide = false, seen = new Set();
const box = {classList: {toggle(k, v){ box[k] = v; }}, style: {}, hidden: true, innerHTML: "", get firstChild(){ return this.innerHTML ? {scrollTop: 0} : null; }};
const thread = {get clientWidth(){ return width; }, querySelector: () => wide ? {} : null};
const $ = s => s === "#runs" ? box : thread;
""" + code.replace("function runInView(x){", "function runInView(x){ return seen.has(x.id); } function _unused(x){") + r"""
const T = {a: {base: "claude", model: "A", effort: "high"}, b: {base: "codex", model: "B"}};
const m = (id, k, state) => ({type: "mention", multi: true, id, target: T[k], chat: "s" + k, state});
const rows = () => runRows().map(({key, list}) => ({key, ...runPick(list, new Set(runWait()))})).map(x => [x.key, x.id, x.state, x.fresh]);
var detail = {id: "t", temp: {}, log: [m("1a", "a", "done"), m("1b", "b", "done")]};
drawRuns();
assert.equal(box.hidden, true);                                                                            // 都看过了：不列
assert.deepEqual(rows(), [["claude:A:high", "1a", "done", false], ["codex:B:", "1b", "done", false]]);   // 以前做完的不算没看

detail.log.push(m("2a", "a", "queued"), m("3a", "a", "queued"), m("2b", "b", "queued"));
drawRuns();
assert.deepEqual(rows().map(x => x.slice(1)), [["2a", "busy", false], ["2b", "busy", false]]);             // 同一位排着两件：写正在做的那件
assert.match(box.innerHTML, /2 个在做/);
assert.deepEqual([box.pill, box.tight], [false, true]);                                                    // 空白窄：收小一号
assert.match(box.innerHTML, /\[标志claude\].*\[标志codex\]/s);                                            // 临时 Agent：底座标志
assert.match(runRow({key: "a:w", t: {agent: "w"}, state: "done"}), /\[头像w\].*写手/);                     // 正式 Agent：自己的头像

detail.log[2].state = "done"; detail.log[4].state = "done";
drawRuns();
assert.deepEqual(rows().map(x => x.slice(1)), [["2a", "busy", true], ["2b", "done", true]]);              // 做完一件又在做下一件：点了先看做完的
seen.add("2b"); runMoved = Date.now(); drawRuns();
assert.equal(rows()[1][3], true);                                                                          // 还在滚：不算看到
runMoved = 0; drawRuns();
assert.equal(rows()[1][3], false);
assert.doesNotMatch(box.innerHTML, /标志codex/);                                                           // 看过的那位不再列
assert.match(runRow({key: "a:x", t: {agent: "x"}, state: "done"}), /\[头像x\].*已删除的 Agent/);            // 已删除的：有头像有名字
assert.match(runRow({key: "a:x", t: {agent: "x", name: "小五"}, state: "done"}), /小五（已删除）/);

width = 900; drawRuns();                                                                                   // 左边放不下：收成胶囊
assert.equal(box.pill, true);
assert.match(box.innerHTML, /1 个在做 · 1 个做完没看/);
detail.log[3].state = "stopped"; seen.add("2a"); drawRuns();
assert.equal(box.hidden, true);                                                                            // 没有在做的、没有没看的

width = 1060;
detail.log.push({type: "answer", at: 5}); detail.busy = true; drawRuns();
assert.deepEqual(rows()[2].slice(1), ["main", "busy", false]);
assert.equal(box.hidden, true);                                                                            // 只有当前助手自己在做：不显示
detail.log.push(m("4b", "b", "queued")); drawRuns();
assert.match(box.innerHTML, /2 个在做/);                                                                   // 别的也在做：连当前助手一起列
detail.log.pop();
detail.busy = false; drawRuns();
assert.equal(rows()[2][3], false);                                                                         // 这一轮没答出来：以前那条不标没看
detail.log.push({type: "answer", at: 9}); drawRuns();
assert.deepEqual(rows()[2].slice(1), ["main:9", "done", true]);

detail = {id: "t", temp: {}, log: [m("1a", "a", "queued")]}; drawRuns();
assert.equal(box.hidden, true);                                                                            // 只有一位：不显示
detail = {id: "g", agent: "x", log: [m("1a", "a", "queued"), m("1b", "b", "queued")]}; drawRuns();
assert.equal(box.hidden, true);                                                                            // 先只在临时对话里有
"""
        subprocess.run(["node", "-"], input=script, text=True, check=True)


if __name__ == "__main__":
    unittest.main()
