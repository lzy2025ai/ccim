"""群里的成员用 ask_agent 问同一个群里的另一个成员（#867）：对方正忙时不等，答完在群里交回；不跑真实对话。"""
import asyncio
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ccim import mentions, session
from ccim.mentions import Mentions
from ccim.platform import Logs, Platform
from ccim.session import Task


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.logs = Logs(self.dir.name)
        self.a, self.b = Mentions.sub("w-g", "aa"), Mentions.sub("w-g", "bb")
        self.meta = {"w-g": {"agent": "boss", "members": ["aa", "bb"], "title": "群"},
                     self.a: {"agent": "aa", "mention_of": "w-g"},
                     self.b: {"agent": "bb", "mention_of": "w-g"}}
        self.pf = object.__new__(Platform)
        self.pf.channel = SimpleNamespace(logs=self.logs, progress_of={}, _emit=lambda cid, rec: None)
        self.pf.chats = lambda: self.meta
        self.pf.meta = lambda cid: self.meta.get(cid) or {}
        self.pf.store = SimpleNamespace(write=lambda chats: None, deleted=set())
        self.pf.background = set()
        self.pf.bridges = {}
        self.pf.peers = SimpleNamespace(cache={}, me={"id": "pro"})
        self.pf.chat_view = lambda cid: {"dir": self.dir.name}
        self.pf.mentions = self.m = Mentions(self.pf)
        self.runs = []                        # 交给子对话的 (子对话, prompt, depth)

        async def run(cid, rid, sub, prompt, upto, text, depth=0, **kw):
            self.runs.append((sub, prompt, depth))
        self.m._run = run
        names = {"aa": "甲", "bb": "乙", "boss": "群主"}
        for p in (mock.patch.object(mentions.agents, "get", lambda a: {"name": names[a]} if a in names else None),
                  mock.patch("ccim.groups.note_prefix", lambda *a: ""),
                  mock.patch("ccim.groups.set_members", lambda *a, **k: None)):
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.dir.cleanup()

    def busy(self, aid):
        rid = f"u-x:{aid}"
        self.m.running.add(rid)
        self.m.where[rid] = ("w-g", aid, Mentions.sub("w-g", aid))


class HandbackTests(Base):
    async def test_busy(self):
        self.assertFalse(self.m.busy("w-g", "bb"))
        self.busy("bb")
        self.assertTrue(self.m.busy("w-g", "bb"))
        self.assertFalse(self.m.busy("w-g", "aa"))
        self.assertFalse(self.m.busy("w-other", "bb"))

    async def test_handback_logs_in_group_and_wakes_asker(self):
        f = asyncio.get_running_loop().create_future()
        f.set_result(("done", "我是 Anthropic 训练的"))
        self.m.handback("w-g", "aa", "bb", "乙", f, 2)
        await asyncio.gather(*self.pf.background)
        rec = [r for r in self.logs.read("w-g") if r.get("type") == "user"][-1]
        self.assertEqual((rec["by"], rec["to"], rec["text"]), ("bb", ["aa"], "回答了你的问题"))
        sub, prompt, depth = self.runs[-1]
        self.assertEqual((sub, depth), (self.a, 2))
        self.assertIn("你之前在群里用 ask_agent 问了乙", prompt)
        self.assertIn("我是 Anthropic 训练的", prompt)  # 群里那条回答带着 by=它，上文里不会有，要写在这里
        self.assertNotIn(mentions.AT_HINT, prompt)
        self.assertEqual(self.m.waiters, {})  # 交回的那一轮没人等它的回答

    async def test_context_has_answer_queued_before_since(self):
        self.logs.append("w-g", {"type": "mention", "id": "u-1:bb", "agent": "bb", "state": "queued", "at": 100})
        self.logs.append("w-g", {"type": "mention", "id": "u-1:bb", "agent": "bb", "state": "done", "text": "七言绝句",
                                 "done_at": 300})
        self.assertIn("七言绝句", self.m._context("w-g", 200, "aa"))   # 排队在 200 之前、答完在之后
        self.assertNotIn("七言绝句", self.m._context("w-g", 300, "aa"))

    async def test_handback_failed_says_why(self):
        f = asyncio.get_running_loop().create_future()
        f.set_result(("error", "出错了"))
        self.m.handback("w-g", "aa", "bb", "乙", f, 2)
        await asyncio.gather(*self.pf.background)
        self.assertIn("没有做完", self.runs[-1][1])

    async def test_stopped_not_handed_back(self):
        f = asyncio.get_running_loop().create_future()
        f.set_result(("stopped", ""))
        self.m.handback("w-g", "aa", "bb", "乙", f, 2)
        await asyncio.gather(*self.pf.background)
        self.assertEqual(self.runs, [])
        self.assertEqual(self.logs.read("w-g"), [])

    async def test_multi_at_hint(self):
        await self.m.send("w-g", "互相问对方一个问题", ["aa", "bb"])
        await asyncio.gather(*self.pf.background)
        self.assertEqual(len(self.runs), 2)
        for _, prompt, _ in self.runs:
            self.assertIn("用 ask_agent 问", prompt)
        self.runs.clear()
        await self.m.send("w-g", "你好", ["aa"])
        await asyncio.gather(*self.pf.background)
        self.assertNotIn("ask_agent", self.runs[-1][1])


class AskToolTests(Base):
    def tool(self, sub, depth=0):
        cur = Task("x")
        cur.depth = depth
        chat = SimpleNamespace(chat_id=sub, current=(cur, None), turn=SimpleNamespace(asks=0))
        rows = [("aa", "甲", "Pro", True, {}), ("bb", "乙", "Pro", True, {}), ("boss", "群主", "Pro", True, {})]
        for p in (mock.patch.object(session, "_visible_agents", lambda pf, acct: rows),
                  mock.patch("ccim.share.owner_map", lambda pf: {})):
            p.start()
            self.addCleanup(p.stop)
        return [t for t in session._ask_agent(chat, self.pf) if t.name == "ask_agent"][0]

    async def test_busy_member_not_waited_then_handed_back(self):
        self.busy("bb")
        ask = self.tool(self.a)
        r = await asyncio.wait_for(ask.handler({"to": ["乙"], "text": "你是哪家训练的？"}), 2)
        self.assertIn("不等它", r["content"][0]["text"])
        rid, = [k for k in self.m.waiters]
        await asyncio.gather(*self.pf.background)
        self.assertEqual(self.runs[-1][2], 1)         # 乙那一轮是第 1 层
        self.runs.clear()
        self.m._settle("w-g", {"type": "mention", "id": rid, "state": "done", "text": "Anthropic"})
        for _ in range(5):
            await asyncio.sleep(0)
        await asyncio.gather(*self.pf.background)
        sub, prompt, depth = self.runs[-1]
        self.assertEqual((sub, depth), (self.a, 2))   # 交回给甲，这一轮不能再问
        self.assertIn("问了乙", prompt)

    async def test_idle_member_still_waited(self):
        ask = self.tool(self.a)
        t = asyncio.ensure_future(ask.handler({"to": ["乙"], "text": "你是哪家训练的？"}))
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertFalse(t.done())                    # 乙闲着：照旧等它答完，回答直接交给甲
        rid, = [k for k in self.m.waiters]
        self.m._settle("w-g", {"type": "mention", "id": rid, "state": "done", "text": "Anthropic"})
        r = await asyncio.wait_for(t, 2)
        self.assertIn("Anthropic", r["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
