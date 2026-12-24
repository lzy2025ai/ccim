"""Skill 详情页查市场收录（#931）：从公开仓库装的直接查，自己写的点了才查；查过的重画时接着显示。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class MarketUITests(unittest.TestCase):
    def test_own_skill_asks_only_on_click(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        i = html.index("const MK_ASKED = new Set();")
        code = html[i:html.index("function marketsMenu(e){", i)]
        script = r"""
const assert = require("node:assert/strict");
const el = {innerHTML: ""}, asked = [];
const $ = s => s === "#sk-mk" ? el : null, q = s => JSON.stringify(s), esc = s => s, ICON = {link: ""};
const skApi = async path => { asked.push(path); return {markets: [{name: "skills.sh", hit: null, search: "https://skills.sh"}]}; };
""" + code + r"""
(async () => {
  skMarket("我的周报", null);                         // 自己写的：只给按钮，不发请求
  assert.deepEqual(asked, []);
  assert.match(el.innerHTML, /^<button class="mk" onclick="loadMarket\(/);
  assert.match(el.innerHTML, /查市场收录/);
  await loadMarket("我的周报");                        // 点了
  assert.equal(asked.length, 1);
  assert.match(el.innerHTML, /没收录/);
  el.innerHTML = "";
  skMarket("我的周报", null);                         // 页面重画：查过的接着显示
  await new Promise(r => setImmediate(r));
  assert.equal(asked.length, 2);
  skMarket("别人的", "someone/skills");               // 从公开仓库装的：直接查
  await new Promise(r => setImmediate(r));
  assert.equal(asked.length, 3);
  assert.match(asked[2], /repo=someone%2Fskills/);
  console.log("done");
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
        run = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.strip(), "done")


if __name__ == "__main__":
    unittest.main()
