"""对话打不开、一直加载时的「重新加载」（#1103）。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class OpenAgainTests(unittest.TestCase):
    def test_page(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        i = html.index("const OPEN_AGAIN =")
        code = html[i:html.index("async function openChatNow(", i)]
        script = r"""
const assert = require("node:assert/strict");
let EMBED_APP = true, booted = true, STALE = null, reloads = 0, calls = [], waits = [];
const window = {}, store = {}, APP = {es: null, hold: false}, esc = s => String(s);
const location = {reload(){ reloads++; }}, sessionStorage = {setItem(k, v){ store[k] = v; }};
const connectEvents = again => calls.push(["events", again]);
const openChatNow = (id, seq) => { calls.push(["open", id]); return new Promise(ok => waits.push(ok)); };
const tick = () => new Promise(r => setTimeout(r, 0));
""" + code + r"""
(async () => {
  // 没连上：中文说明；后台给的说明照原样
  for (const m of ["Load failed", "Failed to fetch"]) assert.match(openFailed("打不开", new TypeError(m), "x()"), /没连上 ccim，再试一次。.*onclick="x\(\)">重新加载/);
  assert.match(openFailed("打不开", Object.assign(new Error("找不到这个对话。"), {status: 404}), "x()"), /找不到这个对话。/);
  assert.match(OPEN_WAIT, /重新加载/);

  // 应用里：先放掉推送，对话取到了再接上
  openChat("c1"); waits.shift()(); await tick(); assert.deepEqual(calls, [["open", "c1"]]); calls = [];   // 平常打开不动推送
  let closed = 0; APP.es = {close(){ closed++; }};
  openAgain(); assert.deepEqual([closed, APP.es, calls], [1, null, [["open", "c1"]]]);
  openAgain(); waits.shift()(); await tick(); assert.equal(calls.filter(c => c[0] === "events").length, 0);   // 连点两次：前一次的结果不算
  waits.shift()(); await tick(); assert.deepEqual(calls.at(-1), ["events", true]); assert.equal(calls.length, 3);

  // 应用里页面还没打开完：整页重来，记着先取对话
  booted = false; openAgain(); assert.deepEqual([reloads, store["ccim.openAgain"]], [1, "1"]);
  // 网页里：就地重开，不动推送
  EMBED_APP = false; booted = true; calls = []; APP.es = {close(){ closed++; }};
  openAgain(); waits.shift()(); await tick(); assert.deepEqual([calls, closed, reloads], [[["open", "c1"]], 1, 1]);
})().catch(e => { process.stderr.write(String(e.stack)); process.exit(1); });
"""
        p = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr[-2500:])


if __name__ == "__main__":
    unittest.main()
