"""对话里提到的 Agent 的名字（#1135）：写记录时记下来；网页名单没到齐时不写「已删除」。"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from ccim.platform import Logs


class LogNamesTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.logs, self.names = Logs(d.name), {"a1": "甲", "a2": "乙"}
        self.logs.namer = self.names.get

    def test_names_kept_after_delete(self):
        self.logs.append("c", {"type": "user", "id": "u1", "text": "看看", "to": ["a1", "没有"], "at_out": ["a2"]})
        self.logs.append("c", {"type": "work", "id": "k1", "agent": "a1", "state": "working"})
        self.logs.append("c", {"type": "mention", "id": "u1:a1", "agent": "a1", "state": "queued"})
        self.names.clear()                    # 删掉了：之后的更新不把记着的名字冲掉
        self.logs.append("c", {"type": "work", "id": "k1", "agent": "a1", "state": "done"})
        self.logs.append("c", {"type": "mention", "id": "u1:a1", "state": "done", "text": "好"})
        user, work, mention = self.logs.read("c")
        self.assertEqual(user["names"], {"a1": "甲", "a2": "乙"})
        self.assertEqual((work["state"], work["agent_name"]), ("done", "甲"))
        self.assertEqual((mention["state"], mention["agent_name"]), ("done", "甲"))

    def test_others_untouched(self):
        rec = self.logs.append("c", {"type": "user", "id": "u1", "text": "你好", "at": 1})
        self.assertEqual(rec, {"type": "user", "id": "u1", "text": "你好", "at": 1})
        self.assertNotIn("agent_name", self.logs.append("c", {"type": "answer", "text": "好", "agent": "a1"}))
        self.logs.namer = None
        self.assertNotIn("agent_name", self.logs.append("c", {"type": "work", "id": "k", "agent": "a1"}))


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class PageNamesTests(unittest.TestCase):
    def test_page(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")

        def cut(a, b):
            i = html.index(a)
            return html[i:html.index(b, i)]
        script = r"""
const assert = require("node:assert/strict");
let S = {agents: []}, STALE = null, detail = {}, guest = false;
const ICON = {x: ""}, esc = s => String(s), mainRecipient = () => ({}), seal = () => "", chatIcon = () => "", mmName = () => "", mmAvatar = () => "";
const notCreator = () => guest;
""" + cut("const agentOf = id", "\n") + "\n" + cut("const agentsReady", "\nconst agName") + "\n" + cut("const agName", "\n") + "\n" \
            + cut("function atChip(", "\nfunction stateLabel") + "\n" + cut("async function appInfo()", "\nasync function appBoot") + r"""
const chip = was => atChip("a1", null, null, true, was);
assert.match(chip(), /nm-wait/);                       // 名单没到、没记名字：占位
assert.match(chip("甲"), /@甲</);                      // 记了名字：直接写
S = {me: "mac", agents: []}; STALE = {};
assert.match(chip(), /nm-wait/);                       // 画的是上次存的名单，也不算到齐
STALE = null;
assert.match(chip(), /@已删除的 Agent</);
assert.match(chip("甲"), /@甲（已删除）</);
guest = true; assert.match(chip("甲"), /@甲</); guest = false;   // 别人的 Agent 不在自己的名单里
S.agents = [{id: "a1", name: "新名字"}];
assert.match(chip("甲"), /新名字</);                   // 还在：用现在的名字

// 名单没取到：隔一会儿再取，取到了、整体状态先到了就不再取
let APP = {}, booted = true, asked = 0, drawn = 0, reply, timers = [];
const setTimeout = (f, ms) => timers.push([f, ms]), clearTimeout = () => { timers = []; };
const appCfg = () => ({app: "x"}), drawThread = () => drawn++, drawComposerState = () => {}, appBarDraw = () => {}, appWhoDraw = () => {}, document = {querySelector: () => null};
const api0 = async () => { asked++; if (!reply) throw new Error("断了"); return reply; };
const tick = async () => { const [f] = timers.shift(); f(); await new Promise(r => setImmediate(r)); };
(async () => {
  S = {agents: []}; await appInfo(); appInfoLate();
  assert.deepEqual([asked, timers.map(t => t[1])], [1, [2000]]);
  reply = {}; await tick();                            // 回来的是空的：也算没取到
  assert.deepEqual([asked, timers.map(t => t[1]), S.agents.length], [2, [4000], 0]);
  reply = {agents: [{id: "a1", name: "甲"}]}; await tick();
  assert.deepEqual([asked, timers.length, S.agents[0].name, drawn > 0], [3, 0, "甲", true]);
  APP = {}; S = {agents: []}; reply = null; await appInfo(); appInfoLate(); S = {me: "mac", agents: []}; await tick();
  assert.deepEqual([asked, timers.length], [4, 0]);
})().catch(e => { process.stderr.write(String(e.stack)); process.exit(1); });
"""
        p = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr[-2500:])


if __name__ == "__main__":
    unittest.main()
