"""发到对话的定时任务默认每次另开会话跑（#632）：原对话的会话收不到任务，过程和回答照样记在原对话里；
之后在原对话里开口时，带上它没看过的结果。不跑真实对话（会话换成假的）。"""
import asyncio
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from ccim import agents, bridge, registry, share


class FakeChat:
    """像真的会话一样通过渠道报进度、回答、发文件，记下收到了什么。"""
    made = {}

    def __init__(self, b, chat_id, chat_type, fork_from=None):
        self.b, self.chat_id = b, chat_id
        self.got, self.resets, self.busy = [], 0, False
        FakeChat.made[chat_id] = self

    async def reset(self):
        self.resets += 1

    async def stop(self):
        return False

    def submit(self, task, reply_to=None, message_id=None):
        self.got.append(str(task))

        async def run():
            ch = self.b.channel
            await ch.progress(self.chat_id, {"state": "working", "steps": ["查一下"], "elapsed": 1})
            await ch.send_file(self.chat_id, FakeChat.img)
            await ch.progress(self.chat_id, {"state": "done", "steps": ["查一下"], "elapsed": 2, "said": []})
            answer = "QUIET" if "安静" in task else "今天有 3 条新消息"
            await ch.send_text(self.chat_id, "[无需通知]" if answer == "QUIET" else answer)
            task.finish("ok", "[无需通知]" if answer == "QUIET" else answer)
        asyncio.ensure_future(run())
        return 0


class FreshTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = os.path.realpath(self.tmp.name)
        ps = [patch.object(registry, "HOME", os.path.join(home, ".ccim")),
              patch.object(registry, "REG", os.path.join(home, ".ccim", "registry.json")),
              patch.dict(os.environ, {"HOME": home}),
              patch.object(bridge.Bridge, "chat_class", lambda self: FakeChat)]
        for p in ps:
            p.start()
            self.addCleanup(p.stop)
        from ccim import platform
        h = os.path.join(home, ".ccim", "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18983}
        pf = self.pf = platform.Platform(h, entry)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        pf.channel.events.tag = lambda ev: share.tag(pf, ev)
        pf.loop = asyncio.new_event_loop()
        threading.Thread(target=pf.loop.run_forever, daemon=True).start()
        self.addCleanup(pf.loop.call_soon_threadsafe, pf.loop.stop)
        self.aid = agents.create(name="助理", dir=home)["id"]
        self.cid = pf.call(pf.new_chat, agent=self.aid, title="日报")
        self.img = os.path.join(home, "chart.png")
        with open(self.img, "wb") as f:
            f.write(b"\x89PNG\r\n")
        FakeChat.made, FakeChat.img = {}, self.img

    def run_task(self, **kw):
        pf = self.pf
        sid = pf.call(pf.schedules.save, None, dict({"name": "看消息", "prompt": "看看有没有新消息", "freq": "daily", "time": "09:00",
                                                    "target": {"kind": "chat", "id": self.cid}}, **kw))["id"]
        s = pf.call(pf.schedules.get, sid)

        async def go():
            rid = f"{sid}:run1"
            pf.channel.logs.append(pf.schedules._log(sid), {"type": "run", "id": rid, "state": "working", "at": 1})
            await pf.schedules._run(sid, rid, s)
        asyncio.run_coroutine_threadsafe(go(), pf.loop).result(10)
        return sid

    def test_fresh_run_shows_in_original(self):
        pf = self.pf
        sid = self.run_task()
        self.assertEqual(pf.schedules.all()[sid]["session"], "new")        # 新建默认新开会话
        run = f"s-{sid}-fresh"
        self.assertNotIn(self.cid, FakeChat.made)                         # 原对话的会话没收到任务
        self.assertIn("看看有没有新消息", FakeChat.made[run].got[0])
        self.assertEqual(FakeChat.made[run].resets, 1)
        meta = pf.chats()[run]
        self.assertEqual((meta["agent"], meta["shown_in"], meta["schedule"]), (self.aid, self.cid, sid))
        self.assertFalse(pf.call(pf.chat_view, run)["listed"])
        rows = pf.channel.logs.read(self.cid)
        kinds = [r["type"] for r in rows]
        self.assertEqual(kinds, ["user", "file", "answer"])
        self.assertEqual(rows[0].get("sched"), "看消息")
        self.assertEqual(rows[2]["steps"], ["查一下"])
        self.assertEqual(rows[2]["run_chat"], run)
        self.assertEqual(pf.channel.logs.read(run), [])                  # 临时会话自己不留记录
        r = [x for x in pf.channel.logs.read(pf.schedules._log(sid)) if x.get("state") == "done"][-1]
        self.assertEqual((r["chat"], r["text"], r["steps"]), (self.cid, "今天有 3 条新消息", ["查一下"]))
        self.assertTrue(pf.call(pf.chat_detail, self.cid)["chapters"])
        # 动态：配图、所在对话都指向原对话
        post = pf.call(pf.schedules.feed, [sid])["posts"][0]
        self.assertEqual(post["chat"], self.cid)
        self.assertEqual(len(post["images"]), 1)

        # 之后在原对话里开口：前面带上没看过的结果，只带一次
        got = []

        async def on_message(self_b, inc):
            got.append(inc.text)
        with patch.object(bridge.Bridge, "on_message", on_message):
            asyncio.run_coroutine_threadsafe(pf.send(self.cid, "刚才那几条是谁发的"), pf.loop).result(5)
            asyncio.run_coroutine_threadsafe(pf.send(self.cid, "好的"), pf.loop).result(5)
        self.assertIn("今天有 3 条新消息", got[0])
        self.assertIn("看消息", got[0])
        self.assertTrue(got[0].endswith("刚才那几条是谁发的"))
        self.assertEqual(got[1], "好的")
        # 退回、分叉不把另开会话的回答当成原对话的
        rows = pf.channel.logs.read(self.cid)
        rows[2]["fork"] = {"sid": "S-fresh", "at": "u1"}
        i = next(i for i, r in enumerate(rows) if r.get("text") == "刚才那几条是谁发的")
        self.assertEqual(pf._rewind_plan(rows, i, "claude", pf.meta(self.cid))[1], None)

    def test_quiet_dropped(self):
        pf = self.pf
        sid = self.run_task(prompt="安静一点", quiet=True)
        self.assertEqual([r["type"] for r in pf.channel.logs.read(self.cid)], ["file"])
        r = [x for x in pf.channel.logs.read(pf.schedules._log(sid)) if x.get("state") == "quiet"]
        self.assertTrue(r)

    def test_same_keeps_context(self):
        pf = self.pf
        sid = self.run_task(session="same")
        self.assertEqual(pf.schedules.all()[sid]["session"], "same")
        self.assertIn(self.cid, FakeChat.made)
        self.assertNotIn(f"s-{sid}-fresh", FakeChat.made)
        self.assertNotIn("run_chat", pf.channel.logs.read(self.cid)[-1])

    def test_migrate_old_chat_tasks(self):
        pf = self.pf
        data = {"a": {"name": "x", "target": {"kind": "chat", "id": self.cid}, "session": "same"},
                "b": {"name": "y", "target": {"kind": "agent", "id": self.aid}, "session": "same"}}
        registry.write_state(pf.home, schedules=data)
        pf.schedules._migrate_fresh()
        got = pf.schedules.all()
        self.assertEqual((got["a"]["session"], got["b"]["session"]), ("new", "same"))
        got["a"]["session"] = "same"                                     # 之后自己选回 same 的不再改
        registry.write_state(pf.home, schedules=got)
        pf.schedules._migrate_fresh()
        self.assertEqual(pf.schedules.all()["a"]["session"], "same")


if __name__ == "__main__":
    unittest.main()
