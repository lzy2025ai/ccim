"""应用把工作目录里的文件夹挂到对话上当知识库（#851）：挂上、更新、取下，不出工作目录，
Claude 放进 Agent 的说明、其他底座拼在消息前面，气泡上记「基于」，不看知识库总开关。临时目录里跑，不碰真实主目录。"""
import asyncio
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from ccim import bridge, kb, registry
from ccim.session import kb_dir_note


class KbDirTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = self.home = os.path.realpath(self.tmp.name)
        for p in (patch.object(registry, "HOME", os.path.join(home, ".ccim")),
                  patch.object(registry, "REG", os.path.join(home, ".ccim", "registry.json")),
                  patch.dict(os.environ, {"HOME": home})):
            p.start()
            self.addCleanup(p.stop)
        from ccim import platform
        self.P = platform
        h = os.path.join(home, ".ccim", "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18985}
        pf = self.pf = platform.Platform(h, entry)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        pf.loop = asyncio.new_event_loop()
        threading.Thread(target=pf.loop.run_forever, daemon=True).start()
        self.addCleanup(pf.loop.call_soon_threadsafe, pf.loop.stop)
        self.vault = os.path.join(home, "笔记库")
        self.wiki = os.path.join(self.vault, "001-llmwiki", "wiki", "公众号")
        os.makedirs(self.wiki)
        os.makedirs(os.path.join(home, "外面"))
        self.app = {"id": "obsidian", "name": "Obsidian"}

    def chat(self, base="claude"):
        return self.pf.new_chat(temp={"app": self.app, "dir": self.vault, "base": base})

    def test_mount_update_remove(self):
        pf, c = self.pf, self.chat()
        r = pf.set_kb_dir(c, "001-llmwiki/wiki/公众号/", "公众号", 10, "先读 index.md")
        self.assertEqual(r["kb_dirs"], [{"path": "001-llmwiki/wiki/公众号", "label": "公众号", "count": 10, "prompt": "先读 index.md"}])
        os.makedirs(os.path.join(self.vault, "别的"))
        pf.set_kb_dir(c, "别的", "别的", 2, "")
        r = pf.set_kb_dir(c, "001-llmwiki/wiki/公众号", "公众号", 11, "新的说明")   # 同一个 path：更新，位置不变
        self.assertEqual([(x["path"], x["count"]) for x in r["kb_dirs"]], [("001-llmwiki/wiki/公众号", 11), ("别的", 2)])
        self.assertEqual(pf.chat_view(c)["kb_dirs"], r["kb_dirs"])
        self.assertEqual(pf.kb_dirs_of(c)[0], ("公众号", self.wiki, "新的说明"))
        r = pf.set_kb_dir(c, "001-llmwiki/wiki/公众号", remove=True)
        self.assertEqual([x["path"] for x in r["kb_dirs"]], ["别的"])
        pf.set_kb_dir(c, "别的", remove=True)
        self.assertNotIn("kb_dirs", pf.chats()[c])
        self.assertEqual(pf.chat_view(self.chat())["kb_dirs"], [])      # 新对话不继承

    def test_rejects(self):
        pf, c = self.pf, self.chat()
        for bad in ("../外面", os.path.join(self.home, "外面"), "没有这个"):
            with self.assertRaises(self.P.Problem):
                pf.set_kb_dir(c, bad, "x", 1, "")
        with self.assertRaises(self.P.Problem):
            pf.set_kb_dir("没有的对话", "001-llmwiki", "x", 1, "")

    def test_note_and_send(self):
        pf = self.pf
        self.assertEqual(kb_dir_note([]), "")
        note = kb_dir_note([("公众号", self.wiki, "先读 index.md\n注明出处")])
        self.assertIn(self.wiki, note)
        self.assertIn("    先读 index.md\n    注明出处", note)
        got = []

        async def on_message(self_b, inc):
            got.append(inc.text)
        with patch.object(kb, "enabled", lambda: False), patch.object(bridge.Bridge, "on_message", on_message):
            for base in ("claude", "codex"):
                c = self.chat(base)
                pf.set_kb_dir(c, "001-llmwiki/wiki/公众号", "公众号", 10, "先读 index.md")
                pf.run(pf.send(c, "讲讲爆款标题"), 10)
                self.assertEqual(pf.channel.logs.read(c)[-1]["kb_on"], ["公众号"])
        self.assertEqual(got[0], "讲讲爆款标题")                         # Claude：放在 Agent 的说明里，不拼在消息前
        self.assertTrue(got[1].endswith("\n\n讲讲爆款标题"))
        self.assertIn("先读 index.md", got[1])                          # 其他底座：拼在消息前面；总开关关着也带


if __name__ == "__main__":
    unittest.main()
