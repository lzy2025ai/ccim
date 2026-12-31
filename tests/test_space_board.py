"""个人空间里的聊天不进任务面板，指向它们的链接都打开个人空间（#1085）。"""
from pathlib import Path
import shutil
import subprocess
import unittest

HTML = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")


def cut(start, end):
    i = HTML.index(start)
    return HTML[i:HTML.index(end, i)]


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class SpaceBoardTests(unittest.TestCase):
    def test_board_and_links(self):
        code = "\n".join([
            cut("const imUrl =", "\n", ) + "\n" + cut("const inSpace =", "\n"),
            cut("const joinedOf =", "\n"),
            cut("const onBoard =", "\n"),
            cut("function boardHref(c)", "\n"),
        ])
        script = r"""
const assert = require("node:assert/strict");
const imHome = "#/space/", isTop = c => !c.mention_of, opc = () => false, opcM = () => false;
const single = {id: "w-1", agent: "a1", space_chat: true};
const group = {id: "w-2", agent: "a1", space_chat: true, members: ["a2"], space_icon: 0};
const plain = {id: "w-3", agent: "a1"};
const invited = {id: "w-4", agent: "a1", space_chat: true, people_role: "in"};
const temp = {id: "w-5", space_chat: true, temp: {}};
for (const c of [single, group]) {
  assert.equal(onBoard(c), false);
  assert.equal(boardHref(c), "#/space/chat/" + c.id);
}
assert.equal(onBoard(plain), true);
assert.equal(boardHref(plain), "#/agents/a1/w-3");
assert.equal(onBoard(invited), true);                    // 别人拉进来的群不在个人空间里
assert.equal(boardHref(invited), "#/agents/a1/w-4");
assert.equal(boardHref(temp), "#/chats/w-5");
assert.equal(onBoard({id: "m-1", mention_of: "w-2", direct: true}), true);
"""
        subprocess.run(["node", "-"], input=code + script, text=True, check=True)

    def test_agents_route_goes_to_space(self):
        line = next(l for l in HTML.splitlines() if "location.replace(imUrl(id))" in l and "inSpace(detail)" in l)
        self.assertIn('current.view === "agents"', line)


if __name__ == "__main__":
    unittest.main()
