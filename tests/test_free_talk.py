"""个人空间群聊的自由讨论（#1102）：没 @ 谁的话交给每个员工，没话说的不出声；引用里不露出格式符号。"""
import asyncio
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from ccim import agents, board, registry
from ccim.mentions import FREE_NOTE, PASS, is_pass

HTML = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")


class PassTests(unittest.TestCase):
    def test_is_pass(self):
        for t in (PASS, f" {PASS}\n", "不用回", "[不用回]。"):
            self.assertTrue(is_pass(t), t)
        for t in ("", None, "不用回了，我来说两句", "好的"):
            self.assertFalse(is_pass(t), t)
        self.assertIn(PASS, FREE_NOTE)

    def test_summary_skips_pass(self):
        s = board._summarize([{"type": "user", "text": "hi", "at": 1},
                              {"type": "mention", "state": "done", "text": "", "pass": True, "done_at": 5}])
        self.assertEqual(s["answer_at"], 0)


class FreeTalkPlatformTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = os.path.realpath(self.tmp.name)
        for p in (patch.object(registry, "HOME", os.path.join(home, ".ccim")),
                  patch.object(registry, "REG", os.path.join(home, ".ccim", "registry.json")),
                  patch.dict(os.environ, {"HOME": home})):
            p.start()
            self.addCleanup(p.stop)
        from ccim import platform
        self.P = platform
        h = os.path.join(home, ".ccim", "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18979}
        pf = self.pf = platform.Platform(h, entry)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        pf.loop = asyncio.new_event_loop()
        threading.Thread(target=pf.loop.run_forever, daemon=True).start()
        self.addCleanup(pf.loop.call_soon_threadsafe, pf.loop.stop)
        self.boss = agents.create(name="群主")["id"]
        self.mate = agents.create(name="成员")["id"]

    def test_switch_and_route(self):
        from ccim import groups
        pf, P = self.pf, self.P
        g = pf.new_chat(agent=self.boss, space={"name": "群", "members": [self.mate], "icon": 0})
        a = pf.new_chat(agent=self.boss)
        with self.assertRaises(ValueError):
            groups.set_free(pf, a, True)
        self.assertFalse(pf.chat_view(g)["free_talk"])
        groups.set_free(pf, g, True)
        self.assertTrue(pf.chat_view(g)["free_talk"])
        seen = []

        async def fake(cid, text, to, files=(), **kw):
            seen.append((to, kw.get("call_main"), kw.get("free")))
            return {"id": "u-1", "rids": []}
        with patch.object(pf.mentions, "send", fake), patch.object(pf, "run", lambda c: asyncio.run_coroutine_threadsafe(c, pf.loop).result(5)):
            P.mention(pf, g, "大家怎么看", [self.boss, self.mate], [], free=True)
            P.mention(pf, g, "@成员 你看", [self.mate], [], free=True)          # @ 了人：照旧只问被 @ 的
            groups.set_free(pf, g, False)
            P.mention(pf, g, "大家怎么看", [self.boss, self.mate], [], free=True)   # 关了：网页带了也不算
        self.assertEqual(seen, [([self.mate], True, True), ([self.mate], False, False), ([self.mate], True, False)])

    def test_pass_not_recorded(self):
        from ccim import groups
        pf = self.pf
        g = pf.new_chat(agent=self.boss, space={"name": "群", "members": [self.mate], "icon": 0})
        groups.set_free(pf, g, True)
        pf.channel.done_steps[g] = {"steps": [], "state": "done", "elapsed": 1, "done_at": __import__("time").monotonic()}
        asyncio.run_coroutine_threadsafe(pf.channel.send_text(g, PASS), pf.loop).result(5)
        self.assertFalse([r for r in pf.channel.logs.read(g) if r.get("type") == "answer"])
        upd = {"type": "mention", "id": "u-1:x", "state": "done", "text": PASS}
        pf.mentions._settle(g, upd)
        self.assertTrue(upd["pass"])
        self.assertEqual(upd["text"], "")


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class WebTests(unittest.TestCase):
    def test_md_plain(self):
        i = HTML.index("const mdPlain =")
        code = HTML[i:HTML.index("function quotePick(", i)]
        script = code + r"""
const assert = require("node:assert/strict");
assert.equal(mdPlain("**我想给自己定一个选品原则：先找到愿意掏钱的人，再决定写什么代码。**"), "我想给自己定一个选品原则：先找到愿意掏钱的人，再决定写什么代码。");
assert.equal(mdPlain("用 `ccim ship` 上线，见 [PR](https://x/1)"), "用 ccim ship 上线，见 PR");
assert.equal(mdPlain("## 标题\n- 一\n- 二"), "标题\n- 一\n- 二");
assert.equal(mdPlain("2 * 3 = 6"), "2 * 3 = 6");
"""
        subprocess.run(["node", "-"], input=script, text=True, check=True)

    def test_hooks(self):
        self.assertIn("free ? [mainId, ...detail.members] : chatRcpt", HTML)
        self.assertIn('if (r.free) return fwdFrom(r) + peopleChips(r.at_people) + userText(r.text);', HTML)
        self.assertIn("!r.report && !r.pass && mentionUnder", HTML)
        self.assertIn('setFree(${!c.free_talk})', HTML)


if __name__ == "__main__":
    unittest.main()
