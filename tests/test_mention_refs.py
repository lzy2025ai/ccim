"""句首的 @ 是收件人，句中的只算提到（#1064）；追问标签显示 Agent 头像。"""
from pathlib import Path
import shutil
import subprocess
import unittest

HTML = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")


def block(start, end):
    i = HTML.index(start)
    return HTML[i:HTML.index(end, i)]


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class MentionRefTests(unittest.TestCase):
    def run_js(self, code, script):
        subprocess.run(["node", "-"], input=code + script, text=True, check=True)

    def test_recipients(self):
        code = (block("function atLead(", "function markAtRefs(")
                + block("function inlineTargets(", "function mmRows("))
        script = r"""
const assert = require("node:assert/strict");
let i;
const $ = () => i, syncAt = () => {}, agentOf = id => ({name: id});
// 按顺序拼出输入框：字符串是普通文字，对象是 @ 标签
const box = (...parts) => {
  let value = "", atTags = [];
  for (const p of parts) {
    if (typeof p === "string") { value += p; continue; }
    const label = "@" + p.id;
    atTags.push({pos: value.length, id: p.id, label, ...(p.target ? {target: p.target} : {})});
    value += label + " ";
  }
  i = {value, atTags};
};
box({id: "A"}, "不看 ", {id: "B"}, "上面的回复");
assert.deepEqual(atTo(), ["A"]);
box("  ", {id: "A"}, {id: "B"}, "你们比一下");
assert.deepEqual(atTo(), ["A", "B"]);
box("这个问题 ", {id: "A"}, "你看下");
assert.deepEqual(atTo(), ["A"]);
box("让 ", {id: "A"}, "和 ", {id: "B"}, "对一下");
assert.deepEqual(atTo(), ["A", "B"]);
box({id: "A"}, "参考 ", {id: "A"}, "上次的");
assert.deepEqual(atTo(), ["A"]);
box("没有人");
assert.deepEqual(atTo(), []);
// 临时 Agent 在句首、正式 Agent 在句中：只派给临时 Agent
const temp = {base: "codex", model: "m"};
box({id: "temp:x", target: temp}, "不看 ", {id: "ccim"}, "上面的回复");
assert.deepEqual(inlineTargets(), [temp]);
// 正式 Agent 在句首、临时 Agent 在句中：不走多模型
box({id: "ccim"}, "参考 ", {id: "temp:x", target: temp}, "的说法");
assert.deepEqual(inlineTargets(), []);
assert.deepEqual(atTo(), ["ccim"]);
"""
        self.run_js(code, script)

    def test_ref_chips_marked(self):
        code = block("function atLead(", "function insertAt(")
        script = r"""
const assert = require("node:assert/strict");
const $ = () => null, detail = {};
const chip = out => {
  const cls = new Set(out ? ["at", "out"] : ["at"]), c = {title: out ? "x" : ""};
  c.classList = {toggle: (k, on) => on ? cls.add(k) : cls.delete(k), contains: k => cls.has(k)};
  c.removeAttribute = () => { c.title = ""; };
  c.has = k => cls.has(k);
  return c;
};
const chips = [chip(), chip(true), chip()];
const i = {value: "@A 看 @B 和 @C ", atTags: [{pos: 0, label: "@A"}, {pos: 5, label: "@B"}, {pos: 10, label: "@C"}],
           atEditor: {querySelectorAll: () => chips}};
markAtRefs(i);
assert.deepEqual(chips.map(c => c.has("ref")), [false, true, true]);
assert.equal(chips[0].title, "交给它。点一下改成只提到");
assert.equal(chips[1].title, "不在对话里，对方收不到");
assert.equal(chips[2].title, "只提到，不交给它。点一下改成交给它");
// 删掉句首的 A：句首没有 @ 了，B、C 都是收件人
i.value = "看 @B 和 @C "; i.atTags = [{pos: 2, label: "@B"}, {pos: 7, label: "@C"}];
const two = [chips[1], chips[2]];
i.atEditor.querySelectorAll = () => two;
markAtRefs(i);
assert.deepEqual(two.map(c => c.has("ref")), [false, false]);
assert.equal(two[0].title, "不在对话里，对方收不到");
assert.equal(two[1].title, "交给它。点一下改成只提到");
"""
        self.run_js(code, script)

    def test_toggle_and_send_hint(self):
        code = block("function atLead(", "function insertAt(")
        script = r"""
const assert = require("node:assert/strict");
const el = {hidden: true, textContent: "", title: ""};
const detail = {};
let i, mm = [], chatRcpt = [];
const $ = s => s === "#at-to" ? el : i, syncAt = () => {}, saveDraft = () => {}, readAtEditor = () => {};
const agentOf = id => ({name: id === "own" ? "群主" : id.toUpperCase()}), mmName = t => t.model, mmCurrent = () => mm, mainRecipient = () => ({id: "own", name: "群主"});
let outs = [];
const atOut = id => outs.includes(id);
const box = (value, tags) => { i = {value, atTags: tags.map(([id, pos]) => ({id, pos, label: "@" + id}))}; };
box("@a 不看 @b 的回复", [["a", 0], ["b", 6]]);
drawAtTo(i);
assert.deepEqual([el.hidden, el.textContent], [false, "交给 A"]);
// 点句中的 b：改成交给它
const chips = i.atTags.map(t => ({atTag: t, classList: {toggle() {}, contains: () => false}}));
i.atEditor = {querySelectorAll: () => chips};
toggleAt(i, chips[1]);
assert.equal(i.atTags[1].mode, "to");
assert.deepEqual(atTo(), ["a", "b"]);
assert.equal(el.textContent, "交给 A、B");
// 再点句首的 a：只提到
toggleAt(i, chips[0]);
assert.deepEqual(atTo(), ["b"]);
// 都只提到：交给当前对话
toggleAt(i, chips[1]);
assert.deepEqual(atTo(), []);
assert.equal(el.textContent, "交给 群主");
// 三位以上收起
box("@a @b @c 比一下", [["a", 0], ["b", 3], ["c", 6]]);
drawAtTo(i);
assert.equal(el.textContent, "交给 A、B 等 3 位");
assert.equal(el.title, "交给 A、B、C");
// 只 @ 了不在群里的：只有群主收到，和不 @ 一样，不写；点过标签也一样
outs = ["x", "y"];
box("@x 看下", [["x", 0]]);
drawAtTo(i);
assert.deepEqual([el.hidden, el.textContent, el.title], [true, "", ""]);
i.atTags[0].mode = "ref";
drawAtTo(i);
assert.equal(el.hidden, true);
box("@x @y 看下", [["x", 0], ["y", 3]]);
drawAtTo(i);
assert.equal(el.hidden, true);
// 同时 @ 了群成员：成员和群主都收到
box("@x @a 看下", [["x", 0], ["a", 3]]);
drawAtTo(i);
assert.equal(el.textContent, "交给 A、群主");
assert.equal(el.hidden, false);
// 加上群主：还是只有群主收到，不写
box("@own @x 看下", [["own", 0], ["x", 5]]);
drawAtTo(i);
assert.equal(el.hidden, true);
// 句中只提到不在群里的：只交给句首那位
box("@a 参考 @x 的", [["a", 0], ["x", 6]]);
drawAtTo(i);
assert.equal(el.textContent, "交给 A");
// 没有 @ 时不显示
box("普通的话", []);
drawAtTo(i);
assert.equal(el.hidden, true);
"""
        self.run_js(code, script)

    def test_follow_pill_shows_agent_avatar(self):
        code = block("function mmRecipients(", "function mmModel(")
        script = r"""
const assert = require("node:assert/strict");
let sel = [];
const mmCurrent = () => sel, detail = {}, esc = s => s, ICON = {down: "", x: ""};
const $ = () => ({classList: {toggle() {}}});
const mmName = t => t.agent || t.base, mmAvatar = t => `<i>${t.agent || t.base}</i>`;
sel = [{agent: "ccim", sub: "s1"}];
assert.match(mmRecipients(), /<i>ccim<\/i><b>追问<\/b>/);
sel = [{base: "codex", sub: "s1"}];
assert.match(mmRecipients(), /<i>codex<\/i><b>追问<\/b>/);
sel = ["a", "b", "c", "d"].map(agent => ({agent}));
const html = mmRecipients();
assert.equal((html.match(/<i>/g) || []).length, 3);
assert.match(html, /<b>提问<\/b><span>a、b、c、d<\/span>/);
"""
        self.run_js(code, script)


if __name__ == "__main__":
    unittest.main()
