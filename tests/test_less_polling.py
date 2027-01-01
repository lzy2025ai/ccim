"""网页少做无用的拉取（#1047）：请求带来源、后台不重取、读别的电脑有超时、个人空间不反复取。"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from ccim import peers, perf, registry

HTML = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")


def func(start):
    i = HTML.index(start)
    return HTML[i:HTML.index("\n}\n", i) + 3]


def line(start):
    i = HTML.index(start)
    return HTML[i:HTML.index("\n", i)]


def node(script):
    subprocess.run(["node", "-"], input=script, text=True, check=True)


class SourceTests(unittest.TestCase):
    def test_src_of(self):
        chrome = {"User-Agent": "Mozilla/5.0 (Macintosh) AppleWebKit/537.36 Chrome/159.0 Safari/537.36", "X-CCIM-Src": "settings hidden"}
        self.assertEqual(perf.src_of(chrome), "chrome settings hidden")
        self.assertEqual(perf.src_of({"User-Agent": "Mozilla/5.0 AppleWebKit/605.1.15 (KHTML, like Gecko)", "X-CCIM-Src": "embed-pocket"}),
                         "webkit embed-pocket")
        self.assertEqual(perf.src_of({"User-Agent": "Mozilla/5.0 obsidian/1.8 Electron/33 Chrome/130", "X-CCIM-App": "k"}), "obsidian app")
        self.assertEqual(perf.src_of({"User-Agent": "Python-urllib/3.12"}), "python")
        self.assertEqual(perf.src_of({}), "none")
        self.assertEqual(perf.src_of({"User-Agent": "curl/8", "X-CCIM-Src": "-"}), "curl")
        self.assertEqual(perf.src_of({"User-Agent": "curl/8", "X-CCIM-Src": "a\nb<x>" + "y" * 100}), "curl " + ("abxy" + "y" * 100)[:60])

    def test_every_record_has_src(self):
        home = tempfile.mkdtemp()
        old = registry.HOME
        registry.HOME = home
        try:
            with perf.Track("api", "GET /api/dev", src="chrome settings hidden"):
                pass
            with perf.Track("api", "GET /api/x", src=None):
                pass
            with open(os.path.join(home, "perf", "perf.jsonl"), encoding="utf-8") as f:
                rows = [json.loads(x) for x in f]
        finally:
            registry.HOME = old
            shutil.rmtree(home)
        self.assertEqual(rows[0]["src"], "chrome settings hidden")
        self.assertNotIn("src", rows[1])

    def test_quick_reads(self):
        for p in ("/api/space", "/api/kb/manifest", "/api/skills/manifest"):
            self.assertIn(p, peers.QUICK)


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class PageTests(unittest.TestCase):
    def test_src_header(self):
        node(func("function srcHeader()") + r"""
const assert = require("node:assert/strict");
globalThis.window = {}; window.parent = window;
globalThis.location = {hash: "#/settings/dev", search: ""};
globalThis.document = {hidden: false};
assert.deepEqual(srcHeader(), {"X-CCIM-Src": "settings"});
document.hidden = true;
assert.deepEqual(srcHeader(), {"X-CCIM-Src": "settings hidden"});
window.parent = {}; location.search = "?embed=pocket"; location.hash = ""; document.hidden = false;
assert.deepEqual(srcHeader(), {"X-CCIM-Src": "embed-pocket"});
window.parent = window; location.search = "";
assert.deepEqual(srcHeader(), {"X-CCIM-Src": "-"});
""")

    def test_refresh_waits_while_hidden(self):
        node(func("function refreshSoon(") + line("function bgQuiet()") + r"""
const assert = require("node:assert/strict");
let EMBED_IN = false, EMBED_APP = false, S = {me: "m"}, APP = {}, syncLists = false, refreshTimer = null, marking = new Set();
let loads = 0, lists = 0;
const loadState = () => { loads++; }, refreshLists = () => { lists++; return Promise.resolve(); }, toast = () => {};
globalThis.document = {hidden: true};
refreshSoon(); refreshSoon(true);
setTimeout(() => {
  assert.equal(loads + lists, 0);                // 在后台：不取
  document.hidden = false;
  refreshSoon();                                 // 切回前台补一次，后台时要过的列表同步也带上
  setTimeout(() => {
    assert.equal(lists, 1); assert.equal(loads, 0);
    EMBED_APP = true; document.hidden = true;    // 应用里嵌的：照旧马上取
    refreshSoon();
    setTimeout(() => { assert.equal(loads, 1); }, 450);
  }, 450);
}, 450);
""")

    def test_dev_poll_waits_while_hidden(self):
        node(line("let devMissed = false;") + "\n" + func("function devPoll()") + r"""
const assert = require("node:assert/strict");
let current = {view: "settings", id: "dev"}, n = 0;
const renderDev = () => { n++; };
globalThis.window = {};
globalThis.document = {hidden: true};
globalThis.setTimeout = (f) => { f(); return 1; }; globalThis.clearTimeout = () => {};
devPoll();
assert.equal(n, 0); assert.equal(devMissed, true);
document.hidden = false; devPoll();
assert.equal(n, 1);
""")

    def test_space_keeps_slow_machine(self):
        node(line("const IM =") + "\n" + line("const IM_WAIT =") + "\n" + HTML[HTML.index("function imLoad(){"):HTML.index("let imSoonT=0;")] + r"""
const assert = require("node:assert/strict");
const S = {me: "a"}, current = {}, detail = null;
const ms = [{id: "a"}, {id: "b"}];
const chatMachines = () => ms, readChatRows = f => f(), imNavCount = () => {}, imList = () => {}, snapSoon = () => {};
let slow = false, waits = [];
const api0 = async (path, body, m, again, wait) => {
  waits.push([m, wait]);
  if (m === "b" && slow) throw new Error("响应太慢");
  return {space_chat: true, rows: [{id: m + "1"}]};
};
(async () => {
  await imLoad();
  assert.deepEqual(IM.rows.map(c => c.id).sort(), ["a1", "b1"]);
  assert.deepEqual(waits, [["a", 0], ["b", IM_WAIT]]);   // 本机不设上限，别的电脑最多等 IM_WAIT
  slow = true;
  await imLoad();
  assert.deepEqual(IM.rows.map(c => c.id).sort(), ["a1", "b1"]);   // 慢的那台先用上次的
  assert.ok(IM.failed);
  assert.ok(IM.ready.has("b"));
})();
""")

    def test_space_asks_once_per_chat(self):
        self.assertIn('!IM.asked.has(mid+"/"+id)) { IM.asked.add(mid+"/"+id); imSoon(); }', HTML)
        self.assertIn("function imSoon(){ if (document.hidden) return;", HTML)


if __name__ == "__main__":
    unittest.main()
