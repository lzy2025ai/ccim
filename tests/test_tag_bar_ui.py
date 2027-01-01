"""对话列表的标签排（#880）：「全部」不跟着横向滑动，滑开后左边渐隐，重画后位置留着。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class TagBarTests(unittest.TestCase):
    def test_all_stays_outside_scroller(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        i = html.index("function tagBar(){")
        code = html[i:html.index("async function pickTag(", i)]
        script = r"""
const assert = require("node:assert/strict");
const TAG_NONE = "*", esc = s => s, q = s => JSON.stringify(s), hashTag = t => "#" + t, tagVocab = () => ["产品", "资料"];
let chatTag = "", chatFilter = "";
let [fixed, moving] = tagBar().split('<div class="tagscroll"');
assert.match(fixed, />全部</);
assert.match(fixed, /tchip  on/);
assert.doesNotMatch(moving, />全部</);
for (const t of ["#产品", "#资料", "未分类"]) assert.ok(moving.includes(t) && !fixed.includes(t));

chatTag = "资料";                       // 选中后面的标签：「全部」还在固定的那块
[fixed, moving] = tagBar().split('<div class="tagscroll"');
assert.match(fixed, />全部</);
assert.match(moving, /tchip  on" aria-pressed="true"[^>]*>#资料/);

chatFilter = "#产";                     // 搜索框里打 #名字：只列对得上的
assert.ok(!tagBar().includes("全部") && tagBar().includes("#产品") && !tagBar().includes("#资料"));

const set = {}, el = {scrollLeft: 0, classList: {toggle: (k, v) => { set[k] = v; }}};
tagMoved(el); assert.equal(set.moved, false);
el.scrollLeft = 60; tagMoved(el); assert.equal(set.moved, true);
console.log("done");
"""
        run = subprocess.run(["node", "-e", code + script], capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.strip(), "done")


if __name__ == "__main__":
    unittest.main()
