"""推送里带上变化的那条对话（#798）：哪些推送会触发、合成一次、推出来的行和整体状态里的一样、哪些不推内容。"""
import asyncio
import os
import queue
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from ccim import agents, registry, rowpush, share


def ts(n):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - n * 60))


class RowPushTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = os.path.realpath(self.tmp.name)
        for p in (patch.object(registry, "HOME", os.path.join(home, ".ccim")),
                  patch.object(registry, "REG", os.path.join(home, ".ccim", "registry.json")),
                  patch.dict(os.environ, {"HOME": home}), patch.object(rowpush, "WAIT", 0.15)):
            p.start()
            self.addCleanup(p.stop)
        from ccim import platform
        from ccim.peers import Peers
        self.P = platform
        h = os.path.join(home, ".ccim", "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18976}
        pf = self.pf = platform.Platform(h, entry)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        pf.loop = asyncio.new_event_loop()
        threading.Thread(target=pf.loop.run_forever, daemon=True).start()
        self.addCleanup(pf.loop.call_soon_threadsafe, pf.loop.stop)
        pf.peers = Peers(pf)
        pf.external_chats = lambda *a, **k: []
        pf.channel.events.on_publish.append(pf.shared.changed)      # 和 attach 里挂的一样
        pf.channel.events.on_publish.append(pf.rows.touch)
        self.agent = agents.create(name="助手")["id"]
        self.chats = {
            "w-1": {"title": "临时对话", "last_active": ts(1), "created": ts(1)},
            "w-2": {"title": "和助手聊", "agent": self.agent, "last_active": ts(2), "created": ts(2), "busy": True},
            "w-3": {"title": "访客的", "last_active": ts(3), "created": ts(3)},
            "w-4": {"title": "拉了人的群", "agent": self.agent, "members": ["a2"], "people": [{"id": "u9"}], "last_active": ts(4)},
            "m-sub": {"title": "群里被 @ 的那一轮", "agent": self.agent, "mention_of": "w-2", "last_active": ts(5)},
            "m-psub": {"title": "拉了人的群里被 @ 的", "agent": self.agent, "mention_of": "w-4", "last_active": ts(5)},
            "m-direct": {"title": "子对话里直接聊", "agent": self.agent, "mention_of": "w-2", "busy": True, "last_active": ts(6)},
            "w-side": {"title": "侧边", "side_of": "w-1", "last_active": ts(7)},
        }
        registry.write_state(h, chats=self.chats)
        pf.channel.logs.append("m-direct", {"type": "user", "text": "直接问"})
        p = patch.object(share, "owner_map", lambda pf: {cid: ("a1" if cid == "w-3" else None) for cid in self.chats})
        p.start()
        self.addCleanup(p.stop)
        self.q = pf.channel.events.subscribe()

    def rows(self, wait=1.0):
        """这段时间里推出来的 row。"""
        out, end = [], time.monotonic() + wait
        while time.monotonic() < end:
            try:
                ev = self.q.get(timeout=0.05)
            except queue.Empty:
                continue
            if ev.get("type") == "row":
                out.append(ev)
        return out

    def test_row_is_the_same_as_in_state(self):
        pf = self.pf
        ev = pf.rows.row("w-2")
        with registry.snapshot():
            head = {r["id"]: r for r in pf.chat_head()[0]}
            agent = self.P.agent_view(pf, self.agent)
        self.assertEqual(ev["row"], head["w-2"])
        self.assertEqual((ev["type"], ev["chat"], ev["agent"]), ("row", "w-2", agent))
        self.assertTrue(ev["agent"]["busy"])
        self.assertNotIn("agent", pf.rows.row("w-1"))                   # 临时对话没有 Agent
        self.assertEqual(pf.rows.row("m-direct")["row"], head["m-direct"])   # 子对话里直接聊、在干活的：整体状态也带

    def test_rows_that_are_not_pushed(self):
        pf = self.pf
        self.assertEqual(pf.rows.row("nope"), {"type": "row", "chat": "nope", "gone": True})
        self.assertEqual(pf.rows.row("m-sub"), {"type": "row", "chat": "m-sub", "gone": True})     # 群里 @ 它的那一轮不进列表数据
        self.assertEqual(pf.rows.row("w-side"), {"type": "row", "chat": "w-side", "gone": True})
        self.assertEqual(pf.rows.row("w-3"), {"type": "row", "chat": "w-3", "row": None})         # 访客的：各人看到的不一样
        self.assertEqual(pf.rows.row("w-4"), {"type": "row", "chat": "w-4", "row": None})         # 拉了别人进来的群
        self.assertEqual(pf.rows.row("m-psub"), {"type": "row", "chat": "m-psub", "row": None})   # 连同它里面的子对话

    def test_burst_becomes_one_row_and_does_not_invalidate(self):
        pf, pub = self.pf, self.pf.channel.events.publish
        gen = pf.shared.gen
        for kind in ("user", "card", "answer", "idle"):
            pub({"type": kind, "chat": "w-1"})
        got = self.rows()
        self.assertEqual([(e["chat"], e["row"]["id"]) for e in got], [("w-1", "w-1")])
        self.assertEqual(pf.shared.gen, gen + 4)                        # 推出去的 row 本身不算改动
        pub({"type": "answer", "chat": "w-1"})                          # 之后再有记录：再推一次
        pub({"type": "answer", "chat": "w-2"})
        self.assertEqual(sorted(e["chat"] for e in self.rows()), ["w-1", "w-2"])

    def test_events_that_do_not_trigger(self):
        pub = self.pf.channel.events.publish
        for ev in ({"type": "ctx", "chat": "w-1"}, {"type": "brief", "chat": "w-1"}, {"type": "bg", "chat": "w-1", "tasks": []},
                   {"type": "schedule", "chat": "w-1"}, {"type": "group", "chat": "w-1"}, {"type": "skills", "chat": None},
                   {"type": "answer", "chat": "w-1", "_m": "other"},    # 别的电脑转来的：那台自己推
                   {"type": "answer", "chat": "x:abc"}):
            pub(dict(ev))
        self.assertEqual(self.rows(0.6), [])
        self.pf.rows.touch({"type": "row", "chat": "w-1", "row": None})   # 自己推出去的不再触发
        self.assertEqual(self.pf.rows.pending, {})

    def test_progress_only_on_change(self):
        pub = self.pf.channel.events.publish
        for _ in range(5):                                              # 干活中的进度很密：只有开始那一下算
            pub({"type": "progress", "state": "working", "chat": "w-2"})
        self.assertEqual(len(self.rows()), 1)
        pub({"type": "progress", "state": "working", "chat": "w-2", "stall": {"secs": 90}})   # 卡住了
        self.assertEqual(len(self.rows()), 1)
        pub({"type": "progress", "state": "working", "chat": "w-2", "stall": {"secs": 120}})
        self.assertEqual(len(self.rows(0.6)), 0)
        pub({"type": "progress", "state": "done", "chat": "w-2"})       # 做完了
        self.assertEqual(len(self.rows()), 1)
        pub({"type": "progress", "state": "working", "chat": "w-2"})    # 下一轮开始
        self.assertEqual(len(self.rows()), 1)

    def test_error_falls_back_to_plain_refresh(self):
        with patch.object(self.pf, "chat_view", side_effect=RuntimeError("boom")):
            self.pf.channel.events.publish({"type": "answer", "chat": "w-1"})
            self.assertEqual(self.rows(), [{"type": "row", "chat": "w-1", "row": None}])


if __name__ == "__main__":
    unittest.main()
