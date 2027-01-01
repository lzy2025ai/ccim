"""同一个浏览器里的标签页共用一条推送连接（#1123）。"""
from pathlib import Path
import shutil
import subprocess
import unittest

from ccim import platform

ROOT = Path(__file__).resolve().parents[1]


def node(script):
    p = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, p.stderr[-2500:]


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class SharedEventsTests(unittest.TestCase):
    def test_served(self):
        data, ctype = platform.static_file("/events-1.js")
        self.assertIn(b"/api/events", data)
        self.assertTrue(ctype.startswith("text/javascript"))

    def test_worker(self):
        node(r"""
const assert = require("node:assert/strict");
let made = [], timers = [], onconnect;
const setTimeout = (f, ms) => timers.push([f, ms]), clearTimeout = () => {};
class EventSource { static CLOSED = 2; constructor(u){ this.url = u; this.readyState = 0; made.push(this); } close(){ this.readyState = 2; } }
const port = () => ({got: [], postMessage(m){ this.got.push(m); }, close(){}});
""" + (ROOT / "ccim/static/events-1.js").read_text(encoding="utf-8") + r"""
const a = port(), b = port();
onconnect({ports: [a]}); onconnect({ports: [b]});
assert.equal(made.length, 1);                          // 两页只连一条
made[0].onopen(); made[0].onmessage({data: "{}"});
for (const p of [a, b]) assert.deepEqual(p.got, [{hi: true}, {open: true}, {data: "{}"}]);
const c = port(); onconnect({ports: [c]});
assert.deepEqual(c.got, [{hi: true}, {open: true}]);   // 后来的：已经连上了，马上告诉它
a.onmessage({data: "bye"}); made[0].onmessage({data: "1"});
assert.equal(a.got.length, 3); assert.deepEqual(b.got.at(-1), {data: "1"});   // 关掉一页不影响别的
made[0].readyState = 2; made[0].onerror();             // 彻底断了：自己再连
assert.deepEqual(b.got.at(-1), {lost: true}); assert.equal(timers[0][1], 5000);
timers[0][0](); assert.equal(made.length, 2);
b.onmessage({data: "bye"}); c.onmessage({data: "bye"});
assert.equal(made[1].readyState, 2);                   // 都走了：放掉连接
onconnect({ports: [port()]}); assert.equal(made.length, 3);
""")

    def test_page(self):
        html = (ROOT / "ccim/web.html").read_text(encoding="utf-8")
        i = html.index("let esFails = 0;")
        code = html[i:html.index("function eventsBack(){", i)]
        node(r"""
const assert = require("node:assert/strict");
let EMBED_APP = false, APP = {}, S = {account: {id: "u1"}}, own = 0, back = 0, got = [], workers = [], on = {}, timers = [], noWorker = false, relay = false;
const window = {}, appHas = () => relay, onEvent = e => got.push(e), eventsBack = () => back++;
const pocketForward = () => {}, sideForward = pocketForward, deskForward = pocketForward;
const setTimeout = f => timers.push(f), clearTimeout = n => { if (n) timers[n - 1] = () => {}; };
const addEventListener = (t, f) => { on[t] = f; }, removeEventListener = t => { delete on[t]; };
class EventSource { constructor(){ own++; } }
class SharedWorker { constructor(u, n){ if (noWorker) throw new Error("no"); this.name = n; this.sent = []; this.port = {postMessage: m => this.sent.push(m), close(){}}; workers.push(this); } }
""" + code + r"""
const say = m => workers.at(-1).port.onmessage({data: m});
connectEvents(); assert.deepEqual([own, workers.length, workers[0].name], [0, 1, "ccim-events u1"]);
say({hi: true}); say({open: true}); say({data: '{"n":1}'});
assert.deepEqual([got, back], [[{n: 1}], 0]);
say({lost: true}); say({open: true}); assert.equal(back, 1);      // 断过又接上：补取一次
say({hi: true}); say({open: true}); assert.equal(back, 2);        // Worker 重开过：也补取
on.pagehide(); assert.deepEqual(workers[0].sent, ["bye"]);        // 这一页走了；后退回来再接上
on.pageshow({persisted: true}); assert.equal(workers.length, 2); say({hi: true}); say({open: true}); assert.equal(back, 3);
workers[1].onerror(); assert.deepEqual([own, workers[1].sent], [1, ["bye"]]);   // 没起来：自己连，以后也自己连
timers.forEach(f => f()); assert.equal(own, 1);
connectEvents(true); assert.deepEqual([own, workers.length], [2, 2]);
esAlone = false; connectEvents(); timers.at(-1)(); assert.equal(own, 3);        // 一直没回音
esAlone = false; noWorker = true; connectEvents(); assert.equal(own, 4);        // 浏览器不支持
noWorker = false; EMBED_APP = true; connectEvents(); assert.deepEqual([own, workers.length], [5, 3]);   // 应用里嵌的照旧
relay = true; connectEvents(); assert.equal(own, 5);
""")


if __name__ == "__main__":
    unittest.main()
