"""AI 员工总览（#962）：几台电脑的员工排成一个连续的列表，不在当前这台上的标出电脑名。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class RosterFlatTests(unittest.TestCase):
    def test_flat(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text()
        self.assertNotIn("groupTitle", html)
        cut = lambda a, b: html[html.index(a):html.index(b, html.index(a))]
        code = cut("function rosterAway(", "function rosterDrawer(") + cut("function rosterFilter(", "function renderAgentCards(")
        subprocess.run(["node", "-e", """
const assert = require("node:assert/strict");
const box = {}, tabs = {};
const $ = s => s.endsWith(".rtabs") ? tabs : box;
const S = {me: "m1", agents: [
  {id: "a", name: "甲", machine: "m1", last_active: "2026-01-01 10:00"},
  {id: "b", name: "乙", machine: "m2", last_active: "2026-01-02 10:00"},
  {id: "c", name: "丙", machine: "m2", last_active: "2026-01-01 09:00", pinned: true},
  {id: "d", name: "丁", last_active: "2026-01-03 10:00"}]};
const ms = [{id: "m1", name: "这台"}, {id: "m2", name: "书房<电脑>"}];
const rosterMachines = () => ms, machineOf = id => ms.find(m => m.id === id), projAgents = () => S.agents;
const current = {}, roster = {text: "", tab: 0, sort: "last", base: ""};
let machineTab = "all";
const rosterStatus = () => 0, rosterChannels = () => "", rosterState = () => "", rosterWhen = () => "", rosterMore = () => "";
const esc = s => String(s).replace(/</g, "&lt;").replace(/>/g, "&gt;"), q = JSON.stringify, ri = () => "", seal = () => "", baseTag = () => "", tilde = d => d;
""" + code + """
const ids = () => [...box.innerHTML.matchAll(/data-aid="(\\w+)"/g)].map(m => m[1]).join("");
const away = id => box.innerHTML.split(`data-aid="${id}"`)[1].split("</article>")[0].includes("书房&lt;电脑&gt; · 自己的工作区");
rosterFilter();
assert.equal(ids(), "cdba");                                  // 置顶在前，其余跨电脑按最近活跃
assert.equal(box.innerHTML.split('class="rgrid"').length, 2);  // 只有一个网格
assert.deepEqual(["a", "b", "c", "d"].map(away), [false, true, true, false]);
machineTab = "m2"; rosterFilter();
assert.equal(ids(), "cb");
assert(!away("b"));                                           // 已经筛到这一台，不用再标
roster.text = "没有这个人"; rosterFilter();
assert(box.innerHTML.includes("没有符合条件的员工"));
"""], check=True)


if __name__ == "__main__":
    unittest.main()
