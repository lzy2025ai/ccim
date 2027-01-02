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
const noop = () => {}, SP = {chats:new Set()}, current = {view:"chats"}, inChats = c => !c.agent || !!c.via_chats;
const detail = null, agentSide = null, boardStats = null, EMBED_IN = false, EMBED_APP = false;
const renders = [], messages = [], reads = [], saves = [], timers = new Set();
const beginChatMotion = () => noop;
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
  assert.equal(messages.length,0); assert.ok(a.archived_at);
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

    def test_head_merge(self):
        """标完成、置顶、删除、批量完成之后（#789）：按响应里带回的首页变化就地改列表，不再取整体状态；对面是旧版本才整份取。"""
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")

        def block(start, end):
            i = html.index(start)
            return html[i:html.index(end, i)]

        code = (block("let stateReq =", "function afterState()")
                + block("function refreshSoon(", "// =================")
                + block("async function saveChatMark(", "async function chatTodo(")
                + block("async function refreshLists(", "function renameChat(")
                + block("async function finishOpen(", "function openBoardReply(") + "const boardLeave = draw => draw();\n")
        script = r"""
const assert = require("node:assert/strict");
const noop = () => {}, SP = {chats:new Set()}, current = {view:"chats"}, inChats = c => !c.agent || !!c.via_chats;
const detail = null, agentSide = null, EMBED_IN = false, EMBED_APP = false;
let boardStats = null, boardReply = null, BSEL = null, draws = 0;
const messages = [], calls = [], timers = new Set();
const beginChatMotion = () => noop;
const renderList = () => { draws++; }, afterState = renderList, renderBoard = noop;
const drawAttention = noop, closePop = noop, toast = s => messages.push(s), snapSoon = noop, perfMark = noop;
const act = fn => fn(), withOpen = () => S.chats, listRows = () => S.chats;
const machineOfChat = c => c.machine, rowOf = id => S.chats.find(c => c.id === id) || MORE.rows[id];
const send = (path, body, machine) => new Promise((resolve, reject) => calls.push({path, body, machine, resolve, reject}));
const api = send, api0 = send;
const setTimeout = fn => {timers.add(fn); return fn}, clearTimeout = fn => timers.delete(fn);
const MORE = {rows:{}, known:{}, next:{}, archLoaded:false}, FAM = new Map();
let STALE = null, refreshTimer = null;
const row = (id, extra) => ({id, machine:"m", title:id, ...extra});
let S = {me:"m", chats:[row("a"), row("b"), row("p", {pin:-5}), row("q", {pin:-3}), {id:"far", machine:"n"}],
         machine_info:{m:{chat_more:{older:3, archived:0, next:"cur"}}, n:{chat_more:{older:0, archived:0, next:null}}}};
const ids = () => S.chats.map(c => c.id).sort().join();
const quiet = () => { assert.equal(timers.size, 0); assert.ok(!calls.some(c => c.path === "/api/state")); };
(async () => {
  // 标完成：带上这台电脑手上的编号；响应里 a 出去、下一条 c 进来、计数更新。不取整体状态。
  let p = markChat("a", {archived:true, pin:null});
  assert.deepEqual(calls[0].body.have, ["a","b","p","q"]);           // 别的电脑上的不带
  calls.shift().resolve({id:"a", archived:true, head:{enter:[{id:"c", title:"补进来的"}], leave:["a"], more:{older:2, archived:1, next:"cur2"}}});
  await p;
  assert.equal(ids(), "b,c,far,p,q");
  assert.equal(S.chats.find(c => c.id === "c").machine, "m");
  assert.deepEqual(S.machine_info.m.chat_more, {older:2, archived:1, next:"cur2"});
  assert.ok(!MORE.rows.a && MORE.known.a.archived);                  // 已完成页没翻开：算在计数里，按编号还找得到
  assert.equal(messages.length, 0);
  quiet();

  // 已完成页翻开过：留在那一页里。取消完成：回到首页，挤出去的一条在更早的页翻开过时留在那一页。
  MORE.archLoaded = true;
  p = markChat("b", {archived:true, pin:null});
  calls.shift().resolve({id:"b", archived:true, head:{enter:[], leave:["b"], more:{older:2, archived:2, next:"cur2"}}});
  await p;
  assert.equal(MORE.rows.b.archived, true);
  MORE.next.m = "x";
  p = markChat("b", {archived:null});
  calls.shift().resolve({id:"b", head:{enter:[{id:"b", title:"b"}], leave:["c"], more:{older:3, archived:1, next:"cur3"}}});
  await p;
  assert.equal(ids(), "b,far,p,q");
  assert.ok(!MORE.rows.b && MORE.rows.c);
  quiet();

  // 改名不带编号，也不取整体状态。
  p = markChat("b", {title:"新名字"});
  assert.ok(!("have" in calls[0].body));
  calls.shift().resolve({id:"b", title:"新名字"}); await p;
  quiet();

  // 调整置顶顺序：就地换排序号。
  p = moveChat("p", 1);
  calls.shift().resolve({}); await Promise.resolve(); await Promise.resolve();
  calls.shift().resolve({}); await p;
  assert.deepEqual([rowOf("p").pin, rowOf("q").pin], [-3, -5]);
  quiet();

  // 任务面板批量标完成：每台电脑对一次首页。
  p = finishOpen(["p", "q"]);
  assert.deepEqual(calls.map(c => c.path), ["/api/chat/mark", "/api/chat/mark"]);
  assert.ok(!calls.some(c => "have" in c.body));
  calls.splice(0).forEach(c => c.resolve({}));
  await new Promise(r => setImmediate(r));
  assert.equal(calls.length, 1);
  assert.ok(calls[0].path.startsWith("/api/chats?head=1&have=") && calls[0].machine === "m");
  assert.deepEqual(JSON.parse(decodeURIComponent(calls[0].path.split("have=")[1])), ["p","q","b"]);
  calls.shift().resolve({enter:[], leave:["p","q"], more:{older:3, archived:3, next:"cur3"}});
  await p;
  assert.equal(ids(), "b,far");
  assert.equal(S.machine_info.m.chat_more.archived, 3);
  quiet();

  // 对面是旧版本（响应里没有首页变化）：照旧整份取一次。
  p = markChat("b", {pin:true});
  calls.shift().resolve({id:"b", pin:-9}); await p;
  assert.equal(timers.size, 1);
  timers.clear();
  p = finishOpen(["b"]);
  calls.shift().resolve({});
  await new Promise(r => setImmediate(r));
  calls.shift().resolve({rows:[], next:null});                       // 旧版本把它当成普通分页
  await p;
  assert.equal(timers.size, 1);
  console.log("done");
})().catch(e => { console.error(e); process.exitCode=1; });
"""
        run = subprocess.run(["node", "-e", code + script], capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.strip(), "done")
