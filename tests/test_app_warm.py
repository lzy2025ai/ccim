"""应用同时开几个对话页（#1093）：推送由应用转来，提前打开好备着，发出去先显示用户那句话。"""
import shutil
import subprocess
import unittest
from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")


def cut(a, b):
    i = HTML.index(a)
    return HTML[i:HTML.index(b, i)]


def run(script):
    return subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class AppWarmTests(unittest.TestCase):
    def test_events(self):
        """转推送的不自己连；没要的照旧。备着时推送只记下来，不去刷新。"""
        p = run(r"""
const assert = require("node:assert/strict");
let EMBED_APP = true, EMBED_IN = false, own = true, opened = 0, wired = 0, loads = 0, again = 0, esFails = 0, marking = new Map(), syncLists = false, refreshTimer, starting = false;
let S = {me: "mac"}, detail = null; const APP = {heard: {}, onwire: () => wired++}, ROWS = {on: new Set(["mac"])}, window = {};
const appHas = n => { assert.equal(n, "relay_events"); return own; }, EventSource = function(){ opened++; };
const setTimeout = f => (f(), 1), loadState = () => loads++, refreshLists = async () => {}, toast = () => {}, reloadChat = async () => again++, pocketForward = () => {}, sideForward = () => {};
const appCall = () => { throw new Error("备着的页面不该接"); };
""" + cut("function refreshSoon(", "// 推送里带着变化的那条对话") + cut("function connectEvents(", "    if (ev.type === \"app_call\")") + r"""  throw new Error("往下处理了"); }
connectEvents(); assert.deepEqual([opened, wired, APP.wired], [0, 1, true]);
own = false; connectEvents(); assert.equal(opened, 1);
APP.standby = true; onEvent({type: "app_call"}); refreshSoon(); eventsBack(); assert.deepEqual([APP.again, loads, again], [true, 0, 0]);
APP.standby = false; detail = {log: []}; eventsBack(); assert.deepEqual([loads, again, ROWS.on.size], [1, 1, 0]);
assert.throws(() => onEvent({type: "idle"}), /往下处理了/);
""")
        self.assertEqual(p.returncode, 0, p.stderr[-2500:])

    def test_boot(self):
        """启动停在备着；没取到整体状态的，用上时再取；用上以后照原来的顺序打开。"""
        boot = cut("  if (EMBED_APP) {\n    $(\"#main\").innerHTML = APP_WAIT;", "  try { if (localStorage.getItem(\"ccim.listOff\")")
        p = run(r"""
const assert = require("node:assert/strict"), APP_WAIT = "加载中", main = {}, $ = () => main, document = {querySelector: () => null}, sessionStorage = {getItem: () => null, removeItem(){}}, UI = {}, marks = [], performance = {now: () => 1000};
let S, APP, feats, cfg, loads, early0, booted = false, appMaking = false, fail = false; const EMBED_APP = true;
const appHas = n => feats.includes(n), appCfg = () => cfg, appHello = async () => true, appInfo = async () => {}, appInfoLate = () => {}, pageLocal = () => true, connectEvents = () => {}, appMsg = () => {};
const perfMark = (k, n, ms) => marks.push(ms), appEarly = async () => { early0++; return true; };
const loadState = () => { loads++; return fail ? Promise.reject(new Error("断了")) : Promise.resolve().then(() => { S.me = "mac"; }); };
const tick = () => new Promise(r => setTimeout(r, 5));
async function start(){ let full = null, early = false;
""" + boot + r"""
  return {full, early}; }
const reset = (f, c = {}) => { S = {}; APP = {first: null}; feats = f; cfg = c; loads = early0 = 0; };
(async () => {
  let done = null; const go = () => { done = null; start().then(r => { done = r; }); };
  reset(["standby"]); go(); await tick(); assert.deepEqual([done, APP.standby, loads], [null, true, 1]);         // 停着等
  APP.first = {type: "open", chat: "c1"}; APP.poke(); await tick();
  assert.deepEqual([done.early, early0, APP.standby, APP.again, APP.t0], [false, 0, false, true, 1000]);          // 状态早取好了：不用再走先显示那条路
  fail = true; reset(["standby"]); go(); await tick(); assert.equal(done, null);                                   // 没取到也停着
  fail = false; APP.first = {type: "open", chat: "c1"}; APP.poke(); await tick(); assert.deepEqual([loads, early0, done.early], [2, 1, true]);
  reset(["standby"], {chat: "c1"}); go(); await tick(); assert.equal(done.early, true);                          // 已经说了开哪个：不等
  reset([]); go(); await tick(); assert.equal(done.early, true); assert.equal(APP.standby, undefined);           // 没要的照旧
})().catch(e => { process.stderr.write(String(e.stack)); process.exit(1); });
""")
        self.assertEqual(p.returncode, 0, p.stderr[-2500:])

    def test_opening(self):
        p = run(r"""
const assert = require("node:assert/strict"), main = {}, $ = () => main, OPEN_AGAIN = "", esc = s => String(s).replace(/</g, "&lt;");
""" + cut("function appOpening(m){", "async function appInfo(){") + r"""
appOpening({text: "<b>总结"}); assert.match(main.innerHTML, /app-wait.*msg me.*&lt;b>总结/s);      // app-wait：对话画出来之前一直留着
appOpening({text: "", files: ["a.docx", "b.png"]}); assert.match(main.innerHTML, /a\.docx、b\.png/);
""")
        self.assertEqual(p.returncode, 0, p.stderr[-2500:])


if __name__ == "__main__":
    unittest.main()
