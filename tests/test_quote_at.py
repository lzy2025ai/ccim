"""个人空间群聊里引用谁的话就只问谁（#1097）：引用卡片写上回复谁，发送时按人拆开。"""
from pathlib import Path
import shutil
import subprocess
import unittest

HTML = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")


def fn(name):
    i = HTML.index(name)
    return HTML[i:HTML.index("\n}\n", i) + 3]


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class QuoteSplitTests(unittest.TestCase):
    def test_quote_to(self):
        script = fn("function quoteTo(src, i)") + r"""
const assert = require("node:assert/strict");
let current = {im: true}, group = true;
const spaceGroup = () => group, agentOf = id => ({id, name: "成员" + id}), mainRecipient = () => ({id: "boss", name: "群主"});
const detail = {log: [{type: "mention", agent: "pc"}, {type: "answer"}, {type: "user", text: "我说的"}]};
assert.deepEqual(quoteTo("log", 0), {id: "pc", name: "成员pc"});
assert.deepEqual(quoteTo("log", 1), {id: "boss", name: "群主"});
assert.equal(quoteTo("log", 2), null);          // 自己的话不带
group = false; assert.equal(quoteTo("log", 0), null);
group = true; current.im = false; assert.equal(quoteTo("log", 0), null);
"""
        subprocess.run(["node", "-"], input=script, text=True, check=True)

    def test_split(self):
        script = fn("async function quoteSplit(") + r"""
const assert = require("node:assert/strict");
const entry = {value: "", atTags: [], setSelectionRange(){}};
let detail = {id: "g"}, quotes, pendingFiles, chatRcpt, sent = [], at = null;
const $ = () => entry, atRestore = (e, t) => { e.atTags = t; }, agentOf = id => ({id});
const insertAt = items => { at = items[0].id; };
const sendChat = async () => { sent.push({to: at, text: entry.value, tags: entry.atTags.map(t => t.id), qs: quotes.list.map(q => q.text), files: pendingFiles.length}); at = null; };
const A = {id: "a"}, B = {id: "b"};
(async () => {
  // 只引用了一个人：一条发给他，输入框里的话一起带上
  await quoteSplit(entry, "你看呢", [], [1], [{text: "A说", note: "", to: A}, {text: "我说", note: ""}]);
  assert.deepEqual(sent, [{to: "a", text: "你看呢", tags: [], qs: ["A说", "我说"], files: 1}]);
  // 引用了两个人：各发各的，输入框里的话单独一条，按它自己的 @（没有就只记下）
  sent = [];
  await quoteSplit(entry, "你们怎么看", [], [], [{text: "A说", note: "嗯", to: A}, {text: "B说", note: "", to: B}, {text: "A又说", note: "", to: A}]);
  assert.deepEqual(sent, [
    {to: "a", text: "", tags: [], qs: ["A说", "A又说"], files: 0},
    {to: "b", text: "", tags: [], qs: ["B说"], files: 0},
    {to: null, text: "你们怎么看", tags: [], qs: [], files: 0}]);
  // 只引用了一个人、输入框里另外 @ 了人：输入框里的话按它自己的 @ 单独发
  sent = [];
  await quoteSplit(entry, "@B 你也看看", [{id: "b"}], [], [{text: "A说", note: "", to: A}]);
  assert.deepEqual(sent, [{to: "a", text: "", tags: [], qs: ["A说"], files: 0}, {to: null, text: "@B 你也看看", tags: ["b"], qs: [], files: 0}]);
  // 拆开的每条都去掉了回复对象，不会再拆一次
  assert.ok(quotes.list.every(q => !q.to));
})().catch(e => { console.error(e); process.exit(1); });
"""
        subprocess.run(["node", "-"], input=script, text=True, check=True)

    def test_selection_quote(self):
        """选中一段再引用（#1097 第二轮）：按那条回答自己的「引用」按钮认出是谁的话。"""
        self.assertIn("addQuote(text, selQuoteTo(ans))", HTML)
        script = fn("function selQuoteTo(ans)") + r"""
const assert = require("node:assert/strict");
const quoteTo = (src, i) => ({src, i});
const btn = on => ({getAttribute: () => on});
const holder = on => ({querySelector: () => on ? btn(on) : null});
const ans = on => ({closest: () => holder(on)});
assert.deepEqual(selQuoteTo(ans('quoteMsg(this,"log",7)')), {src: "log", i: 7});    // 群主的回答
assert.deepEqual(selQuoteTo(ans("quoteMsg(this,'log',12)")), {src: "log", i: 12});  // 成员的回答
assert.equal(selQuoteTo(ans(null)), null);
"""
        subprocess.run(["node", "-"], input=script, text=True, check=True)

    def test_send_hooks(self):
        self.assertIn("if (qs.some(x => x.to)) return quoteSplit(entry, raw, tags, files, qs);", HTML)
        self.assertIn('api("/api/chat/send", {id: src.id, text: v, files, typed: true,', HTML)


if __name__ == "__main__":
    unittest.main()
