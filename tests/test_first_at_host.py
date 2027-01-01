"""新对话第一条就 @ 了 Agent（#1124）：第一个当群主，其余直接进群；这类对话留在「对话」列表。"""
import time
import unittest
from unittest.mock import patch

from ccim import multichat, platform, share
from tests import test_side_mention as base


class FirstAtHostTests(unittest.TestCase):
    setUp = base.SideMentionTests.setUp

    def start(self, members=(), **k):
        pf = self.pf
        cid = pf.call(pf.new_chat, agent=self.main_agent, members=list(members), via="chats", **k)
        self.sent = []

        async def send(c, text, files=(), **kw):
            self.sent.append((c, text, kw))
        p = patch.object(pf, "send", send)
        p.start()
        self.addCleanup(p.stop)
        return cid

    def wait(self, f):
        for _ in range(100):
            if f():
                return
            time.sleep(0.02)
        self.fail("没等到")

    def listed(self):
        rows, _ = self.pf.call(self.pf.chat_head)
        return [r["id"] for r in rows], [r["id"] for r in self.pf.chat_page()["rows"]]

    def test_one_agent_is_the_host(self):
        cid = self.start()
        platform.mention(self.pf, cid, "看看这个", [self.main_agent], [])
        self.wait(lambda: self.sent)
        self.assertEqual(self.sent[0][:2], (cid, "看看这个"))
        self.assertFalse(self.tasks)                                 # 不开子对话
        v = self.pf.chat_view(cid)
        self.assertEqual((v["agent"], v["temp"], v["via_chats"], v["members"]), (self.main_agent, False, True, []))

    def test_listed_in_both_places(self):
        cid = self.start()
        plain = self.pf.call(self.pf.new_chat, agent=self.main_agent)
        for ids in self.listed():
            self.assertIn(cid, ids)
            self.assertNotIn(plain, ids)                             # 在 Agent 页里开的照旧不列
        self.assertNotIn("via_chats", self.pf.chat_view(plain))
        mine = [r["id"] for r in platform.agent_view(self.pf, self.main_agent, True)["chats"]]
        self.assertTrue({cid, plain} <= set(mine))

    def test_others_join_and_all_answer(self):
        cid = self.start([self.member, self.helper, self.main_agent])
        self.assertEqual(self.pf.chats()[cid]["members"], [self.member, self.helper])
        platform.mention(self.pf, cid, "都看看", [self.main_agent, self.member, self.helper], [])
        self.wait(lambda: self.sent and len(self.tasks) == 2)
        user = next(r for r in self.pf.channel.logs.read(cid) if r["type"] == "user")
        self.assertEqual((user["to"], user["call"]), ([self.member, self.helper], True))
        self.assertNotIn("at_out", user)
        self.assertEqual(self.sent[0][2]["logged"], user["id"])

    def test_bad_members(self):
        for ms in (["nope"], "abc", [1]):
            with self.assertRaises(platform.Problem):
                self.pf.call(self.pf.new_chat, agent=self.main_agent, members=ms, via="chats")

    def test_guest_members_checked(self):
        with patch.object(share, "_usable_agent", side_effect=lambda acct, a: (_ for _ in ()).throw(share.Denied("x")) if a == self.helper else None), \
                patch.object(share, "_base_ok"), self.assertRaises(share.Denied):
            share.check(self.pf, "g1", "POST", "/api/chat/new", {}, {"agent": self.main_agent, "members": [self.helper]})

    def test_temp_agent_with_host_and_member(self):
        cid = self.start([self.member])
        out = self.pf.run(multichat.send(self.pf, {"id": cid, "text": "比一比", "temporary": True, "call": True, "targets": [
            {"agent": self.member}, {"base": "claude", "model": "opus"}]}))
        self.wait(lambda: self.sent and len(self.tasks) == 2)
        rows = self.pf.channel.logs.read(cid)
        users = [r for r in rows if r["type"] == "user"]
        self.assertEqual(len(users), 1)                              # 只记一条
        self.assertEqual((users[0]["multi"], users[0]["call"]), (True, True))
        ms = {r["agent"]: r for r in rows if r["type"] == "mention"}
        own = ms[self.member]
        self.assertEqual((own["chat"], own["msg"], own.get("multi")), (f"m-{cid}-{self.member}", users[0]["id"], None))   # 用它在群里自己的会话
        self.assertEqual(out["chats"][0], None)
        self.assertTrue(out["chats"][1].startswith(f"m-{cid}-multi-"))
        said = {c: str(t) for c, t in self.tasks}
        self.assertIn("opus", said[own["chat"]])                     # 知道还有谁在答
        self.assertEqual(said[own["chat"]].count("比一比"), 1)          # 这句不会又当成之前的内容带一遍
        self.assertIn("设计助手", said[out["chats"][1]])
        self.assertIn("设计助手", self.sent[0][2]["hidden"])
        self.assertIn("opus", self.sent[0][2]["hidden"])

    def test_temp_agent_with_outsider_refused(self):
        cid = self.start()
        with self.assertRaises(ValueError):
            self.pf.run(multichat.send(self.pf, {"id": cid, "text": "比一比", "temporary": True, "call": True, "targets": [
                {"agent": self.member}, {"base": "claude", "model": "opus"}]}))
        self.assertFalse(self.pf.channel.logs.read(cid))

    def test_old_temp_chat_shows_first_agent(self):
        """以前开的：还是临时对话，行数据里给出第一条 @ 了谁，列表用它的头像。"""
        pf = self.pf
        ask = lambda **k: {"type": "user", "id": "u1", "text": "问", **k}
        for rows, want in (([ask(to=[self.helper, self.member]), ask(to=[self.member])], self.helper),
                           ([ask(), ask(to=[self.helper])], None),                 # 先跟底座聊，中途才 @
                           ([ask(to=[self.helper], call=True)], None),             # 同时 @ 了底座
                           ([ask(sched=True), ask(to=[self.helper])], self.helper)):
            cid = pf.call(pf.new_chat, temp={"base": "claude"})
            for r in rows:
                pf.channel.logs.append(cid, r)
            self.assertEqual(pf.chat_view(cid).get("at_first"), want)
            self.assertTrue(pf.chat_view(cid)["temp"])
        own = pf.call(pf.new_chat, agent=self.main_agent)
        pf.channel.logs.append(own, ask(to=[self.member]))
        self.assertNotIn("at_first", pf.chat_view(own))

    def test_fork_stays_in_chats(self):
        cid = self.start()
        logs = self.pf.channel.logs
        logs.append(cid, {"type": "user", "id": "u1", "text": "问"})
        logs.append(cid, {"type": "answer", "text": "答", "fork": {"sid": "s1", "at": "x1"}})
        new = self.pf.call(self.pf.fork_chat, cid, 1)
        self.assertTrue(self.pf.chats()[new["id"]]["via_chats"])


if __name__ == "__main__":
    unittest.main()
