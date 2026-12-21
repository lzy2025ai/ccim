"""群在别的电脑上的群成员这一轮弹的确认卡片（#890）：成员这台告诉群那台，群里也放一份；更新跟着转过去；
群那台收到后记进群里，带上成员所在的电脑和子会话，网页里点按钮交给那台。不跑真实对话。"""
import asyncio
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ccim import agents, people, platform
from ccim.mentions import Mentions
from ccim.platform import Logs, Platform, Problem

CARD = {"title": "需要你批准", "color": "orange", "body": "x", "buttons": [{"text": "允许", "value": {"ccim": "approve", "id": "a1"}}]}


class MemberSideTests(unittest.IsolatedAsyncioTestCase):
    """成员所在的这台：卡片发到群那台。"""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        h = os.path.realpath(self.tmp.name)
        ch = self.ch = platform.WebChannel(h, {"kind": "platform", "channel": "web", "port": 18980}, None, {"platform": None})
        self.emitted, self.told, self.jobs = [], [], []
        ch._emit = lambda cid, rec: self.emitted.append((cid, rec))
        ch.logs = SimpleNamespace(append=lambda cid, rec: rec)
        ch.group_turn = lambda cid: None      # 群不在这台
        self.sub = "m-w-air-mem"
        self.meta = {self.sub: {"agent": "mem", "mention_of": "w-air", "remote_project": True, "mention_machine": "air"}}
        self.current = [object()]

        async def tell(path, mid, payload):
            self.told.append((path, mid, payload))
            return True
        pf = SimpleNamespace(chats=lambda: self.meta, bg=self.jobs.append,
                             mentions=SimpleNamespace(_chat=lambda cid: SimpleNamespace(current=self.current), _tell_far=tell))
        ch.platform = pf

    async def flush(self):
        jobs, self.jobs[:] = list(self.jobs), []
        await asyncio.gather(*jobs)

    async def test_card_and_update_go_to_group_machine(self):
        mid = await self.ch.send_card(self.sub, CARD)
        await self.flush()
        (path, machine, payload), = self.told
        self.assertEqual((path, machine, payload["chat"], payload["sub"], payload["agent"]), ("/api/peer/card", "air", "w-air", self.sub, "mem"))
        self.assertEqual(payload["card"], {"id": mid, **CARD})
        self.assertEqual(self.ch.card_owner(self.sub, mid), self.sub)   # 群里点的转到这台，按子会话处理
        self.current = []                     # 点的时候这一轮可能已经在等别的了：更新照样转过去
        await self.ch.update_card(mid, {"title": "已允许", "color": "green"})
        await self.flush()
        self.assertEqual(self.told[-1][2]["card"], {"id": mid, "title": "已允许", "color": "green"})

    async def test_not_in_a_group_turn(self):
        self.current = []
        await self.ch.send_card(self.sub, CARD)
        self.meta["w-x"] = {"agent": "mem"}   # 普通对话
        self.current = [object()]
        await self.ch.send_card("w-x", CARD)
        self.meta[self.sub]["side_at"] = 1    # 侧边对话里被 @ 的：规则不变
        await self.ch.send_card(self.sub, CARD)
        await self.flush()
        self.assertEqual(self.told, [])
        self.assertEqual({c for c, _ in self.emitted}, {self.sub, "w-x"})


class GroupSideTests(unittest.TestCase):
    """群所在的那台：收到的卡片记进群里。"""
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.logs = Logs(self.dir.name)
        self.meta = {"w-g": {"agent": "boss", "members": ["mem"], "title": "群"}}
        self.pf = object.__new__(Platform)
        self.emitted = []
        self.pf.channel = SimpleNamespace(logs=self.logs, _emit=lambda cid, rec: self.emitted.append((cid, rec)))
        self.pf.chats = lambda: self.meta
        self.m = Mentions(self.pf)
        self.crowd = {}
        for p in (patch.object(people, "visible_map", lambda pf: self.crowd),
                  patch.object(agents, "get", lambda a: {"name": a})):
            p.start()
            self.addCleanup(p.stop)

    def cards(self):
        return [r for r in self.logs.read("w-g") if r.get("type") == "card"]

    def test_card_recorded_with_machine_and_sub(self):
        self.m.card_far("w-g", "m-w-g-mem", "mem", {"id": "card-1", **CARD}, "pro")
        rec, = self.cards()
        self.assertEqual((rec["id"], rec["sub"], rec["machine"], rec["buttons"]), ("card-1", "m-w-g-mem", "pro", CARD["buttons"]))
        self.m.card_far("w-g", "m-w-g-mem", "mem", {"id": "card-1", "title": "已允许"}, "pro")
        self.assertEqual(self.emitted[-1][1]["title"], "已允许")

    def test_rejects_and_skips(self):
        with self.assertRaises(Problem):
            self.m.card_far("w-g", "m-w-g-x", "stranger", {"id": "card-1", **CARD}, "pro")
        self.m.card_far("w-g", "m-w-g-mem", "mem", {"id": "x", **CARD}, "pro")
        self.crowd = {"w-g": ["someone"]}    # 群里还有别的真人：不放
        self.m.card_far("w-g", "m-w-g-mem", "mem", {"id": "card-2", **CARD}, "pro")
        self.assertEqual(self.cards(), [])


if __name__ == "__main__":
    unittest.main()
