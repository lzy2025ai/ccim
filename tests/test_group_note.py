"""群成员这一轮之外的通知（#869）：最近一轮是群里 @ 它的，记到群聊里；单独聊的、正在干活时的照旧。不跑真实对话。"""
import asyncio
import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ccim import agents, registry, share


class GroupNoteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = os.path.realpath(self.tmp.name)
        ps = [patch.object(registry, "HOME", os.path.join(home, ".ccim")),
              patch.object(registry, "REG", os.path.join(home, ".ccim", "registry.json")),
              patch.dict(os.environ, {"HOME": home})]
        for p in ps:
            p.start()
            self.addCleanup(p.stop)
        from ccim import platform
        from ccim.peers import Peers
        h = os.path.join(home, ".ccim", "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18979}
        pf = self.pf = platform.Platform(h, entry)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        pf.channel.events.tag = lambda ev: share.tag(pf, ev)
        pf.loop = asyncio.new_event_loop()
        threading.Thread(target=pf.loop.run_forever, daemon=True).start()
        self.addCleanup(pf.loop.call_soon_threadsafe, pf.loop.stop)
        pf.peers = Peers(pf)
        owner = agents.create(name="主助手")["id"]
        member = agents.create(name="成员助手")["id"]
        self.group = pf.call(pf.new_chat, agent=owner, title="群聊")
        self.sub = pf.call(pf.new_chat, agent=member, title="群聊")
        chats = pf.chats()
        chats[self.group]["members"] = [member]
        chats[self.sub]["mention_of"] = self.group
        pf.store.write(chats)

    def note(self, text):
        asyncio.run_coroutine_threadsafe(self.pf.channel.send_text(self.sub, text), self.pf.loop).result(5)
        logs = self.pf.channel.logs
        return [r for r in logs.read(self.group) if r["type"] == "note"], [r for r in logs.read(self.sub) if r["type"] == "note"]

    def test_after_group_turn_goes_to_group(self):
        self.pf.channel.logs.append(self.sub, {"type": "user", "id": "u1", "text": "上线", "from_chat": self.group, "at": time.time()})
        group, sub = self.note("已上线")
        self.assertEqual([(r["text"], r["sub"]) for r in group], [("已上线", self.sub)])
        self.assertEqual(sub, [])

    def test_old_direct_chat_also_goes_to_group(self):
        # 升级前在子会话里直接聊过（#409）：子会话现在只属于群聊（#873），通知照样进群
        self.pf.channel.logs.append(self.sub, {"type": "user", "id": "u1", "text": "上线", "at": time.time()})
        group, sub = self.note("已上线")
        self.assertEqual([r["text"] for r in group], ["已上线"])
        self.assertEqual(sub, [])

    def test_busy_turn_stays_in_sub(self):
        self.pf.channel.logs.append(self.sub, {"type": "user", "id": "u1", "text": "上线", "from_chat": self.group, "at": time.time()})
        with patch.object(self.pf.mentions, "_chat", return_value=SimpleNamespace(current=[object()])):
            group, sub = self.note("正在做")
        self.assertEqual(group, [])
        self.assertEqual([r["text"] for r in sub], ["正在做"])


if __name__ == "__main__":
    unittest.main()
