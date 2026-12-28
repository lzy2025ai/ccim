"""群在别的电脑上的群成员按编号读群里别人的回答（#1002）：成员这台去群那台取，群那台只给这个群的成员。不跑真实对话。"""
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ccim import agents
from ccim.mentions import Mentions
from ccim.platform import Logs, Platform, Problem


class GroupSideTests(unittest.TestCase):
    """群所在的那台：核对成员，按编号给已完成的回答，文件写明在哪台电脑上。"""
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.logs = Logs(self.dir.name)
        self.meta = {"w-g": {"agent": "boss", "members": ["mem"], "title": "群"}}
        self.pf = object.__new__(Platform)
        self.pf.channel = SimpleNamespace(logs=self.logs, _emit=lambda cid, rec: None)
        self.pf.chats = lambda: self.meta
        self.pf.meta = lambda cid: self.meta.get(cid) or {}
        self.pf.peers = SimpleNamespace(me={"id": "air", "name": "小电脑"})
        self.m = Mentions(self.pf)
        p = patch.object(agents, "get", lambda a: {"name": a})
        p.start()
        self.addCleanup(p.stop)
        self.logs.append("w-g", {"type": "user", "text": "怎么修", "at": 1.0})
        self.logs.append("w-g", {"type": "answer", "text": "方案一、方案二", "at": 2.5, "target": {"name": "主助手"}})
        self.logs.append("w-g", {"type": "mention", "id": "u-1:other", "chat": "m-w-g-other", "agent": "other",
                                 "state": "done", "text": "我画了图", "at": 3.0})
        self.logs.append("w-g", {"type": "file", "sub": "m-w-g-other", "name": "a.png", "path": "/x/a.png", "at": 3.1})
        self.logs.append("w-g", {"type": "mention", "id": "u-2:other", "chat": "m-w-g-other", "agent": "other",
                                 "state": "working", "text": "做到一半", "at": 4.0})

    def test_member_reads_reply(self):
        d = self.m.reply_far("w-g", "m-w-g-mem", "mem", "answer-2.5")
        self.assertIn("主助手", d["text"])
        self.assertIn("方案一、方案二", d["text"])
        d = self.m.reply_far("w-g", "m-w-g-mem", "mem", "u-1:other")
        self.assertIn("/x/a.png", d["text"])
        self.assertIn("「小电脑」上", d["text"])

    def test_only_done_replies(self):
        self.assertIsNone(self.m.reply_far("w-g", "m-w-g-mem", "mem", "u-2:other")["text"])
        self.assertIsNone(self.m.reply_far("w-g", "m-w-g-mem", "mem", "answer-1.0")["text"])   # 用户原话不给

    def test_only_members(self):
        for cid, sub, aid in [("w-g", "m-w-g-x", "x"), ("w-none", "m-w-none-mem", "mem"), ("w-g", "m-w-other-mem", "mem")]:
            with self.assertRaises(Problem):
                self.m.reply_far(cid, sub, aid, "answer-2.5")


class MemberSideTests(unittest.IsolatedAsyncioTestCase):
    """成员所在的这台：群在别的电脑上就去那台取，取不到说清楚为什么。"""
    def setUp(self):
        self.sub = "m-w-g-mem"
        self.meta = {self.sub: {"agent": "mem", "mention_of": "w-g", "remote_project": True, "mention_machine": "air"}}
        self.pf = SimpleNamespace(meta=lambda cid: self.meta.get(cid) or {},
                                  peers=SimpleNamespace(me={"id": "pro"}, machines=lambda: [{"id": "air", "name": "小电脑"}]))
        self.m = Mentions(self.pf)
        self.asked, self.answer = [], {"text": "主助手（仅作参考）\n方案一"}

        async def ask(path, mid, payload):
            self.asked.append((path, mid, payload))
            return self.answer
        self.m._ask_far = ask

    async def test_reads_from_group_machine(self):
        text, why = await self.m.read_reply(self.sub, "answer-2.5")
        self.assertEqual((text, why), ("主助手（仅作参考）\n方案一", ""))
        self.assertEqual(self.asked, [("/api/peer/reply", "air", {"chat": "w-g", "sub": self.sub, "agent": "mem", "key": "answer-2.5"})])

    async def test_group_machine_unreachable(self):
        self.answer = None
        text, why = await self.m.read_reply(self.sub, "answer-2.5")
        self.assertIsNone(text)
        self.assertIn("「小电脑」", why)

    async def test_side_chat_and_empty_key_not_asked(self):
        self.assertEqual(await self.m.read_reply(self.sub, ""), (None, ""))
        self.meta[self.sub]["side_at"] = 1
        self.assertEqual(await self.m.read_reply(self.sub, "answer-2.5"), (None, ""))
        self.assertEqual(self.asked, [])


if __name__ == "__main__":
    unittest.main()
