"""电脑列表的升级按钮按这台电脑自己的升级来源判断（#1001）：从 GitHub 装的不拿总控的版本比，总控落后时不把降级显示成升级。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class UpgradeTargetTests(unittest.TestCase):
    def test_button(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")

        def block(start, end):
            i = html.index(start)
            return html[i:html.index(end, i)]

        code = "\n".join([block("function verOf(m)", "function verLine("), block("function latestOf(){", "function upgradeBox("),
                          block("function upgradeBox(m){", "async function upgradeMachine("), block("function oldMachines(){", "function devCount(")])
        script = r"""
const assert = require("node:assert/strict");
const esc = x => x, q = x => JSON.stringify(x);
let S;
""" + code + r"""
const gh = "git+https://github.com/o/ccim";
const box = id => upgradeBox(S.machines.find(m => m.id === id));
const old = () => oldMachines().map(m => m.id);
// 总控部署没成功、停在旧版本；从 GitHub 装的电脑已经是 GitHub 上最新的
S = {hub: {commit: "aaa1111"}, machines: [{id: "air", online: true}, {id: "vm", online: true}], machine_info: {
  air: {ccim: {kind: "release", commit: "bbb2222", url: gh, latest: {commit: "bbb2222"}, can_upgrade: true,
               job: {state: "done", note: "已经是最新版", at: Date.now() / 1000}}},
  vm: {ccim: {kind: "release", commit: "aaa1111", url: "hub", latest: {commit: "aaa1111"}, can_upgrade: true}}}};
assert.equal(box("air"), '<span class="upg ok">已经是最新版</span>');
assert.equal(box("vm"), '<span class="upg">已是最新</span>');
assert.equal(latestOf(), "bbb2222");
assert.deepEqual(old(), []);
// GitHub 上有新版本：按 GitHub 的版本给升级
S.machine_info.air.ccim.latest = {commit: "ccc3333"}; S.machine_info.air.ccim.job = {};
assert.match(box("air"), /升级到 ccc3333/);
assert.deepEqual(old(), ["air"]);
// 还没问到升级来源：GitHub 装的不猜，只给检查更新；总控装的按总控的版本
delete S.machine_info.air.ccim.latest; delete S.machine_info.vm.ccim.latest; S.hub.commit = "ddd4444";
assert.match(box("air"), />检查更新</);
assert.doesNotMatch(box("air"), /ddd4444/);
assert.match(box("vm"), /升级到 ddd4444/);
assert.deepEqual(old(), ["vm"]);
// 不在服务器上打开：总控的版本从电脑列表里的总控取
S = {machines: [{id: "hub", hub: true, online: true}, {id: "vm", online: true}], machine_info: {
  hub: {ccim: {kind: "local", commit: "eee5555"}}, vm: {ccim: {kind: "release", commit: "aaa1111", url: "hub", can_upgrade: true}}}};
assert.match(box("vm"), /升级到 eee5555/);
console.log("ok");
"""
        r = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])
        self.assertEqual(r.stdout.strip(), "ok")


if __name__ == "__main__":
    unittest.main()
