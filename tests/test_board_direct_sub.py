"""任务面板：群成员子对话里直接聊的那一轮也带在整体状态里（#417）；群里 @ 它的那一轮不带。不跑真实对话。"""
import asyncio
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from ccim import agents, registry, share


class DirectSubBoardTests(unittest.TestCase):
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

    def head_ids(self):
        rows, _ = self.pf.call(self.pf.chat_head)
        return {r["id"]: r for r in rows}

    def set_busy(self, busy):
        chats = self.pf.chats()
        chats[self.sub]["busy"] = busy
        self.pf.store.write(chats)

    def test_direct_turn_busy_then_answered(self):
        logs = self.pf.channel.logs
        logs.append(self.sub, {"type": "user", "id": "u1", "text": "重开了", "at": time.time()})
        self.set_busy(True)
        row = self.head_ids().get(self.sub)
        self.assertIsNotNone(row)
        self.assertTrue(row["direct"] and row["busy"])
        self.assertEqual(row["ask"], "重开了")
        self.set_busy(False)
        logs.append(self.sub, {"type": "answer", "text": "测好了", "at": time.time() + 1})
        self.assertEqual(self.head_ids()[self.sub]["attention"], "done")
        chats = self.pf.chats()
        chats[self.sub]["seen_at"] = time.time() + 5
        self.pf.store.write(chats)
        self.assertNotIn(self.sub, self.head_ids())

    def test_limit_keeps_seen_group_and_later_member_answer(self):
        logs = self.pf.channel.logs
        chats = self.pf.chats()
        aid = chats[self.sub]["agent"]
        chats[self.group].update(limit={"at": 10, "until": 100}, seen_at=15)
        self.pf.store.write(chats)
        logs.append(self.group, {"type": "mention", "id": "r", "state": "queued", "agent": aid, "at": 8})
        logs.append(self.group, {"type": "answer", "state": "error", "at": 11})
        row = self.head_ids()[self.group]
        self.assertEqual(row["limit"]["until"], 100)
        self.assertFalse(row["answered"])
        self.assertIsNone(row["attention"])
        logs.append(self.group, {"type": "mention", "id": "r", "state": "done", "agent": aid, "done_at": 20})
        row = self.head_ids()[self.group]
        self.assertEqual(row["last_by"], aid)
        self.assertTrue(row["answered"])
        self.assertEqual(row["attention"], "done")
        self.assertIn("后自动继续", row["limit"]["text"])

    def test_parked_member_and_resume(self):
        chats = self.pf.chats()
        aid = chats[self.sub]["agent"]
        chats[self.sub]["limit"] = {"at": 10, "until": 100}
        chats[self.group]["work_members"] = {chats[self.sub]["agent"]: self.sub}
        self.pf.store.write(chats)
        logs = self.pf.channel.logs
        logs.append(self.sub, {"type": "user", "from_chat": self.group})
        logs.append(self.group, {"type": "answer", "at": 5})
        # 进程刚启动，没有内存里的派发记录，等待条目也应在。
        self.assertEqual(self.head_ids()[self.group]["limited_crew"][0]["agent"], aid)
        self.pf.mentions.running.add("r")
        self.pf.mentions.where["r"] = (self.group, aid, self.sub)
        rows = self.head_ids()
        self.assertNotIn(self.sub, rows)
        row = rows[self.group]
        self.assertFalse(row["answered"])
        self.assertEqual(row["crew"], [])
        self.assertEqual(row["limited_crew"][0]["agent"], aid)
        self.assertEqual(row["limited_crew"][0]["until"], 100)
        logs.append(self.group, {"type": "answer", "at": 20})
        self.assertTrue(self.head_ids()[self.group]["answered"])
        chats[self.sub].pop("limit")
        chats[self.sub]["busy"] = True
        self.pf.store.write(chats)
        row = self.head_ids()[self.group]
        self.assertNotIn("limited_crew", row)
        self.assertEqual(row["crew"][0]["agent"], aid)

    def test_direct_turn_waiting_for_quota(self):
        self.pf.channel.logs.append(self.sub, {"type": "user", "text": "私下问"})
        chats = self.pf.chats()
        chats[self.sub]["limit"] = {"at": 10, "until": 100}
        chats[self.group]["work_members"] = {chats[self.sub]["agent"]: self.sub}
        self.pf.store.write(chats)
        rows = self.head_ids()
        self.assertEqual(rows[self.sub]["limit"]["until"], 100)
        self.assertNotIn("limited_crew", rows.get(self.group, {}))

    def test_group_turn_not_listed(self):
        self.pf.channel.logs.append(self.sub, {"type": "user", "id": "u1", "text": "@成员助手 看看", "from_chat": self.group})
        self.set_busy(True)
        self.assertNotIn(self.sub, self.head_ids())


    def test_same_rule_everywhere(self):                       # #526：任务面板、overview 用同一个口径
        from ccim import board
        logs = self.pf.channel.logs
        logs.append(self.sub, {"type": "user", "id": "u1", "text": "@成员助手 看看", "from_chat": self.group})
        self.set_busy(True)
        self.assertNotIn(f"id={self.sub}", board.overview(self.pf))
        logs.append(self.sub, {"type": "user", "id": "u2", "text": "私下问", "at": time.time()})
        self.assertIn(self.sub, self.head_ids())
        self.assertIn(f"id={self.sub}", board.overview(self.pf).split("## 在干活")[1])
        chats = self.pf.chats()
        chats[self.sub]["side_at"] = True                         # 侧边对话里 @ 出去的：哪都不算
        self.pf.store.write(chats)
        self.assertNotIn(self.sub, self.head_ids())
        self.assertNotIn(f"id={self.sub}", board.overview(self.pf))


if __name__ == "__main__":
    unittest.main()
