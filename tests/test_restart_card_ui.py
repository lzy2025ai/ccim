"""对话上线卡的跳转、同批排序和重启状态。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class RestartCard(unittest.TestCase):
    def test_destinations_and_finish(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        js = html[html.index("const RW_DONE_MS"):html.index("async function rwRestart(")]
        subprocess.run(["node", "-e", """
const assert=require("node:assert/strict");
const detail={id:"here"}, EMBED=false, navigator={platform:"MacIntel"}, ICON={}, esc=String;
let TOUCH=false, finish, w={chats:["here"],phase:"line",more:1,labels:["#41","#43"],
    items:[{number:41,title:"other"},{number:43,title:"mine",chat:"here"}]};
const $=()=>null, setTimeout=f=>{finish=f}, devMachine=()=>1, machineOf=()=>1, verOf=()=>({restart_wait:w});
""" + js + r"""
rwTick();
const links=()=>[...rwHtml().matchAll(/ccim-pocket:\/\/dev\?number=(\d+)/g)].map(m=>m[1]);
assert.deepEqual(links(),["43","41"]);
assert.deepEqual(rwItems({labels:["撤回 #17"]},"here")[0].number,"17");
assert.ok(!rwItems({labels:["#7&x=1"]},"here")[0].number);
assert.doesNotMatch(rwHtml(),/立即重启/);
assert.match(rwHtml(),/同批 \+1/);
const batch=w;
w={...batch,labels:["#43"]};
assert.deepEqual(links(),["43"]); assert.doesNotMatch(rwHtml(),/同批/);
w=batch;
w={...w,phase:"queue",left:2}; rwTick();
assert.match(rwHtml(),/立即重启/);
TOUCH=true; assert.deepEqual(links(),[]); assert.ok(rwHtml().includes("#/settings/dev")); TOUCH=false;
w=null; rwTick(); assert.match(rwHtml(),/已生效/); assert.deepEqual(links(),["43","41"]);
finish(); assert.equal(rwHtml(),"");
"""], check=True, timeout=10)
