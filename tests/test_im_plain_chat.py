"""个人空间按普通聊天来：没有章节，定时任务交给员工的提示不显示（#1076）。"""
from pathlib import Path
import shutil
import subprocess
import unittest

HTML = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")


def line(start):
    i = HTML.index(start)
    return HTML[i:HTML.index("\n", i)]


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class ImPlainChatTests(unittest.TestCase):
    def test_no_chapters_in_space(self):
        script = line("const chapKey =") + r"""
const assert = require("node:assert/strict");
let current = {im: false};
const r = {type: "user", at: 1};
assert.equal(chapKey(r), "user:1");
current.im = true;
assert.ok(!chapKey(r));
"""
        subprocess.run(["node", "-"], input=script, text=True, check=True)

    def test_preview_skips_schedule_prompt(self):
        i = HTML.index("function imPreview(c)")
        code = HTML[i:HTML.index("\n}\n", i) + 3]
        script = code + r"""
const assert = require("node:assert/strict");
const working = c => !!c.busy, imGroup = () => false;
assert.equal(imPreview({ask: "你好", title: "t"}), "你好");
assert.equal(imPreview({ask: "提醒 Boss", sched_turn: true, title: "t"}), "t");
assert.equal(imPreview({ask: "提醒 Boss", sched_turn: true, busy: true}), "正在处理…");
"""
        subprocess.run(["node", "-"], input=script, text=True, check=True)

    def test_schedule_prompt_hidden_in_space(self):
        self.assertIn('if (r.type === "user" && r.sched && current.im && src === "log") return', HTML)


if __name__ == "__main__":
    unittest.main()
