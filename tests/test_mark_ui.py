"""在 Node 中直接执行网页里的保存和刷新逻辑，控制响应返回顺序。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class MarkUITests(unittest.TestCase):
    def test_marks(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")

        def block(start, end):
            i = html.index(start)
            return html[i:html.index(end, i)]

        code = (block("let stateReq =", "function afterState()")
                + block("function refreshSoon(", "// =================")
                + block("async function saveChatMark(", "async function chatTodo(")
                + block("async function refreshLists(", "async function moveChat("))
        script = r"""
const assert = require("node:assert/strict");
const noop = () => {}, SP = {chats:new Set()}, current = {view:"chats"};
const detail = null, agentSide = null, boardStats = null, EMBED_IN = false;
const renders = [], messages = [], reads = [], saves = [], timers = new Set();
const renderList = () => renders.push(S.chats[0]?.archived), afterState = renderList;
const drawAttention = noop, closePop = noop, toast = s => messages.push(s), snapSoon = noop, perfMark = noop;
const api0 = () => new Promise(resolve => reads.push(resolve));
const machineOfChat = c => c.machine, rowOf = id => S.chats.find(c => c.id === id);
const api = (path, body, machine) => new Promise((resolve,reject) => saves.push({resolve,reject,machine}));
const setTimeout = fn => {timers.add(fn); return fn}, clearTimeout = fn => timers.delete(fn);
const MORE = {rows:{},known:{},archLoaded:true};
let STALE = null, refreshTimer = null;
const a = {id:"a",machine:"m",pin:-1}, b = {id:"b",title:"old"}, child = {id:"sub",mention_of:"a"};
let S = {chats:[a,b,child]};
(async () => {
  // 操作前已在路上的响应，晚于保存返回。连续操作不同对话只补一次状态。
  const old = loadState(true);
  const first = markChat("a",{archived:true,pin:null});
  assert.deepEqual(renders,[true]);
  assert.equal(messages.length,0);
  assert.equal(child.archived,true);
  assert.equal(saves[0].machine,"m");
  const second = markChat("b",{pin:true,archived:null});
  assert.ok(b.pin < 0);
  saves[1].resolve({pin:-8}); await second;
  assert.equal(b.pin,-8);
  assert.equal(timers.size,0);
  saves[0].resolve({archived:true,pin:null}); await first;
  assert.equal(messages[0],"已标为完成");
  reads.shift()({chats:[{id:"a",archived:false}]}); await old;
  assert.equal(S.chats[0],a);
  assert.equal(MORE.rows.a.archived,true);
  assert.equal(timers.size,1);
  timers.forEach(f=>f()); timers.clear();
  assert.equal(reads.length,1);
  reads.shift()(S); await stateReq;

  // 回退只恢复改动字段，保留推送写入的进度。重复点击同一条不会多发一次。
  const undo = markChat("a",{archived:null});
  assert.ok(!a.archived && !child.archived);
  await markChat("a",{pin:true});
  assert.equal(saves.length,3);
  a.doing = "new step";
  saves[2].reject(Error("failed")); await undo;
  assert.equal(a.archived,true); assert.equal(child.archived,true);
  assert.equal(a.doing,"new step");
  assert.equal(messages.at(-1),"failed");

  // 已经在途的分页不能把旧标题带回来。
  let reply, calls=0;
  const page = readChatRows(() => ++calls===1 ? new Promise(r=>reply=r) : Promise.resolve(b.title));
  const rename = markChat("b",{title:"new  name"});
  assert.equal(b.title,"new  name");
  reply("old");
  saves[3].resolve({title:"new name"}); await rename;
  assert.equal(await page,"new name");
  assert.equal(calls,2);

  const hist = {id:"app",pin:-2};
  const drawn=[];
  const done = saveChatMark(hist,{archived:true,pin:null},()=>drawn.push(!!hist.archived));
  assert.deepEqual(drawn,[true]);
  saves[4].reject(Error("rejected")); await done;
  assert.deepEqual(drawn,[true,false]);
  assert.equal(hist.pin,-2);
  assert.ok(!("archived" in hist));
  console.log("done");
})().catch(e => { console.error(e); process.exitCode=1; });
"""
        run = subprocess.run(["node", "-e", code + script], capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.strip(), "done")
