"""群在别的电脑上的群成员也能开任务（#875）：任务在成员这台做，卡片放在群那台、状态跟着更新，做完由它在群里汇报。"""
import asyncio
import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ccim import agents, registry, session, share


class FarWorkTests(unittest.TestCase):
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
        self.P = platform
        h = os.path.join(home, ".ccim", "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18987}
        pf = self.pf = platform.Platform(h, entry)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        pf.channel.events.tag = lambda ev: share.tag(pf, ev)
        pf.loop = asyncio.new_event_loop()
        threading.Thread(target=pf.loop.run_forever, daemon=True).start()
        self.addCleanup(pf.loop.call_soon_threadsafe, pf.loop.stop)
        pf.peers = Peers(pf)
        self.member = agents.create(name="成员")["id"]
        self.sub = pf.call(pf.new_chat, agent=self.member, title="Air 上的群")
        chats = pf.chats()
        chats[self.sub].update(mention_of="w-on-air", remote_project=True, mention_machine="air")
        pf.store.write(chats)
        self.told, self.submitted = [], []

        async def tell(path, mid, payload):
            self.told.append((path, mid, payload))
            return True
        pf.mentions._tell_far = tell
        pf._bridge = lambda cid: SimpleNamespace(chats={}, chat=lambda c, t: SimpleNamespace(submit=lambda task: self.submitted.append((c, task))))

    def wait_for(self, cond):
        deadline = time.time() + 5
        while not cond() and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(cond())

    def test_can_work_only_when_group_machine_supports_it(self):
        chat = SimpleNamespace(chat_id=self.sub, chat_type="p2p", b=SimpleNamespace(entry={}), _guest=lambda: None)
        self.pf.peers.cache = {}
        self.assertFalse(session._can_work(chat, self.pf))           # 群那台是旧版本：不给，照旧用后台任务
        self.pf.peers.cache = {"air": {"caps": ["side_at", "far_work"]}}
        self.assertTrue(session._can_work(chat, self.pf))
        chats = self.pf.chats()
        chats[self.sub]["side_at"] = True                            # 侧边对话里被 @ 的：不变
        self.pf.store.write(chats)
        self.assertFalse(session._can_work(chat, self.pf))

    def test_work_card_on_group_machine_and_report_back(self):
        cid, title = self.pf.call(self.pf.work, self.sub, "并行把三张截图做出来", "做截图")
        m = self.pf.meta(cid)
        self.assertEqual((m["agent"], m["dispatched_from"], m["dispatched_machine"]), (self.member, "w-on-air", "air"))
        self.assertEqual(self.pf.chat_view(cid)["dispatched_from"], {"id": "w-on-air", "title": "Air 上的群", "agent": m["dispatched_by"], "machine": "air"})
        self.wait_for(lambda: self.told)
        path, mid, p = self.told[0]
        self.assertEqual((path, mid, p["chat"], p["sub"], p["agent"]), ("/api/peer/work", "air", "w-on-air", self.sub, self.member))
        self.assertEqual((p["card"]["chat"], p["card"]["state"], p["card"]["title"]), (cid, "working", "做截图"))
        (c, task), = self.submitted
        self.assertEqual(c, cid)
        self.pf.channel.logs.append(cid, {"type": "answer", "text": "三张都做好了"})
        self.pf.loop.call_soon_threadsafe(task.finish, "ok", "三张都做好了")
        self.wait_for(lambda: len(self.told) >= 3)
        self.assertEqual(self.told[1][2]["card"]["state"], "done")            # 卡片更新成做完了
        self.assertEqual(self.told[1][2]["card"]["id"], p["card"]["id"])
        (c2, report) = self.submitted[1]
        self.assertEqual(c2, self.sub)                                       # 交回它在群里的会话汇报
        self.assertIn("三张都做好了", report)
        self.assertEqual(report.group, "w-on-air")
        self.assertEqual(self.told[2][0], "/api/peer/awake")                 # 这一轮交给群那台记到群里

    def test_group_machine_records_card(self):
        from ccim.platform import Problem
        owner = agents.create(name="群主")["id"]
        group = self.pf.call(self.pf.new_chat, agent=owner, title="群")
        chats = self.pf.chats()
        chats[group]["members"] = [self.member]
        self.pf.store.write(chats)
        card = {"id": "k-0123456789", "chat": "w-abc", "title": "做截图", "state": "working"}
        self.pf.call(self.pf.mentions.work_far, group, "m-x", self.member, card, "pro")
        self.pf.call(self.pf.mentions.work_far, group, "m-x", self.member, dict(card, state="done"), "pro")
        rec, = [r for r in self.pf.channel.logs.read(group) if r.get("type") == "work"]
        self.assertEqual((rec["state"], rec["machine"], rec["agent"], rec["chat"]), ("done", "pro", self.member, "w-abc"))
        for bad in (dict(card, id="x"), dict(card, chat="../x"), dict(card, state="hacked")):
            with self.assertRaises(Problem):
                self.pf.call(self.pf.mentions.work_far, group, "m-x", self.member, bad, "pro")
        with self.assertRaises(Problem):
            self.pf.call(self.pf.mentions.work_far, group, "m-x", "stranger", card, "pro")


if __name__ == "__main__":
    unittest.main()
