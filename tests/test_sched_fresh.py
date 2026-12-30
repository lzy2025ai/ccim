"""发到对话的定时任务默认每次另开会话跑（#632）：原对话的会话收不到任务，过程和回答照样记在原对话里；
动态里回复交给那次运行的会话；之后在原对话里开口时，带上它没看过的结果。不跑真实对话（会话换成假的）。"""
import asyncio
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from ccim import agents, bridge, registry, share


class FakeChat:
    """像真的会话一样通过渠道报进度、回答、发文件，记下收到了什么。"""
    made = {}

    def __init__(self, b, chat_id, chat_type, fork_from=None):
        self.b, self.chat_id = b, chat_id
        self.got, self.busy, self.worker = [], False, None
        FakeChat.made[chat_id] = self

    async def stop(self):
        return False

    def submit(self, task, reply_to=None, message_id=None):
        self.got.append(str(task))
        self.b.save(self.chat_id, session_id="S-" + self.chat_id)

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

    def run_task(self, sid=None, run="run1", **kw):
        pf = self.pf
        if not sid:
            sid = pf.call(pf.schedules.save, None, dict({"name": "看消息", "prompt": "看看有没有新消息", "freq": "daily",
                                                        "time": "09:00", "target": {"kind": "chat", "id": self.cid}}, **kw))["id"]
        s = pf.call(pf.schedules.get, sid)

        async def go():
            rid = f"{sid}:{run}"
            pf.channel.logs.append(pf.schedules._log(sid), {"type": "run", "id": rid, "state": "working", "at": time.time()})
            await pf.schedules._run(sid, rid, s)
        asyncio.run_coroutine_threadsafe(go(), pf.loop).result(10)
        return sid

    def reply(self, sid, rid, text):
        """动态里回复：记下交给了哪个会话；那个会话像真的一样答一句（经渠道记到原对话）。"""
        pf, got = self.pf, []

        async def on_message(self_b, inc):
            got.append((inc.chat_id, inc.text))
            ch = self_b.channel
            await ch.progress(inc.chat_id, {"state": "done", "steps": [], "elapsed": 1})
            await ch.send_text(inc.chat_id, "答：" + text)
        with patch.object(bridge.Bridge, "on_message", on_message):
            pf.call(pf.schedules.reply, sid, rid, text)
            for _ in range(50):
                if got and pf.channel.logs.read(self.cid)[-1].get("text") == "答：" + text:
                    break
                time.sleep(0.05)
        return got

    def test_fresh_run_shows_in_original(self):
        pf = self.pf
        sid = self.run_task()
        self.assertEqual(pf.schedules.all()[sid]["session"], "new")        # 新建默认新开会话
        run = f"s-{sid}-run1"
        self.assertNotIn(self.cid, FakeChat.made)                         # 原对话的会话没收到任务
        self.assertIn("看看有没有新消息", FakeChat.made[run].got[0])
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
        self.assertEqual((r["chat"], r["text"], r["steps"], r["run_chat"]), (self.cid, "今天有 3 条新消息", ["查一下"], run))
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

    def test_feed_reply_goes_to_run_session(self):
        pf = self.pf
        sid = self.run_task(run="day1")
        self.run_task(sid=sid, run="day2")                                 # 每次运行各一个会话
        self.assertEqual(pf.chats()[f"s-{sid}-day1"]["session_id"], f"S-s-{sid}-day1")
        got = self.reply(sid, f"{sid}:day2", "第二条是谁发的")
        self.assertEqual(got, [(f"s-{sid}-day2", "第二条是谁发的")])      # 交给那次运行的会话，不带原对话的前缀
        got = self.reply(sid, f"{sid}:day1", "前一天那条呢")              # 更早的一次也接得上
        self.assertEqual(got, [(f"s-{sid}-day1", "前一天那条呢")])
        rows = pf.channel.logs.read(self.cid)
        asks = [r for r in rows if r.get("feed_run")]
        self.assertEqual([r["feed_run"] for r in asks], [f"{sid}:day2", f"{sid}:day1"])
        self.assertEqual([r["type"] for r in pf.call(pf.chat_detail, self.cid)["log"]].count("user"), 2)   # 动态里的问答在对话里藏起来
        posts = {p["rid"]: p for p in pf.call(pf.schedules.feed, [sid], None, sid)["posts"]}
        self.assertEqual([x["text"] for x in posts[f"{sid}:day1"]["replies"]], ["前一天那条呢", "答：前一天那条呢"])
        self.assertEqual([x["text"] for x in posts[f"{sid}:day2"]["replies"]], ["第二条是谁发的", "答：第二条是谁发的"])
        # 之后在原对话里说话：原对话的会话收到结果和动态里的问答
        seen = []

        async def on_message(self_b, inc):
            seen.append((inc.chat_id, inc.text))
        with patch.object(bridge.Bridge, "on_message", on_message):
            asyncio.run_coroutine_threadsafe(pf.send(self.cid, "总结一下"), pf.loop).result(5)
        self.assertEqual(seen[0][0], self.cid)
        self.assertIn("用户在动态里问：前一天那条呢", seen[0][1])
        self.assertIn("答：前一天那条呢", seen[0][1])

    def test_feed_reply_falls_back(self):
        pf = self.pf
        sid = self.run_task()
        asyncio.run_coroutine_threadsafe(pf.delete_chat(f"s-{sid}-run1"), pf.loop).result(5)
        got = self.reply(sid, f"{sid}:run1", "还在吗")
        self.assertEqual(got[0][0], self.cid)                             # 那次的会话没了：交给原对话
        self.assertIn("今天有 3 条新消息", got[0][1])
        self.assertTrue(got[0][1].endswith("还在吗"))

    def test_prune_old_runs(self):
        pf = self.pf
        sid = self.run_task(run="old")
        chats = pf.chats()
        chats[f"s-{sid}-old"]["created"] = "2020-01-01 00:00:00"
        pf.store.write(chats)
        self.run_task(sid=sid, run="new")
        time.sleep(0.3)
        self.assertNotIn(f"s-{sid}-old", pf.chats())
        self.assertIn(f"s-{sid}-new", pf.chats())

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
        self.assertFalse([k for k in FakeChat.made if k.startswith(f"s-{sid}-")])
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
