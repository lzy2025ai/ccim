"""应用里嵌的对话页先显示对话、不等整体状态（#1093）：什么时候能先显示，什么时候退回原来的顺序。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class AppEarlyTests(unittest.TestCase):
    def test_page(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        i = html.index("let appMaking = false;")
        code = html[i:html.index("// 应用给 Agent 提供的工具（#616）", i)]
        script = r"""
const assert = require("node:assert/strict");
const APP_WAIT = "加载中", history = {replaceState(){}}, input = {}, main = {innerHTML: ""};
const $ = q => q === "#main" ? main : detail ? input : null;
let S, APP, booted, detail, ctxMachine, EMBED_HASH, cfg, local, made, live, drawn, chats, during, breaks;
const appCfg = () => cfg, pageLocal = () => local, appOne = m => m, appAt = id => { APP.chat = id; }, appLive = () => live++;
const ownerOf = id => S.me && chats[id] ? "mac" : null, drawThread = () => drawn++, drawComposerState = () => drawn++, appInfoLate = () => drawn++;
const appCreate = async one => { made.push(one || null); chats["n" + made.length] = {id: "n" + made.length}; return "n" + made.length; };
const api0 = async p => { const c = chats[p.split("id=")[1]]; during && during(); if (!c) throw new Error("找不到"); return c; };
const route = () => { if (breaks) throw new Error("画不出来"); Promise.resolve().then(() => { detail = APP.got; APP.got = null; }); };
console.error = () => {};
""" + code + r"""
function reset(o = {}){
  S = {agents: [], chats: []}; APP = {first: null, info: {agents: [{id: "a1", name: "甲"}], models: {claude: []}}, asking: Promise.resolve(), ...o.APP};
  booted = false; detail = null; ctxMachine = null; cfg = {chat: "c1", machine: "", ...o.cfg}; local = o.local !== false;
  made = []; live = drawn = 0; chats = {c1: {id: "c1", agent: "a1", agent_name: "甲"}, c2: {id: "c2"}}; during = o.during; breaks = o.breaks; appMaking = false; main.innerHTML = "";
}
const state = () => { S = {me: "mac", agents: [], chats: []}; };
(async () => {
  reset(); assert.equal(await appEarly(), true);                       // 已有的对话：直接显示
  assert.deepEqual([detail.id, booted, APP.chat, live, S.agents[0].name], ["c1", true, "c1", 1, "甲"]);
  state(); appFull(); assert.deepEqual([ctxMachine, drawn], ["mac", 3]);   // 整体状态到了：补上几块，对话没有重新打开

  reset({APP: {info: null}}); await appEarly();                          // Agent 列表也没到：名字先用对话里带的
  assert.deepEqual(S.agents, [{id: "a1", name: "甲", seal: "甲", base: undefined}]);

  reset({APP: {first: {type: "open", chat: "c2"}}}); assert.equal(await appEarly(), true);   // 打开过程中应用要开别的：开它要的
  assert.deepEqual([detail.id, APP.first], ["c2", null]);
  reset({cfg: {chat: ""}}); assert.equal(await appEarly(), true); assert.deepEqual([made, detail.id], [[null], "n1"]);     // 新开的
  const one = {type: "new", base: "codex"};
  reset({APP: {first: one}}); await appEarly(); assert.deepEqual([made, APP.first], [[one], null]);

  // 退回原来的顺序：经服务器打开、对话在别的电脑上、取不到、没有底座信息
  for (const o of [{local: false}, {cfg: {machine: "m2"}}, {APP: {first: {type: "open", chat: "c2", machine: "m2"}}}, {cfg: {chat: "没有"}}, {cfg: {chat: ""}, APP: {info: null}}]) {
    reset(o); assert.equal(await appEarly(), false); assert.deepEqual([booted, detail, live, made], [false, null, 0, []]);
  }
  reset({during: state}); assert.equal(await appEarly(), false); assert.equal(booted, false);            // 整体状态先到了
  reset({during: () => { APP.first = one; }}); assert.equal(await appEarly(), false); assert.equal(APP.first, one);   // 半路又要开新的
  reset({cfg: {chat: ""}, during: state}); assert.equal(await appEarly(), true); assert.equal(made.length, 1);        // 已经建了：用它，不再建一个
  reset({breaks: true}); assert.equal(await appEarly(), false);        // 没画成：退回加载中
  assert.deepEqual([booted, APP.got, live, main.innerHTML], [false, null, 0, APP_WAIT]);
})().catch(e => { process.stderr.write(String(e.stack)); process.exit(1); });
"""
        p = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr[-2500:])


if __name__ == "__main__":
    unittest.main()
