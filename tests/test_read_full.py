"""内容没收完整按失败处理、超时算到内容收完（#1132）。用 node 跑网页里的函数，对着真的会断开、会卡住的服务。"""
import subprocess
import unittest
from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")


def part(start, end):
    i = HTML.index(start)
    return HTML[i:HTML.index(end, i)] + "\n"


SETUP = r"""
const assert = require("node:assert/strict"), http = require("node:http");
const EMBED_APP = false, EMBED_IN = false, PERF_SLOW = 1e9, marking = new Map(), hits = [], toasts = [];
let S = {me: "a", chats: [{id: "old"}]}, markVersion = 0, syncLists = false, STALE = null, drawn = 0, mode = "ok", agentSide = null;
let current = {view: "agents", id: "g1"};
const uiTimed = (n, f) => f, targetOf = () => null, machineOf = () => null, remoteHeader = () => ({}), appKeyHeader = () => ({}), srcHeader = () => ({});
const perfMark = () => {}, rowsSettle = () => {}, afterState = () => { drawn++; }, snapSoon = () => {}, pocketWin = () => null, tdWin = () => null, deskWin = () => null;
const agentSig = () => "sig", renderAgentSide = () => {}, narrow = () => false, menuReady = () => {}, toast = t => toasts.push(t);
const FULL = JSON.stringify({me: "a", chats: [{id: "new"}], name: "甲", id: "c1"});
const srv = http.createServer((q, r) => {
  hits.push(q.method + " " + q.url);
  q.resume();
  if (mode === "hang") return;                                    // 响应头都不回
  const code = mode === "gone" ? 404 : 200, out = mode === "gone" ? '{"error":"没有了"}' : FULL;
  if (mode === "empty") return r.writeHead(200).end();
  r.writeHead(code, {"Content-Type": "application/json", "Content-Length": Buffer.byteLength(out)});
  if (mode === "ok" || mode === "gone") return r.end(out);
  r.write(out.slice(0, 12));                                      // 先给一半
  if (mode === "cut") return setTimeout(() => r.destroy(), 20);   // 断开
  const t = setInterval(() => r.write(" "), 30);                  // drip：一点点给，一直收不完
  r.on("close", () => clearInterval(t));
});
const real = fetch;
globalThis.fetch = (p, o) => real(`http://127.0.0.1:${srv.address().port}${p}`, o);
const api = (...a) => api0(...a);
const limit = ms => { for (const k in READ_WAIT) READ_WAIT[k] = ms; };   // 只在测「卡住」时调短：测断开时调短，电脑忙就会先超时
const within = (p, ms) => Promise.race([p, new Promise((_, no) => setTimeout(() => no(new Error("一直在等")), ms))]);
"""
RUN = r"""
srv.listen(0, "127.0.0.1", async () => {
  try {
    await main();
    process.exit(0);
  } catch (e) { console.error(e); process.exit(1); }
});
"""
CODE = (part("const uiParse =", "\n") + part("const READ_WAIT =", "async function act(") + part("async function readChatRows(", "function afterState(){")
        + part("let agentRead = null;", "// 从别的对话点过来的"))


class ReadFull(unittest.TestCase):
    def node(self, body):
        code = SETUP + "let stateReq = null, stateAgain = null;\n" + CODE + "async function main(){" + body + "}" + RUN
        r = subprocess.run(["node", "-"], input=code, text=True, capture_output=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_cut_read_fails(self):
        self.node(r"""
  for (mode of ["cut", "empty"]) {
    for (const p of ["/api/chat?id=c1", "/api/chats", "/api/state"]) await assert.rejects(api0(p), /没收完整/);
  }
  assert.equal(hits.length, 6);                                   // 它自己不重发
  mode = "gone";                                                  // 后台说的错误照原来的
  await assert.rejects(api0("/api/chat?id=c1"), e => e.status === 404 && e.message === "没有了");
  mode = "ok";
  assert.equal((await api0("/api/chat?id=c1")).id, "c1");
""")

    def test_state_kept_then_recovers(self):
        self.node(r"""
  mode = "cut";
  await assert.rejects(loadState(true), /没收完整/);
  assert.equal(S.chats[0].id, "old"); assert.equal(drawn, 0);     // 上次的还在，没有画成空的
  for (mode of ["drip", "hang"]) {
    limit(300);
    const first = loadState(true), next = loadState(true);        // 第二个等第一个完了再取
    first.catch(() => { limit(30000); mode = "ok"; });
    await assert.rejects(within(first, 20000), /响应太慢/);
    await within(next, 20000);
    assert.equal(S.chats[0].id, "new"); assert.equal(stateReq, null);
    S = {me: "a", chats: [{id: "old"}]};
  }
  assert.equal(drawn, 2);
""")

    def test_wait_covers_body(self):
        self.node(r"""
  mode = "drip"; limit(300);
  await assert.rejects(within(api0("/api/chat?id=c1"), 20000), /响应太慢/);
  await assert.rejects(within(api0("/api/agent?id=g1"), 20000), /响应太慢/);
  await assert.rejects(within(api0("/api/space?inbox=1", undefined, "b", false, 150), 20000), /响应太慢/);
""")

    def test_writes_sent_once(self):
        self.node(r"""
  mode = "cut";
  assert.deepEqual(await api0("/api/chat/send", {id: "c1", text: "hi"}), {});      // 已经发出去了，不能当成没发
  assert.deepEqual(await api0("/api/chat/mention", {id: "c1", text: "hi"}), {});
  await assert.rejects(api0("/api/chat/new", {agent: "g1"}), /已经提交/);
  assert.deepEqual(hits, ["POST /api/chat/send", "POST /api/chat/mention", "POST /api/chat/new"]);
  hits.length = 0; mode = "drip"; limit(300);                                  // 改数据的不设时限：到点也不断开、不重发
  await assert.rejects(within(api0("/api/chat/send", {id: "c1", text: "hi"}), 700), /一直在等/);
  assert.equal(hits.length, 1);
""")

    def test_agent_list_kept(self):
        self.node(r"""
  await fetchAgentSide("g1", true);
  assert.equal(agentSide.chats[0].id, "new"); const had = agentSide;
  mode = "cut";
  assert.equal(await fetchAgentSide("g1", true), had); assert.equal(agentSide, had); assert.equal(toasts.length, 0);
  await fetchAgentSide("g1"); assert.equal(agentSide, had); assert.equal(toasts.length, 1);   // 自己点的：提示
  mode = "gone";                                                  // 真的没了：照原来的显示
  await fetchAgentSide("g1", true); assert.equal(agentSide.error, "没有了"); assert.equal(agentSide.chats.length, 0);
  mode = "cut"; agentSide = {id: "g1", chats: []};                // 还没有上次的：显示原因
  await fetchAgentSide("g1", true); assert.match(agentSide.error, /没收完整/);
""")


if __name__ == "__main__":
    unittest.main()
