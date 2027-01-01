"""总台的任务顺序、按钮和进度就地更新，直接运行 web.html 中的函数。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class DeskUITests(unittest.TestCase):
    def test_task_list(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")

        def block(start, end):
            i = html.index(start)
            return html[i:html.index(end, i)]

        code = (block("const esc = s =>", "// 多台电脑：") +
                block("function deskEvent(", "// 列表只在内容变化") +
                block("function deskSideHtml()", "setInterval("))
        script = """
const assert = require("node:assert/strict");
const current = {view:"board",id:"desk"}, ICON = {clock:"clock", check:"check", chev:"chev"};
const agentOf = () => ({name:"测试"}), agentFor = agentOf, agName = a => esc(a.name), seal = () => "";
const task = (chat, action) => ({chat, title:chat, action, line:"状态", agent:"a", start:1234});
const panel = {waiting:[task("approve","approve"), task("review","review"), task("<error>","inspect")],
               working:[task("busy")], done:[]};
const DESK = {id:"d",panel};
let s = deskSideHtml();
assert(s.indexOf("去审批") < s.indexOf("去验收"));
assert(s.indexOf("去验收") < s.indexOf("进行中"));
assert(s.includes("&lt;error&gt;") && !s.includes("<error>"));
assert(!s.includes("今天完成"));
panel.waiting = [];
panel.done = Array.from({length:6}, (_,i) => task("result" + i));
s = deskSideHtml();
assert(!s.includes("等你处理") && !s.includes("result5") && s.includes("再看 1 件"));
DESK.more = true;
assert(deskSideHtml().includes("result5"));
const step = {}, CSS = {escape:s=>s}, $ = () => ({querySelector: () => step});
deskEvent({type:"progress",chat:"busy",state:"working",steps:["开始","检查中"]});
assert.equal(step.textContent,"检查中");
assert.equal(DESK.html,deskSideHtml());
"""
        subprocess.run(["node", "-e", code + script], check=True)
