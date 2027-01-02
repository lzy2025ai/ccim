"""员工表单的角色摘要、草稿和可选平台 Skill。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class AgentFormTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        cls.code = "const assert = require('node:assert/strict');\n" + "\n".join([
            html[html.index("const skForAgent ="):html.index("function skScopeMenu(")],
            html[html.index("function formSkills("):html.index("async function pickFormSkills(")],
            html[html.index("let agentTabDraft ="):html.index("function readAgentRole(")],
        ])

    def run_js(self, code):
        subprocess.run(["node", "-e", self.code + code], check=True, timeout=10)

    def test_skill_scope_and_disabled_count(self):
        self.run_js("""
const ICON = {chev:""}, esc = String;
const skillsCache = [{name:"common"}, {name:"stopped",disabled:true},
  {name:"limited",agents:["a"]}, {name:"other",agents:["b"]}];
let fd = {};
assert.match(skillRows(), /默认启用 1 项/);
fd = {id:"a",skills_off:["common","other"]};
assert.deepEqual(formSkills(fd.id).map(s=>s.name), ["common","limited"]);
assert.match(skillRows(), /已启用 1 项/);
assert.match(agentSkills(fd), /已启用 1 项.*limited/);
assert.doesNotMatch(agentSkills(fd), /common|other|stopped/);
assert.equal(formSkillGroup({name:"custom",desc:"整理视频"}),"内容与媒体");
assert.equal(formSkillGroup({name:"custom"}),"其他");
""")

    def test_role_and_tab_draft(self):
        self.run_js("""
const esc = String, renderAgent = () => {};
let agentTab = "edit", agentSk = null;
const fd = {id:"a",role:"长说明".repeat(250),name:"新名字",avatar:"01-navigator",skills_off:["example"]};
const $ = () => agentTab === "edit";
assert.equal(roleBrief({role:" "}), "");
assert.doesNotMatch(roleBrief({role:"短说明"}), /查看全文/);
assert.match(roleBrief(fd), /查看全文/);
assert.ok(!roleBrief(fd).includes(fd.role));
switchAgentTab("a","overview");
switchAgentTab("a","skills");
switchAgentTab("a","edit");
for (const field of Object.keys(fd)) assert.deepEqual(agentTabDraft[field],fd[field]);
""")
