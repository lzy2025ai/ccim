"""个人空间的消息列表（#898 第二轮）：各台电脑谁先到先画谁的，先用上次存的，刚打开只取一遍。用 node 跑网页里的函数。"""
import subprocess
import unittest
from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")

SCRIPT = r"""
const assert = require("node:assert/strict");
let S={me:"a"}, detail=null, current={im:true,id:null}, owner="我", draws=[], calls=[], online=["a","b"];
const IM_WAIT=10000, strictSeen=()=>false, imFile="@transfer", viewing=()=>false, imNavCount=()=>{}, snapSoon=()=>{}, imAvatarOwner=()=>owner;
const chatMachines=()=>online.map(id=>({id}));
const readChatRows=f=>f();
const api0=(path,_,m)=>new Promise((ok,no)=>calls.push({m,ok:(...ids)=>ok({space_chat:true,rows:ids.map(id=>({id}))}),old:()=>ok({rows:[{id:"x"}]}),no}));
const imList=()=>draws.push(IM.rows.map(c=>c.id).sort().join());
const tick=()=>new Promise(r=>setTimeout(r));
const ids=()=>IM.rows.map(c=>c.id).sort().join();
(async()=>{
  // 刚打开：先取一次，进页面时不重取；快的先画，慢的后到
  imReset(); const p=imLoad();
  assert.equal(imEnter(),p); assert.equal(calls.length,2);
  calls[0].ok("a1"); await tick();
  assert.equal(draws.at(-1),"a1"); assert.equal(IM.loading,true); assert.equal(IM.settled,false);
  calls[1].ok("b1"); await p;
  assert.equal(ids(),"a1,b1"); assert.equal(IM.loading,false); assert.equal(IM.settled,true);
  // 内容没变的那台不重画
  calls=[]; draws=[]; let q=imLoad(); calls[0].ok("a1"); await tick(); assert.equal(draws.length,0);
  // 一台失败：标出来，它原来的内容还在，别的照常更新
  calls[1].no(new Error("x")); await q;
  assert.equal(IM.failed,true); assert.equal(ids(),"a1,b1"); assert.equal(IM.ready.has("b"),true);
  // 改动之后又取一次：先前那次晚到的不盖掉新的
  calls=[]; const o=imLoad(), n=imLoad(); assert.equal(calls.length,4);
  calls[2].ok("a2"); calls[3].ok("b2"); await n;
  calls[0].ok("a1"); calls[1].ok("b1"); await o; assert.equal(ids(),"a2,b2"); assert.equal(IM.loading,false);
  // 离线的去掉；旧版本的电脑不导入
  const snap=JSON.parse(JSON.stringify(imSnap()));
  online=["a"]; calls=[]; q=imLoad(); assert.equal(ids(),"a2"); calls[0].old(); await q;
  assert.equal(ids(),""); assert.equal(IM.ready.size,0);
  // 等的时候有一台离线了，又取了一次：那台晚到的不再放回来
  online=["a","b"]; IM.ready=new Set(); calls=[]; const late=imLoad(); online=["a"]; q=imLoad();
  calls[2].ok("a3"); await q; calls[0].ok("a1"); calls[1].ok("b1"); await late; assert.equal(ids(),"a3");
  // 重新打开：先用上次存的，不是这个人的不用；没到之前再存，存的还是上次那份
  online=["a","b"]; IM.settled=false; IM.cache=snap; assert.equal(imSnap(),snap);
  imReset(); assert.equal(ids(),"a2,b2"); assert.equal(IM.settled,true); assert.equal(IM.ready.size,2);
  IM.cache=snap; owner="别人"; imReset(); assert.equal(ids(),""); assert.equal(IM.settled,false);
  // 换了人：上一个人的晚到了不用
  calls=[]; q=imLoad(); owner="我"; imReset(); calls[0].ok("a9"); calls[1].ok("b9"); await q; assert.equal(ids(),"");
})().catch(e=>{console.error(e);process.exit(1)});
"""


class MessageListLoad(unittest.TestCase):
    def test_load(self):
        state = HTML[HTML.index("const IM = {"):].split("\n", 1)[0]
        code = HTML[HTML.index("function imLoad(){"):HTML.index("let imSoonT=0;")]
        subprocess.run(["node", "-"], input=state + "\n" + code + SCRIPT, text=True, check=True)


if __name__ == "__main__":
    unittest.main()
