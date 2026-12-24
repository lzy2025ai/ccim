"""删对话时它的临时文件夹（#921）：空的删掉，有东西的移到废纸篓；别的对话还在用的、成了 Agent 工作目录的、用户自己选的文件夹不动。不碰真实主目录。"""
import asyncio
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from ccim import agents, registry, workspace


class ScratchDropTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = self.home = os.path.realpath(self.tmp.name)
        self.trash = os.path.join(home, ".Trash")
        for p in (patch.object(registry, "HOME", os.path.join(home, ".ccim")),
                  patch.object(registry, "REG", os.path.join(home, ".ccim", "registry.json")),
                  patch.dict(os.environ, {"HOME": home}),
                  patch.object(workspace, "HAS_TRASH", True)):
            p.start()
            self.addCleanup(p.stop)
        from ccim import platform
        h = os.path.join(home, ".ccim", "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18979}
        pf = self.pf = platform.Platform(h, entry)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        pf.loop = asyncio.new_event_loop()
        threading.Thread(target=pf.loop.run_forever, daemon=True).start()
        self.addCleanup(pf.loop.call_soon_threadsafe, pf.loop.stop)
        self.picked = os.path.join(home, "picked")
        aid = self.aid = agents.create(name="写手", dir=self.dir("agent-home"))["id"]
        registry.write_state(h, chats={
            "w-a": {"title": "写/周报", "temp": {"base": "claude"}},
            "w-empty": {"title": "没做东西", "temp": {"base": "claude"}},
            "w-src": {"title": "原来的", "temp": {"base": "claude"}},
            "w-fork": {"title": "分叉的", "temp": {"base": "claude", "scratch": "w-src"}},
            "w-picked": {"title": "选了文件夹", "temp": {"base": "claude", "dir": self.dir(self.picked, "x.md")}},
            "w-adopted": {"title": "保存成 Agent 的", "temp": {"base": "claude"}},
            "m-g-multi-1": {"title": "多模型", "agent": aid, "mention_of": "g", "cwd": self.scratch("m-g-multi-1", "out.md")},
        })
        self.scratch("w-a", "稿.md")
        self.scratch("w-empty")
        self.scratch("w-src", "f.md")
        agents.create(name="周报助手", dir=self.scratch("w-adopted", "记忆.md"))

    def dir(self, path, *files):
        path = path if os.path.isabs(path) else os.path.join(self.home, path)
        os.makedirs(path, exist_ok=True)
        for f in files:
            with open(os.path.join(path, f), "w") as fh:
                fh.write("x")
        return path

    def scratch(self, name, *files):
        return self.dir(os.path.join(registry.HOME, "scratch", name), *files)

    def delete(self, cid):
        self.pf.run(self.pf.delete_chat(cid))

    def trashed(self):
        return sorted(os.listdir(self.trash)) if os.path.isdir(self.trash) else []

    def test_files_go_to_trash(self):
        self.delete("w-a")
        self.assertFalse(os.path.exists(self.scratch_path("w-a")))
        self.assertEqual(self.trashed(), ["写 周报（w-a）"])             # 名字里认得出是哪个对话；斜杠换掉
        self.assertTrue(os.path.exists(os.path.join(self.trash, "写 周报（w-a）", "稿.md")))

    def scratch_path(self, name):
        return os.path.join(registry.HOME, "scratch", name)

    def test_empty_just_removed(self):
        self.delete("w-empty")
        self.assertFalse(os.path.exists(self.scratch_path("w-empty")))
        self.assertEqual(self.trashed(), [])

    def test_shared_kept_until_last_user_gone(self):
        self.delete("w-src")
        self.assertTrue(os.path.exists(os.path.join(self.scratch_path("w-src"), "f.md")))   # 分叉出来的还在用
        self.delete("w-fork")
        self.assertFalse(os.path.exists(self.scratch_path("w-src")))
        self.assertEqual(self.trashed(), ["分叉的（w-src）"])

    def test_picked_folder_and_agent_dir_untouched(self):
        self.delete("w-picked")
        self.assertTrue(os.path.exists(os.path.join(self.picked, "x.md")))
        self.delete("w-adopted")                                          # 已经是某个 Agent 的工作目录了
        self.assertTrue(os.path.exists(os.path.join(self.scratch_path("w-adopted"), "记忆.md")))
        self.assertEqual(self.trashed(), [])

    def test_agent_sub_chat(self):
        self.delete("m-g-multi-1")
        self.assertFalse(os.path.exists(self.scratch_path("m-g-multi-1")))
        self.assertTrue(os.path.isdir(os.path.join(self.home, "agent-home")))   # Agent 自己的目录不碰
        self.assertEqual(self.trashed(), ["多模型（m-g-multi-1）"])

    def test_no_trash_keeps_files(self):
        with patch.object(workspace, "HAS_TRASH", False):
            self.delete("w-a")
            self.delete("w-empty")
        self.assertTrue(os.path.exists(os.path.join(self.scratch_path("w-a"), "稿.md")))   # 没有废纸篓：有东西的先留着
        self.assertFalse(os.path.exists(self.scratch_path("w-empty")))


if __name__ == "__main__":
    unittest.main()
