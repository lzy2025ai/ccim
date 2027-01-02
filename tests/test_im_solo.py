"""个人空间群聊里点「单聊」（#1147）：去它的私聊，下一句交给它时带上从哪个群、哪条回答过来的，只带一次。"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ccim import agents, registry

HTML = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")


class SoloTests(unittest.TestCase):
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
        entry = {"kind": "platform", "channel": "web", "port": 18981}
        pf = self.pf = platform.Platform(h, entry)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        self.boss = agents.create(name="群主")["id"]
        self.mate = agents.create(name="成员")["id"]

    def test_came_from_once(self):
        pf = self.pf
        g = pf.new_chat(agent=self.boss, space={"name": "搞钱群", "members": [self.mate], "icon": 0})
        a = pf.new_chat(agent=self.mate, space={})
        with self.assertRaises(self.P.Problem):
            pf.set_came_from(g, g, "搞钱群", "群主", "x")      # 群不能当单聊
        pf.set_came_from(a, g, "搞钱群", "成员", "收到，电脑这边我盯着。")
        note = pf._came_from(a, pf.meta(a))
        self.assertIn("搞钱群", note)
        self.assertIn("收到，电脑这边我盯着。", note)
        self.assertIn("open_chat", note)
        self.assertNotIn("came_from", pf.meta(a))               # 带过就清掉

    def test_forward(self):
        """转发（#1147）：出处记在那条消息上，交给员工时说明这是转来的；发到群里没 @ 谁只记下。"""
        import asyncio
        P, pf = self.P, self.pf
        self.assertIsNone(P.fwd_of(None))
        self.assertIsNone(P.fwd_of({"where": "", "who": ""}))
        self.assertEqual(P.fwd_of({"where": "群聊「搞钱群」" + "x" * 100, "who": "成员"})["where"], ("群聊「搞钱群」" + "x" * 100)[:60])
        a = pf.new_chat(agent=self.mate, space={})
        g = pf.new_chat(agent=self.boss, space={"name": "搞钱群", "members": [self.mate], "icon": 0})
        seen = []

        async def fake(cid, text, *args, **kw):
            seen.append((cid, kw.get("mark"), kw.get("hidden") or "", kw.get("hush")))
        with patch.object(pf, "send", fake), patch.object(pf, "bg", lambda c, **k: asyncio.run(c)):
            P.send(pf, a, "> 原话\n\n你看看", [], typed=True, fwd={"where": "群聊「搞钱群」", "who": "群主"})
            P.send(pf, g, "> 原话", [], typed=True, fwd={"where": "和成员的单聊", "who": "我"})
        self.assertEqual(seen[0][1], {"fwd": {"where": "群聊「搞钱群」", "who": "群主"}})
        self.assertIn("转发", seen[0][2])
        self.assertIn("群聊「搞钱群」", seen[0][2])
        self.assertFalse(seen[0][3])
        self.assertTrue(seen[1][3])                              # 群里没 @ 谁：只记下

    def test_web_hooks(self):
        self.assertIn('imSolo(${q(r.agent)},${i})', HTML)
        self.assertIn('imSolo(${q(detail.agent)},${i})', HTML)
        self.assertIn("!img && canFork(i, r, src)", HTML)
        self.assertIn("!img && canForkMention(r)", HTML)
        self.assertIn('onclick="imForward(${i})"', HTML)
        self.assertIn("fwdFrom(r) + who.filter", HTML)


if __name__ == "__main__":
    unittest.main()
