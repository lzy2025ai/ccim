"""侧边对话里回答下的操作按钮（#1062）：按钮带字，不放「标为章节」；主对话照旧。"""
from pathlib import Path
import shutil
import subprocess
import unittest

HTML = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text()


def _fn(name):
    start = HTML.index(f"function {name}(")
    return HTML[start:HTML.index("\n}\n", start) + 3]


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class SideActsTests(unittest.TestCase):
    def run_acts(self, side):
        script = _fn("msgActs") + _fn("mentionActs") + f"""
const assert = require("node:assert/strict");
const EMBED_SIDE = {str(side).lower()}, EMBED_APP = false;
const ICON = new Proxy({{}}, {{get: () => "<svg></svg>"}});
const q = s => JSON.stringify(s), msgTime = () => "", trBtn = () => "", msgMoreBtn = () => "";
const kbEnabled = () => false, notCreator = () => false, joinedGuest = () => false, canFork = () => true, canForkMention = () => true;
const chapKey = () => "k", ctxMachine = null, S = {{me: "m"}};
const current = {{}}, spaceGroup = () => false, EMBED = false;
const detail = {{id: "w-1", chapters: {{}}, log: [], busy: false}};
const a = msgActs("log", 0, {{type: "answer", text: "好"}});
const m = mentionActs(0, {{type: "mention", text: "好", chat: "w-2", state: "done"}}, null);
for (const h of [a, m]) {{
  assert.equal(h.includes("标为章节"), {str(not side).lower()});
  assert(h.includes("复制") && h.includes("引用"));
}}
assert.equal(a.includes("分叉"), {str(not side).lower()});   // 侧边栏窄，不分叉（#1157）
assert(m.includes("单独聊"));
"""
        subprocess.run(["node", "-e", script], check=True)

    def test_side_has_no_chapter_button(self):
        self.run_acts(True)

    def test_main_keeps_chapter_button(self):
        self.run_acts(False)

    def test_side_shows_labels(self):
        self.assertIn('if (EMBED_SIDE) document.documentElement.classList.add("embed-side");', HTML)
        self.assertIn("html.embed-side .msg-acts button:has(svg){width:auto;", HTML)


if __name__ == "__main__":
    unittest.main()
