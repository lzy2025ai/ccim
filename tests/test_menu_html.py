"""弹出菜单的操作项（#886）：空项跳过、危险操作挪到最后并加分隔线。"""
from pathlib import Path
import json
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class MenuHtmlTests(unittest.TestCase):
    def run_js(self, script):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        i = html.index("const ICON = {")
        j = html.index("\n}", html.index("function menuHtml")) + 2
        r = subprocess.run(["node", "-e", html[i:j] + script], capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_order_and_separator(self):
        out = self.run_js(r"""
const h = menuHtml([["trash","删除","del()","danger"], false, ["edit","编辑","edit()"], "", ["pin","置顶","pin()"]]);
const labels = [...h.matchAll(/<span class="ml">([^<]*)<\/span>/g)].map(m => m[1]);
console.log(JSON.stringify({labels, hr: h.split("<hr>").length - 1, hrAt: h.indexOf("<hr>") > h.indexOf("置顶"),
  icon: h.includes(ICON.edit), call: h.includes('onclick="closePop();edit()"'), danger: h.includes('class="danger"')}));
""")
        self.assertEqual(out["labels"], ["编辑", "置顶", "删除"])
        self.assertEqual(out["hr"], 1)
        self.assertTrue(out["hrAt"] and out["icon"] and out["call"] and out["danger"])

    def test_no_separator_without_both_kinds(self):
        out = self.run_js(r"""
console.log(JSON.stringify([menuHtml([["edit","编辑","a()"]]), menuHtml([["trash","删除","b()","danger"]]), menuHtml(["<svg/>" && ["<svg></svg>","原样图标","c()"]])]));
""")
        self.assertNotIn("<hr>", out[0])
        self.assertNotIn("<hr>", out[1])
        self.assertIn('<span class="mic"><svg></svg></span>', out[2])


if __name__ == "__main__":
    unittest.main()
