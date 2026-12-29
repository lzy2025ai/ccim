"""右下角助理当临时对话用（#1013）：设置只有开关；和临时对话一样，还没开口时能换底座，点「新对话」沿用上一个的底座，
模型和思考深度跟随全局默认。
临时目录里跑，不碰真实主目录。"""
import asyncio
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from ccim import registry


class PocketTempTests(unittest.TestCase):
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
        entry = {"kind": "platform", "channel": "web", "port": 18982}
        pf = self.pf = platform.Platform(h, entry)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        pf.loop = asyncio.new_event_loop()
        threading.Thread(target=pf.loop.run_forever, daemon=True).start()
        self.addCleanup(pf.loop.call_soon_threadsafe, pf.loop.stop)

    def test_settings_only_switch(self):
        # 以前存过的默认底座、模型、思考深度不再生效，也不再接受
        registry.set_global(pocket={"on": True, "base": "codex", "model": "gpt-x", "effort": "high"})
        self.assertEqual(self.P.pocket_settings(), {"on": True})
        self.assertEqual(self.P.set_pocket({"on": False, "base": "codex", "model": "m"}), {"pocket": {"on": False}})
        self.assertEqual(registry.global_config().get("pocket"), {"on": False})

    def test_new_chat_uses_defaults(self):
        registry.set_global(pocket={"on": True, "base": "codex", "model": "gpt-x", "effort": "high"})
        cid = self.pf.pocket_chat()
        t = self.pf.meta(cid)["temp"]
        self.assertTrue(self.pf.meta(cid)["pocket"])
        self.assertEqual(t["base"], "claude")
        self.assertIsNone(t.get("model"))
        self.assertIsNone(t.get("effort"))

    def test_fresh_reuses_empty(self):
        cid = self.pf.pocket_chat()
        self.assertEqual(self.pf.pocket_chat(), cid)              # 接着用最近那个
        self.assertEqual(self.pf.pocket_chat(fresh=True), cid)    # 还没开口：新对话就用它，不留空对话
        with patch.object(self.pf.channel.logs, "read", return_value=[{"type": "user", "text": "hi"}]):
            nu = self.pf.pocket_chat(fresh=True)
        self.assertNotEqual(nu, cid)
        self.assertEqual(self.pf.meta(nu)["temp"]["base"], "claude")


    def test_switch_base_before_first_message(self):
        cid = self.pf.pocket_chat()
        nu = self.pf.pocket_chat(fresh=True, base="codex")       # 还没开口就换底座：那个空的换掉，不留
        self.assertNotEqual(nu, cid)
        self.assertNotIn(cid, self.pf.chats())
        self.assertEqual(self.pf.meta(nu)["temp"]["base"], "codex")
        self.assertEqual(self.pf.pocket_chat(fresh=True, base="codex"), nu)   # 选的就是现在的：不动
        self.assertEqual(self.pf.pocket_chat(fresh=True), nu)                 # 空的点新对话：就用它
        with patch.object(self.pf.channel.logs, "read", return_value=[{"type": "user", "text": "hi"}]):
            again = self.pf.pocket_chat(fresh=True)                           # 开过口：新开，沿用上一个的底座
        self.assertNotEqual(again, nu)
        self.assertIn(nu, self.pf.chats())
        self.assertEqual(self.pf.meta(again)["temp"]["base"], "codex")

    def test_unknown_base_ignored(self):
        cid = self.pf.pocket_chat(base="nope")
        self.assertEqual(self.pf.meta(cid)["temp"]["base"], "claude")


if __name__ == "__main__":
    unittest.main()
