"""登录框写明是哪台电脑、群聊里成员的「重新登录」去成员那台（#734）。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class LoginUITests(unittest.TestCase):
    def test_login_machine(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")

        def block(start, end):
            i = html.index(start)
            return html[i:html.index(end, i)]

        source = block("function linkMachine(", "let LOGIN = null;") + block("function loginFar(", "async function lgCopy(")
        script = r"""
const assert = require("node:assert/strict");
const S={me:"pro"}, names={pro:"Pro",air:"Air"}, ICON={}, esc=String, q=JSON.stringify;
const isRemote=m=>m!==S.me, machineOf=m=>({name:names[m]}), machineOfChat=c=>c.machine, basesInfo=()=>null;
const loginRetryText=()=>"", toast=()=>{}; let phone=false; const narrow=()=>phone;
let detail={machine:"pro"}, LOGIN=null;
const box={innerHTML:""}, ok={};
const $=s=>s==="#lg-body"?box:s==="#lg-ok"?ok:box.innerHTML.includes(`id="${s.slice(1)}"`)?{}:null;
const link=mid=>({closest:()=>mid===undefined?null:{dataset:{fpmid:mid}}});
assert.equal(linkMachine(link("air")),"air");       // 群聊在 Pro，成员在 Air
assert.equal(linkMachine(link("")),"pro");
assert.equal(linkMachine(link()),"pro");
const r={state:"waiting",paste:true,url:"https://example.com/",can_open:true,opened:null};
const draw=(mid,v)=>{ LOGIN={machine:mid}; box.innerHTML=""; acpLoginDraw({...r,...v}); return box.innerHTML; };
let h=draw("air");
assert.match(h,/btn primary" onclick="loginOpenFar\(\)">在「Air」上打开/); assert.match(h,/在这里打开/); assert.match(h,/lg-code/);
h=draw("pro"); assert.match(h,/打开登录页<\/a>/); assert.doesNotMatch(h,/loginOpenFar/);
h=draw("air",{can_open:undefined}); assert.doesNotMatch(h,/loginOpenFar/);   // 那台版本旧
phone=true; h=draw("air"); assert.match(h,/btn primary" href=/); phone=false;
h=draw("air",{opened:"auto"}); assert.match(h,/自动完成/); assert.doesNotMatch(h,/lg-code/);
LOGIN.here=true; acpLoginDraw({...r,opened:"auto"}); assert.match(box.innerHTML,/lg-code/);   // 改在这里打开：回到贴码
h=draw("air",{opened:"paste"}); assert.match(h,/lg-code/);
"""
        subprocess.run(["node", "-e", source + script], check=True, timeout=10)


if __name__ == "__main__":
    unittest.main()
