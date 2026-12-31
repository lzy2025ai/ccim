"""应用自己画顶栏（own_bar，#1100）：页面不画那一条，标题、在不在干活告诉应用；没要的照旧。"""
import shutil
import subprocess
import unittest
from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")


def cut(a, b):
    i = HTML.index(a)
    return HTML[i:HTML.index(b, i)]


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class OwnBarTests(unittest.TestCase):
    def test_page(self):
        code = cut("function appTitle(){", "function appTabsDraw(")
        script = r"""
const assert = require("node:assert/strict");
const EMBED_APP = true, APP = {}, ICON = {}, said = [];
let booted = true, own = true, bars = 0, loads = 0, detail = null;
const appHas = n => { assert.equal(n, "own_bar"); return own; }, appSay = (t, m) => said.push([t, m]);
const bar = {querySelector: () => ({})}, document = {querySelector: () => null, createElement: () => bar, body: {prepend: () => bars++}, hidden: true};
const appPinsLoad = () => loads++, appStatusLoad = () => loads++, appTabsDraw = () => {}, appDrawsWho = () => false, addEventListener = () => {}, setInterval = () => {};
""" + code + r"""
appBarDraw(); assert.deepEqual(said, []);                                   // 对话还没打开
detail = {id: "c1", title: "新对话", log: []}; appBarDraw(); appBarDraw();
assert.deepEqual(said.splice(0), [["title", {chat: "c1", title: "", busy: false}]]);   // 没说过话：标题是空的；没变不重发
detail = {id: "c1", title: "整理发票", busy: 1, log: [{type: "user"}]}; appBarDraw();
detail = {...detail, busy: 0}; appBarDraw(); appBarDraw();
detail = {...detail, title: "按月整理发票"}; appBarDraw();
assert.deepEqual(said.splice(0).map(x => [x[1].title, x[1].busy]), [["整理发票", true], ["整理发票", false], ["按月整理发票", false]]);
assert.deepEqual([bars, loads], [0, 0]);                                    // 不画，也不去取置顶和历史
own = false; appBarDraw(); assert.deepEqual([bars, loads, said.length], [1, 1, 0]);   // 没要的照旧
"""
        p = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr[-2500:])


if __name__ == "__main__":
    unittest.main()
