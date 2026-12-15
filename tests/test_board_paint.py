"""任务面板内容没变时不重写页面（#809）。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class BoardPaintTests(unittest.TestCase):
    def test_same_content_is_not_rewritten(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        i = html.index("function boardPaint(")
        source = html[i:html.index("async function renderBoard(", i)]
        self.assertIn("if (!boardPaint(page, quick || fromStats)) return;", html)
        script = r"""
const assert = require("node:assert/strict");
let writes = 0, board = null, boardReply = null, BSEL = null;
const main = {set innerHTML(v){ writes++; board = {html: v}; }};
const $ = sel => sel === "#main" ? main : board;
assert.equal(boardPaint("<a>", true), true);          // 页面上还没有：写
assert.equal(boardPaint("<a>", true), false);         // 内容一样：不重写，节点还是那个
const kept = board;
assert.equal(boardPaint("<a>", true), false);
assert.equal(board, kept);
assert.equal(boardPaint("<b>", true), true);          // 内容变了：写
assert.equal(boardPaint("<b>", false), true);         // 刚进到任务面板：总是写
boardReply = {id: "x"};
assert.equal(boardPaint("<b>", true), true);          // 正在回复：照旧重写
boardReply = null; BSEL = new Set();
assert.equal(boardPaint("<b>", true), true);          // 正在多选：照旧重写
BSEL = null;
assert.equal(boardPaint("<b>", true), false);
assert.equal(writes, 5);
"""
        subprocess.run(["node", "-e", source + script], check=True, timeout=10)


if __name__ == "__main__":
    unittest.main()
