"""菜单读取共用在途请求，切走后或状态变化后不接受过期结果。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class MenuUITests(unittest.TestCase):
    def test_inflight_reads(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")

        def block(start, end):
            i = html.index(start)
            return html[i:html.index(end, i)]

        source = (block("let markVersion =", "function loadState(")
                  + block("let agentRead =", "function backLink(")
                  + block("let boardStats =", "const REASON ="))
        script = r"""
const assert = require("node:assert/strict");
const pending=[], shown=[], S={me:"local",chats:[],machines:[]};
const api=()=>new Promise(resolve=>pending.push(resolve)), api0=api;
const narrow=()=>false, multi=()=>S.machines.length>1, remember=rows=>rows;
let current={view:"agents",id:"a"}, agentSide=null, sig=1, waitOrder="new", waitView="agent";
const agentSig=()=>sig, renderAgentSide=()=>shown.push(agentSide.a.name);
const renderBoard=()=>{}, tick=()=>new Promise(resolve=>setImmediate(resolve));
(async()=>{
  const first=fetchAgentSide("a");
  assert.equal(first,fetchAgentSide("a",true));
  assert.equal(pending.length,1);
  sig++;
  const second=fetchAgentSide("a");
  const [old,latest]=pending.splice(0);
  latest({name:"new"}); await second;
  old({name:"old"}); assert.equal((await first).a.name,"new");
  assert.deepEqual(shown,["new"]);
  const leaving=fetchAgentSide("a");
  current={view:"board"}; pending.shift()({name:"late"}); await leaving;
  assert.deepEqual(shown,["new"]);
  refreshBoardStats(); refreshBoardStats();
  assert.equal(pending.length,1);
  markVersion++; refreshBoardStats();
  const [before,after]=pending.splice(0);
  after({open:[]}); await tick();
  before({open:[{id:"stale"}]}); await tick();
  assert.deepEqual(boardStats.open,[]);
  assert.equal(boardRead,null);
  S.machines=[{id:"local",online:true},{id:"other",online:true}];
  boardStats=null; refreshBoardStats();
  const [local,remote]=pending.splice(0);
  local({open:[{id:"here"}]});
  await new Promise(resolve=>setTimeout(resolve,120));
  assert.equal(boardStats,null);
  assert.deepEqual(withOpen(),[{id:"here"}]);
  remote({open:[{id:"there"}]}); await tick();
  assert.deepEqual(withOpen(),[{id:"here"},{id:"there"}]);
})().catch(e=>{console.error(e);process.exitCode=1});
"""
        subprocess.run(["node", "-e", source + script], check=True, timeout=10)
