"""回答真的被看到了才算已读（#1046）：在 Node 里跑网页里的判断，假的滚动位置和窗口焦点。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class SeenUITests(unittest.TestCase):
    def test_seen(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        i = html.index("let unseenNew = null;")
        code = html[i:html.index('addEventListener("focus"', i)]
        script = r"""
const assert = require("node:assert/strict");
let focus = true, viewingOk = true, EMBED_APP = false, features = [];
const appHas = n => features.includes(n);
const document = {hasFocus: () => focus, querySelector: () => null};
const viewing = () => viewingOk;
const thread = {scrollHeight: 2000, scrollTop: 1400, clientHeight: 600, getBoundingClientRect: () => ({top: 100})};
let ansTop = 300;
const ans = {classList: {contains: () => false}, nextElementSibling: null, getBoundingClientRect: () => ({top: ansTop})};
const $ = sel => sel === "#thread" ? thread : sel.startsWith("#rec-") ? {nextElementSibling: ans} : null;
let detail = {id: "c", log: [{type: "user"}, {type: "answer", text: "x"}]};
let row = {id: "c", attention: "done"};
const chatById = id => id === "c" ? row : null;
const seen = [];
const markSeen = (id) => { seen.push(id); row.attention = null; unseenNew = null; };
""" + code + r"""
// 在最底下、窗口在前、整条回答在屏幕上：算看过
assert.equal(seenNow("c", true), true);
// 回答很长，开头已经滚出屏幕：先不算
ansTop = 40;
assert.equal(seenNow("c", true), false);
assert.equal(seenNow("c", false), true);          // 用户自己滚到底：算
// 往上翻着：不算
thread.scrollTop = 900;
assert.equal(seenNow("c", false), false);
// 窗口不在最前面：不算
thread.scrollTop = 1400; focus = false;
assert.equal(seenNow("c", false), false);
focus = true;
// trySeen：有新回答、滚到底就标看过
trySeen(false);
assert.deepEqual(seen, ["c"]);
// 没有新回答不重复标
trySeen(false);
assert.deepEqual(seen, ["c"]);
// 列表那一行还没更新时，靠 unseenNew 记着
unseenNew = "c";
assert.equal(hasNew("c"), true);
trySeen(false);
assert.deepEqual(seen, ["c", "c"]);
// 外部应用里嵌的默认照旧，打开了 strict_seen 才这样
EMBED_APP = true;
assert.equal(strictSeen(), false);
features = ["strict_seen"];
assert.equal(strictSeen(), true);
console.log("ok");
"""
        r = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ok", r.stdout)
