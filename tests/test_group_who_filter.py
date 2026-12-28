"""群聊按成员筛选消息（#990）：选一位只留它答过的那几轮。"""
import os
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class GroupWhoFilterTests(unittest.TestCase):
    def setUp(self):
        self.html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")

    def block(self, start, end):
        i = self.html.index(start)
        return self.html[i:self.html.index(end, i)]

    def test_keep_rows(self):
        code = (self.block("let threadWho =", "function whoBtn(")
                + self.block("function whoKeep(", "async function revealDir(")
                + self.block("function mentionUnder(", "function mentionGroup("))
        script = r"""
const assert = require("node:assert/strict");
let detail = {id: "g", agent: "host", members: ["a", "b"]};
const mainRecipient = () => ({id: "host", name: "群主"}), agentOf = id => ({id, name: id});
const log = [
  {type: "user", id: "u1", to: ["a"]}, {type: "mention", msg: "u1", agent: "a", chat: "sa"}, {type: "file", sub: "sa"},
  {type: "user", id: "u2"}, {type: "answer"},
  {type: "user", id: "u3", to: ["b"], call: true}, {type: "mention", msg: "u3", agent: "b", chat: "sb"}, {type: "answer", reply_to: "u3"},
  {type: "work", agent: "x", sub: "sb"}, {type: "diary"},
  {type: "user", id: "u4", by: "host"}, {type: "mention", msg: "u4", agent: "a", by: "host"},
];
const shown = who => log.map((r, i) => whoKeep(log, who)(r) ? i : -1).filter(i => i >= 0);
assert.deepEqual(shown("a"), [0, 1, 2, 10, 11]);          // a 答过的两轮（含群主找它的那条）和它发的文件
assert.deepEqual(shown("b"), [5, 6, 8]);                  // b 的那一轮、它开的任务
assert.deepEqual(shown("host"), [3, 4, 5, 7, 10]);        // 群主答过的、它自己 @ 人的那条；日记不算
assert.equal(whoOf(), "");                                // 没选过：全部成员
threadWho = {chat: "g", who: "a"};
assert.equal(whoOf(), "a");
detail = {id: "other", members: ["a"]};
assert.equal(whoOf(), "");                                // 换了对话不带过去
"""
        subprocess.run(["node", "-"], input=code + script, text=True, check=True)

    def test_group_answers(self):
        code = (self.block("let threadWho =", "function whoBtn(")
                + self.block("function mentionUnder(", "function answerGroup("))
        script = r"""
const assert = require("node:assert/strict");
const EMBED = true, q = JSON.stringify;
let detail = {id: "g", agent: "host", members: ["a", "b"], log: [
  {type: "user", id: "u", to: ["a", "b"], call: true},
  {type: "mention", msg: "u", agent: "a"}, {type: "mention", msg: "u", agent: "b"}, {type: "answer", reply_to: "u"}]};
const mainRecipient = () => ({id: "host"}), agentOf = id => ({id});
const mentionOne = r => "M:" + r.agent, includeMain = answers => answers.unshift("HOST");
const answerGroup = (mid, answers) => answers.join("|");
assert.equal(mentionGroup("u"), "HOST|M:a|M:b");
threadWho = {chat: "g", who: "b"};
assert.equal(mentionGroup("u"), "M:b");
threadWho = {chat: "g", who: "host"};
assert.equal(mentionGroup("u"), "HOST");
detail.log[0].call = false;
assert.equal(mentionGroup("u"), "");                      // 群主没答这一轮
"""
        subprocess.run(["node", "-"], input=code + script, text=True, check=True)


class RevealDirTests(unittest.TestCase):
    def test_open_root_itself(self):
        import tempfile
        from unittest import mock
        from ccim import workspace
        with tempfile.TemporaryDirectory() as d, mock.patch.object(workspace.subprocess, "run") as run:
            open(os.path.join(d, "a.txt"), "w").close()
            workspace.reveal(d, "")
            self.assertEqual(run.call_args[0][0], ["open", os.path.realpath(d)])    # 不给路径：打开工作目录
            workspace.reveal(d, "a.txt")
            self.assertEqual(run.call_args[0][0][:2], ["open", "-R"])                # 文件照旧在访达里选中


if __name__ == "__main__":
    unittest.main()
