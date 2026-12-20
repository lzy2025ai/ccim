"""群聊里各成员的模型、思考深度在成员面板里单独设，权限由群聊统一管（#855）。"""
import asyncio
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from ccim import agents, registry, share


class GroupMemberCfgTests(unittest.TestCase):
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
        from ccim.peers import Peers
        h = os.path.join(home, ".ccim", "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18986}
        pf = self.pf = platform.Platform(h, entry)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        pf.channel.events.tag = lambda ev: share.tag(pf, ev)
        pf.loop = asyncio.new_event_loop()
        threading.Thread(target=pf.loop.run_forever, daemon=True).start()
        self.addCleanup(pf.loop.call_soon_threadsafe, pf.loop.stop)
        pf.peers = Peers(pf)
        self.owner = agents.create(name="群主")["id"]
        self.member = agents.create(name="成员")["id"]
        self.other = agents.create(name="群外")["id"]
        self.group = pf.call(pf.new_chat, agent=self.owner, title="周报")
        chats = pf.chats()
        chats[self.group]["members"] = [self.member]
        pf.store.write(chats)

    def sub_chat(self):
        sub = self.pf.mentions._active(self.group, self.member)
        return self.pf._bridge(sub).chat(sub, "p2p")

    def test_member_model_saved_on_its_sub(self):
        pf = self.pf
        self.assertFalse(pf.chat_detail(self.group)["member_cfg"][self.member]["model_custom"])
        v = pf.run(pf.set_chat(self.group, "model", "sonnet", self.member))
        cfg = v["member_cfg"][self.member]
        self.assertEqual((cfg["model"], cfg["model_custom"]), ("sonnet", True))
        sub = pf.mentions._active(self.group, self.member)
        self.assertEqual(pf.chats()[sub]["mention_of"], self.group)
        self.assertTrue(pf.chat_view(sub).get("member_hidden"))      # 改设置不算单聊过
        self.assertNotEqual(pf.chat_view(self.group).get("model"), "sonnet")   # 群主不受影响
        v = pf.run(pf.set_chat(self.group, "model", None, self.member))
        self.assertFalse(v["member_cfg"][self.member]["model_custom"])

    def test_member_settings_limits(self):
        from ccim.platform import Problem
        pf = self.pf
        with self.assertRaises(Problem):
            pf.run(pf.set_chat(self.group, "model", "sonnet", self.other))
        with self.assertRaises(Problem):
            pf.run(pf.set_chat(self.group, "perm", "free", self.member))

    def test_group_perm_applies_to_members(self):
        pf = self.pf
        pf.run(pf.set_chat(self.group, "model", "sonnet", self.member))   # 先有子会话
        pf.run(pf.set_chat(self.group, "perm", "free"))
        self.assertEqual(self.sub_chat().perm, "free")
        pf.run(pf.set_chat(self.group, "perm_once", False))
        self.assertFalse(self.sub_chat().perm_once)
        pf.run(pf.set_chat(self.group, "perm", None))
        self.assertIsNone(self.sub_chat().perm)

    def test_member_turn_follows_group_perm(self):
        pf = self.pf
        sub = pf.mentions._ensure(self.group, self.member, None, "周报")
        chats = pf.chats()
        chats[self.group].update(perm="ask")
        pf.store.write(chats)
        pf.run(pf.mentions.sync_perm(self.group, sub))
        self.assertEqual(self.sub_chat().perm, "ask")

    def test_round_end_resets_group_once(self):
        pf = self.pf
        pf.run(pf.set_chat(self.group, "perm", "free"))
        pf.mentions.where["r2"] = (self.group, self.member, "x")
        pf.mentions.running.add("r2")
        pf.run(pf.mentions._round_end(self.group, "r1"))        # 还有成员在做：不切
        self.assertEqual(pf.chat_view(self.group)["perm"], "free")
        pf.mentions.running.discard("r2")
        pf.run(pf.mentions._round_end(self.group, "r1"))
        self.assertIsNone(pf.chat_view(self.group)["perm"])

    def test_far_member_saved_on_group(self):
        pf = self.pf
        pf.peers.cache["m-far"] = {"agents": [{"id": "far-1", "name": "远端", "base": "codex", "model": None,
                                               "effort": "high", "defaults": {"model": "gpt-x", "effort": "low"}}]}
        chats = pf.chats()
        chats[self.group]["members"] = [self.member, "far-1"]
        pf.store.write(chats)
        cfg = pf.chat_detail(self.group)["member_cfg"]["far-1"]
        self.assertEqual((cfg["base"], cfg["model"], cfg["effort"], cfg["model_custom"]), ("codex", "gpt-x", "high", False))
        v = pf.run(pf.set_chat(self.group, "model", "gpt-y", "far-1"))
        self.assertEqual((v["member_cfg"]["far-1"]["model"], v["member_cfg"]["far-1"]["model_custom"]), ("gpt-y", True))
        self.assertEqual(pf.chats()[self.group]["member_set"], {"far-1": {"model": "gpt-y"}})
        pf.run(pf.set_chat(self.group, "model", None, "far-1"))
        self.assertNotIn("member_set", pf.chats()[self.group])

    def test_peer_task_applies_group_cfg(self):
        from ccim import session
        pf, sub = self.pf, "m-w-far-" + self.member
        with patch.object(session.Chat, "submit", lambda self, task: None):
            pf.run(pf.peer_task(sub, self.member, "看看", "周报", "", kind="mention", of="w-far",
                                cfg={"model": "sonnet", "effort": None}))
            self.assertEqual(pf.chats()[sub].get("model"), "sonnet")
            pf.run(pf.peer_task(sub, self.member, "再看看", "周报", "", kind="mention", of="w-far",
                                cfg={"model": None, "effort": "high"}))
        self.assertFalse(pf.chats()[sub].get("model"))
        self.assertEqual(pf.chats()[sub].get("effort"), "high")


if __name__ == "__main__":
    unittest.main()
