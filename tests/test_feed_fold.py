"""定时动态点「全文」「展开」只改那一条、不整个重画，收起后回到这条开头（#781）。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class FeedFoldTests(unittest.TestCase):
    def test_fold_in_place(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        i = html.index("function feedFold(")
        source = html[i:html.index("\n}\n", html.index("function feedToggle(", i)) + 3]
        script = r"""
const assert = require("node:assert/strict");
const cls = () => { const s = new Set(); return {toggle: (c, on) => on ? s.add(c) : s.delete(c), contains: c => s.has(c), add: c => s.add(c)}; };
const el = (o = {}) => ({classList: cls(), textContent: "", ...o});
let postTop = 100, draws = 0, scrolls = 0;
const btn = el(), text = el({nextElementSibling: btn}); btn.classList.add("fmore"); text.classList.add("clamp");
const rbtn = el(), fr = el({querySelector: () => rbtn});
const post = {getBoundingClientRect: () => ({top: postTop}), querySelector: s => s === ".ftext" ? text : null, querySelectorAll: () => [el(), fr]};
const box = {scrollTop: 1000, getBoundingClientRect: () => ({top: 0}), querySelector: s => s.includes('"p1"') ? post : null};
const $ = () => box, CSS = {escape: String}, drawFeed = () => draws++, feedScroll = () => scrolls++;
const FEED = {open: new Set(), openRep: new Set()};
feedToggle("p1");
assert.deepEqual([FEED.open.has("p1"), text.classList.contains("clamp"), btn.textContent, draws, box.scrollTop], [true, false, "收起", 0, 1000]);
postTop = -400; feedToggle("p1");                       // 在底部点收起：回到这条开头
assert.deepEqual([FEED.open.has("p1"), text.classList.contains("clamp"), btn.textContent, box.scrollTop], [false, true, "全文", 600]);
postTop = 50; feedRepToggle("p1:1");
assert.deepEqual([FEED.openRep.has("p1:1"), fr.classList.contains("open"), rbtn.textContent, draws], [true, true, "收起", 0]);
feedToggle("gone");                                     // 找不到这条：照旧整个重画
assert.equal(draws, 1);
assert.equal(scrolls, 3);
"""
        subprocess.run(["node", "-e", source + script], check=True, timeout=10)


if __name__ == "__main__":
    unittest.main()
