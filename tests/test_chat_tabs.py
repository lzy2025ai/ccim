"""网页对话列表的状态、搜索和完成时间分组。"""
import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class ChatTabTests(unittest.TestCase):
    def test_filter_and_recover(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        code = html[html.index("let chatTab ="):html.index("function chatMotion(")]
        script = r"""
const assert = require("node:assert/strict");
const ICON = {check:"",clock:""}, S = {global:{archive_days:"never"}}, MORE = {archLoaded:false};
const working = c => c.busy, bgRun = c => !!c.bg, esc = String, ymd = d => d.toISOString().slice(0,10);
const dayAdd = () => "yesterday", hasMore = () => false, chatMachines = () => [{id:"m"}];
const chatItem = c => "[" + c.id + "]", chatSections = rs => rs.map(chatItem).join("");
let chatTag = "", TAGV = null, listScroll, loaded = [], rendered = 0;
const loadPage = k => loaded.push(k), renderChatList = () => rendered++;
const rows = [{id:"idle"},{id:"a",busy:true},{id:"b",bg:true},{id:"ask",attention:"ask",busy:true},
              {id:"reply",attention:"done"},{id:"err",attention:"err"},
              {id:"old",archived:true,archived_at:1234,attention:"done"},
              {id:"latest",archived:true,archived_at:Date.now()/1000,busy:true}];
const tabs = chatTabs(rows);
assert.ok(tabs.includes("进行中 2") && tabs.includes("待确认 3"));
assert.equal(chatTabBody(rows,""), "[idle][a][b][ask][reply][err]");
chooseChatTab("work");
assert.ok(chatTabBody(rows,"").includes("[a][b]"));
chooseChatTab("wait");
assert.ok(chatTabBody(rows,"").includes("[ask][reply][err]"));
chooseChatTab("done");
assert.deepEqual(loaded,["arch"]);
const done = chatTabBody(rows,"");
assert.ok(done.includes("不自动清理") && done.includes("今天完成"));
assert.ok(done.indexOf("[latest]") >= 0 && done.indexOf("[latest]") < done.indexOf("[old]"));
assert.ok(!done.includes("[a]"));
MORE.archError = true;
assert.ok(chatTabBody([],"").includes("重试"));
chooseChatTab("now");
assert.ok(chatTabBody(rows,"查询").includes("查看匹配的已完成对话"));
assert.ok(!chatTabBody(rows,"查询").includes("[latest]"));
chatTag = "工作";
assert.ok(!chatTabBody(rows,"").includes("[old]"));
"""
        run = subprocess.run(["node", "-e", code + script], capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_recent_directories_follow_machine(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        code = html[html.index("async function newRecent("):html.index("function renderNewChat(")]
        script = r"""
const assert = require("node:assert/strict");
const draft = {machine:"a"}, sharedM = m => m === "guest", ICON = {clock:"",folder:"",chev:""};
const esc = s => s.replaceAll("<","&lt;"), q = esc;
const calls = [], el = {isConnected:true, innerHTML:""};
const api0 = async (path, _, machine) => {
  calls.push([path,machine]);
  if (machine === "offline") throw Error("offline");
  return {folders:["one","two","<three>","four"].map(name => ({name,path:"/demo/"+name}))};
};
(async () => {
  await newRecent(el, "guest");
  assert.deepEqual(calls, []);
  const stale = newRecent(el, "a");
  draft.machine = "b";
  await stale;
  assert.equal(el.innerHTML, "");
  await newRecent(el, "b");
  assert.deepEqual(calls.at(-1), ["/api/recent","b"]);
  assert.equal(el.innerHTML.split("<button ").length-1, 3);
  assert.ok(el.innerHTML.includes("&lt;three>") && !el.innerHTML.includes("<three>"));
  el.innerHTML = "";
  el.isConnected = false;
  await newRecent(el, "b");
  assert.equal(el.innerHTML, "");
  el.isConnected = true;
  draft.machine = "offline";
  await newRecent(el, "offline");
  assert.equal(el.innerHTML, "");
})().catch(e => {console.error(e); process.exitCode=1});
"""
        run = subprocess.run(["node", "-e", code + script], capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr)
