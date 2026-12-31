"""个人空间群聊里引用谁的消息就 @ 谁（#1097）。"""
from pathlib import Path
import shutil
import subprocess
import unittest

HTML = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class QuoteAtTests(unittest.TestCase):
    def test_quote_mentions_sender(self):
        i = HTML.index("function quoteAt(src, i)")
        code = HTML[i:HTML.index("\n}\n", i) + 3]
        script = code + r"""
const assert = require("node:assert/strict");
let current = {im: true}, group = true, calls = [];
const input = {atTags: [], setSelectionRange(){}};
const $ = () => input, setupAt = () => {}, syncAt = () => {}, imGroup = () => group;
const insertAt = items => { calls.push(items[0].id); input.atTags.push({id: items[0].id}); };
const agentOf = id => ({id, name: id}), mainRecipient = () => ({id: "boss", name: "群主"});
const detail = {log: [{type: "mention", agent: "pc"}, {type: "answer"}, {type: "user", text: "我说的"}]};
quoteAt("log", 0); assert.deepEqual(calls, ["pc"]);
quoteAt("log", 0); assert.deepEqual(calls, ["pc"]);          // 已经 @ 过不重复
quoteAt("log", 1); assert.deepEqual(calls, ["pc", "boss"]);  // 群主的回答 @ 群主
quoteAt("log", 2); assert.deepEqual(calls, ["pc", "boss"]);  // 自己的消息不加
input.atTags = []; calls = []; group = false;
quoteAt("log", 0); assert.deepEqual(calls, []);              // 单聊不加
group = true; current.im = false;
quoteAt("log", 0); assert.deepEqual(calls, []);              // 网页对话页不变
"""
        subprocess.run(["node", "-"], input=script, text=True, check=True)


if __name__ == "__main__":
    unittest.main()
