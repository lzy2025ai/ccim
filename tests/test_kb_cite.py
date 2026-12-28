"""出处角标（#986）：路径校验带上在哪个知识库里；页面上行号、哪些算角标、边写边显示时末尾先不画、复制不带路径、open_file 的 line。"""
import os
import shutil
import subprocess
import unittest
from pathlib import Path

from tests import test_kb_dir


class KbPathTests(test_kb_dir.KbDirTests):
    test_mount_update_remove = test_rejects = test_note_and_send = None

    def test_paths_kb(self):
        pf, c = self.pf, self.chat()
        inner = os.path.join(self.wiki, "专题 (一)")
        os.makedirs(inner)
        for p in (os.path.join(self.wiki, "a b.md"), os.path.join(inner, "🌱 想法.md"), os.path.join(self.vault, "外.md")):
            Path(p).write_text("x", encoding="utf-8")
        kb = "001-llmwiki/wiki/公众号"
        ask = [f"{kb}/a b.md", f"{kb}/专题 (一)/🌱 想法.md", os.path.join(self.wiki, "a b.md"), "外.md", f"{kb}/没有.md", f"{kb}/专题 (一)"]
        self.assertTrue(all("kb" not in v for v in pf.ws_paths(c, ask)["paths"].values()))      # 没挂：和以前一样
        pf.set_kb_dir(c, kb, "公众号", 2, "")
        got = pf.ws_paths(c, ask)["paths"]
        self.assertEqual([got[p].get("kb") if p in got else "没有" for p in ask],
                         [{"label": "公众号", "path": "a b.md"}, {"label": "公众号", "path": "专题 (一)/🌱 想法.md"},
                          {"label": "公众号", "path": "a b.md"}, None, "没有", None])
        pf.set_kb_dir(c, kb + "/专题 (一)", "专题", 1, "")                                       # 套着的算里面那个
        self.assertEqual(pf.ws_paths(c, ask)["paths"][ask[1]]["kb"], {"label": "专题", "path": "🌱 想法.md"})


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class CitePageTests(unittest.TestCase):
    def test_page(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")

        def block(start, end):
            i = html.index(start)
            return html[i:html.index(end, i)]

        code = "\n".join([block("const unesc =", "const FP = new Map()"), block("async function fpOpen(", "  if (DOC && DOC.dirty") + "}", block("function appSay(", "function appFrom("),
                          block("const SUP =", "function citeJoin("), block("const CITE_TAIL =", 'document.addEventListener("copy"'), block("const GREF =", "const REPO ="),
                          block("function mdPath(", "// ---- 弹出菜单")])
        script = r"""
const assert = require("node:assert/strict");
const esc = s => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
const ICON = {copy: ""}, EMBED_APP = true, said = [], asked = [], ctxMachine = "m";
let detail = {id: "c", kb_dirs: [{path: "库"}]};
const APP = {origin: null}, parent = {postMessage: m => said.push(m)}, fpAsk = (c, ps) => asked.push(...ps);
""" + code + r"""
const fp = s => [...md(s).matchAll(/data-fp="([^"]*)"(?: data-ln="(\d+)")?>(.*?)<\/(?:span|code)>/g)].map(m => [unesc(m[1]), m[2], m[3]]);
assert.deepEqual(fp("说 [备忘](<库/专题/2026-02-25 专题 (一) & 'x' 🌱.md:31>)"), [["库/专题/2026-02-25 专题 (一) & 'x' 🌱.md", "31", "备忘"]]);
assert.deepEqual(fp("[甲](<库/甲.md>) [乙](库/乙.md:7:2) `a.py:12` `b.py` [丙](<库/丙.md:0>)"),
  [["库/甲.md", undefined, "甲"], ["库/乙.md", "7", "乙"], ["a.py", "12", "a.py:12"], ["b.py", undefined, "b.py"], ["库/丙.md", undefined, "丙"]]);
assert.equal(fp("[网址](https://x.com/a.md:3)").length, 0);

fpOpen({path: "/v/库/甲.md", dir: false}, {}, 31); fpOpen({path: "/v/库/甲.md"}, {}, 0); fpOpen({path: "/v/库/甲.md"}, {});
const of = {ccim: 1, type: "open_file", path: "/v/库/甲.md", dir: false};
assert.deepEqual(said, [{...of, line: 31}, of, of]);
assert.ok(!("line" in said[1]) && !("line" in said[2]));

// 一个字一个字地来：露出来的只有正文，写完的一串到下一行才出现
const run = "[甲](<库/甲 (1).md:3>) [乙](<库/乙.md>)", all = `有两处 ${run}\n下一段`;
for (let i = 1; i <= all.length; i++) {
  const t = citeLive(all.slice(0, i));
  assert.ok(t === all.slice(0, i) ? i <= 4 || i > 4 + run.length : t === "有两处", JSON.stringify([i, t]));
}
assert.deepEqual([...new Set(asked)], ["库/甲 (1).md", "库/乙.md"]);
assert.equal(citeLive("看 [官网](https://x.com)"), "看 [官网](https://x.com)");
detail = {id: "c", kb_dirs: []}; assert.equal(citeLive("说 [甲](<库"), "说 [甲](<库");       // 没挂：照旧
detail = null; assert.equal(citeLive("说 [甲"), "说 [甲");

const box = {querySelectorAll: () => [{_cite: {raw: "库/甲.md"}}, {_cite: {raw: "库/乙 (2).md"}}, {_cite: {raw: "库/丙.md"}}, {}]};
assert.equal(citePlain("有[¹](<库/甲.md:3>)[2](<库/乙 (2).md>)，[别的](<外/别的.md:1>) `[¹](<库/甲.md>)`\n```\n[¹](<库/甲.md>)\n```\n- ³ [丙](库/丙.md)", box),
  "有¹2，[别的](<外/别的.md:1>) `[¹](<库/甲.md>)`\n```\n[¹](<库/甲.md>)\n```\n- ³ 丙");
for (const [t, n] of [["¹", "1"], ["¹⁰", "10"], [" 3 ", "3"], ["⁰", "0"], ["12", "12"], ["1234", ""], ["笔记", ""], ["1a", ""], ["[1]", ""], ["", ""]]) assert.equal(citeNum(t), n, t);
"""
        r = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])


if __name__ == "__main__":
    unittest.main()
