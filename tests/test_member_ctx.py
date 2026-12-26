"""群成员的上下文占用：答完之后才取到的也要记到群里（#964）；不跑真实对话。"""
import asyncio
import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ccim import mentions
from ccim.mentions import Mentions
from ccim.platform import Logs, Platform, WebChannel

OLD = {"used": 10, "max": 100, "pct": 10, "at": "2026-12-26 10:00:00"}
NEW = {"used": 20, "max": 100, "pct": 20, "at": "2026-12-26 11:00:00"}


class MemberCtxTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.sub = Mentions.sub("w-a", "mem")
        self.meta = {"w-a": {"agent": "boss", "members": ["mem"]}, self.sub: {"agent": "mem", "mention_of": "w-a"}}
        self.out = []
        self.pf = pf = object.__new__(Platform)
        pf.channel = ch = object.__new__(WebChannel)
        ch.platform, ch.logs = pf, Logs(self.dir.name)
        ch._emit = lambda cid, rec: self.out.append((cid, rec))
        pf.chats = pf.chats_view = lambda: self.meta
        pf.store = SimpleNamespace(write=lambda chats: None)
        pf.background = set()
        pf.mentions = self.m = Mentions(pf)

    def group(self):
        return self.m.member_ctx("w-a", self.meta["w-a"]).get("mem")

    def test_late_ctx_reaches_group(self):
        self.m._settle("w-a", {"type": "mention", "id": "u:mem", "agent": "mem", "state": "done", "text": "好", "ctx": None})
        self.assertIsNone(self.group())
        self.pf.channel.context(self.sub, NEW)
        self.assertEqual(self.group(), NEW)
        self.assertIn((self.sub, {"type": "ctx", "ctx": NEW, "of": "w-a", "by": "mem"}), self.out)

    def test_newer_one_wins(self):
        self.meta["w-a"]["member_ctx"] = {"mem": OLD}
        self.meta[self.sub]["ctx"] = NEW                  # 群里记的是上一轮的
        self.assertEqual(self.group(), NEW)
        self.pf.channel.context(self.sub, NEW)
        self.m._settle("w-a", {"type": "mention", "id": "u:mem", "agent": "mem", "state": "done", "text": "好", "ctx": OLD})
        self.assertEqual(self.meta["w-a"]["member_ctx"]["mem"], NEW)
        self.assertEqual(self.out[-1][1]["ctx"], NEW)     # 跟着回答推给网页的也是新的

    def test_not_member_ignored(self):
        self.meta["w-a"]["members"] = []
        self.pf.channel.context(self.sub, NEW)
        self.assertNotIn("member_ctx", self.meta["w-a"])
        self.pf.channel.context("w-a", NEW)               # 群主自己的照旧只推一条
        self.assertEqual(self.out[-1], ("w-a", {"type": "ctx", "ctx": NEW}))

    async def test_far_member_retries_until_updated(self):
        self.meta.pop(self.sub)                           # 子对话在那台电脑上
        self.meta["w-a"]["member_ctx"] = {"mem": OLD}
        replies, paths = [OLD, NEW], []

        def forward(mid, method, path, body=b"", headers=None):
            paths.append((mid, method, path))
            return 200, "application/json", json.dumps({"sig": None, "ctx": replies.pop(0)}).encode()
        self.pf.peers = SimpleNamespace(forward=forward)
        with patch.object(mentions, "FAR_CTX_WAITS", (0, 0)):
            await self.m._far_ctx("w-a", "mem", "m2", self.sub)
        self.assertEqual(paths, [("m2", "GET", f"/api/chat/sig?id={self.sub}")] * 2)
        self.assertEqual(self.group(), NEW)


if __name__ == "__main__":
    unittest.main()
