"""从群成员（正式 Agent）的回答分叉（#855 第六轮）：分出来还是群聊，群主和成员各接着自己到那一问的会话。"""
import asyncio
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ccim import agents, platform, registry, session


class MemberForkTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(registry, "HOME", tmp.name))
        self.agents = {"host": {"name": "群主", "base": "claude"}, "dev": {"name": "开发", "base": "claude"},
                       "cx": {"name": "小柯", "base": "codex"}}
        self.enterContext(patch.object(agents, "all_agents", return_value=self.agents))
        pf = self.pf = platform.Platform(tmp.name, {})
        pf.loop = asyncio.get_running_loop()
        pf.peers = SimpleNamespace(me={"id": "local"}, cache={}, agent_home=lambda a: "mac-b" if a == "far" else None)
        pf.channel = platform.WebChannel(tmp.name, {}, None, pf.handlers())
        pf.channel.platform = pf
        pf.channel.on_answer = lambda cid: None
        self.log = pf.channel.logs
        self.calls, self.n = [], 0
        test = self

        def submit(chat, task, *args):
            """假装真的答了：子会话里记下回答和它的位置。"""
            test.calls.append((chat, str(task)))
            test.n += 1
            sid = chat.session_id or f"new-{test.n}"
            key = registry.sid_key(chat.b.entry.get("agent") or "claude")
            chat.b.save(chat.chat_id, **{key: sid})
            chat.session_id = sid
            text = f"答{test.n}"
            test.log.append(chat.chat_id, {"type": "answer", "text": text, "state": "done", "job": getattr(task, "job", None),
                                           "fork": {"sid": sid, **({"at": f"p{test.n}"} if key == "session_id" else {})}})
            if hasattr(task, "finish"):
                task.finish("ok", text)
            return 0

        self.enterContext(patch.object(session.Chat, "submit", submit))
        pf.store.write({"g": {"type": "p2p", "agent": "host", "members": ["dev", "cx"], "title": "原来的群", "note": "说中文", "note_at": 1.0,
                              "session_id": "main", "cwd": tmp.name}})
        self._host("h1", "先说说", "群主一答", "H1")

    def _host(self, qid, q, a, at):
        self.log.append("g", {"type": "user", "id": qid, "text": q})
        if a:
            self.log.append("g", {"type": "answer", "text": a, "state": "done", "fork": {"sid": "main", "at": at}})

    async def ask(self, cid, text, *to, **kw):
        await self.pf.mentions.send(cid, text, list(to), **kw)
        await asyncio.gather(*self.pf.background)
        return [r for r in self.log.read(cid) if r["type"] == "mention"][-1]

    def meta(self, cid):
        return self.pf.chats().get(cid)

    async def test_fork_from_member(self):
        one = await self.ask("g", "第一问", "dev")
        two = await self.ask("g", "第二问", "dev")
        self._host("h2", "再说说", "群主二答", "H2")
        new = self.pf.fork_chat("g", None, mention=one["id"])["id"]
        m, sub = self.meta(new), f"m-{new}-dev"
        self.assertEqual((m["agent"], m["members"], m["parent"], m["note"]), ("host", ["dev", "cx"], "g", "说中文"))
        self.assertEqual((m["fork_from"], m["fork_at"]), ("main", "H1"))
        self.assertEqual([r["text"] for r in self.log.read(new)], ["先说说", "群主一答", "第一问", one["text"]])
        s = self.meta(sub)
        self.assertEqual((s["fork_from"], s["fork_at"], s["mention_of"]), (one["node"]["sid"], one["node"]["at"], new))
        self.assertEqual([r["text"] for r in self.log.read(sub)], ["第一问", one["text"]])     # 它自己的记录也只到那一问
        self.assertEqual([(f["uuid"], f["row"]) for f in self.pf._forks_of("g")], [(None, one["at"])])
        # 第一次 @：接着自己的会话，说明是分出来的；看过的不重复带，原来的群不受影响
        before = len(self.log.read("g"))
        await self.ask(new, "接着说", "dev")
        chat, prompt = self.calls[-1]
        self.assertEqual((chat.chat_id, chat.fork_from, chat.fork_at), (sub, one["node"]["sid"], one["node"]["at"]))
        self.assertIn("从「原来的群」分出来", prompt)
        self.assertNotIn("第一问", prompt)
        self.assertNotIn("第二问", prompt)
        self.assertEqual(len(self.log.read("g")), before)
        await self.ask(new, "再接着", "dev")
        self.assertNotIn("分出来", self.calls[-1][1])                                         # 只说一次
        self.assertNotIn("member_fork", self.meta(new))
        # 每次点都另开一个；分出来的群里还能再分
        two_new = self.pf.fork_chat("g", None, mention=two["id"])["id"]
        self.assertEqual(self.meta(f"m-{two_new}-dev")["fork_at"], two["node"]["at"])
        row = next(r for r in self.log.read(new) if r["type"] == "mention")
        again = self.pf.fork_chat(new, None, mention=row["id"])["id"]
        self.assertEqual(self.meta(f"m-{again}-dev")["fork_at"], one["node"]["at"])

    async def test_old_record_without_node(self):
        one = await self.ask("g", "第一问", "dev")
        await self.ask("g", "第二问", "dev")
        rows = self.log.read("g")
        for r in rows:
            r.pop("node", None)
        self.log._rewrite("g", rows)
        new = self.pf.fork_chat("g", None, mention=one["id"])["id"]
        self.assertEqual(self.meta(f"m-{new}-dev")["fork_at"], one["node"]["at"])               # 去它自己的记录里找

    async def test_text_when_session_cannot_follow(self):
        """Codex 不能从中间分；在自己副本里干活的、别的电脑上的不接会话：第一次 @ 时把之前的问答写给它。"""
        one = await self.ask("g", "第一问", "cx")
        await self.ask("g", "第二问", "cx")
        new = self.pf.fork_chat("g", None, mention=one["id"])["id"]
        await self.ask(new, "接着说", "cx")
        chat, prompt = self.calls[-1]
        self.assertIsNone(chat.fork_from)
        self.assertIn("问你的：第一问\n你答的：" + one["text"], prompt)
        self.assertNotIn("第二问", prompt)
        await self.ask(new, "再接着", "cx")
        self.assertNotIn("你答的", self.calls[-1][1])

        r = await self.ask("g", "在副本里做", "dev")
        chats = self.pf.chats()
        chats["m-g-dev"]["work_root"] = "/repo"
        self.pf.store.write(chats)
        new = self.pf.fork_chat("g", None, mention=r["id"])["id"]
        self.assertNotIn(f"m-{new}-dev", self.pf.chats())
        await self.ask(new, "接着说", "dev")
        self.assertIn("你答的：" + r["text"], self.calls[-1][1])

        self.log.append("g", {"type": "user", "id": "f1", "text": "远处的", "to": ["far"]})
        self.log.append("g", {"type": "mention", "id": "f1:far", "msg": "f1", "agent": "far", "chat": "m-g-far", "machine": "mac-b", "state": "done", "text": "远答"})
        new = self.pf.fork_chat("g", None, mention="f1:far")["id"]
        self.assertEqual(self.meta(new)["member_fork"]["far"], "text")

    async def test_codex_whole_session(self):
        """Codex 后面没再问过：接整个会话；分出来以后原来那边又问过，改成写文字。"""
        one = await self.ask("g", "第一问", "cx")
        sid = self.meta("m-g-cx")["codex_session_id"]
        for more in (False, True):
            new = self.pf.fork_chat("g", None, mention=one["id"])["id"]
            self.assertEqual(self.meta(f"m-{new}-cx")["fork_from"], sid)
            if more:
                await self.ask("g", "第二问", "cx")
            await self.ask(new, "接着说", "cx")
            chat, prompt = self.calls[-1]
            self.assertEqual((chat.fork_from, "你答的" in prompt), (None, True) if more else (sid, False))
            self.assertNotIn("第二问", prompt)

    async def test_fork_from_host_keeps_member_memory(self):
        one = await self.ask("g", "第一问", "dev")
        self._host("h2", "再说说", "群主二答", "H2")
        rows = self.log.read("g")
        new = self.pf.fork_chat("g", len(rows) - 1)["id"]
        self.assertEqual(self.meta(f"m-{new}-dev")["fork_at"], one["node"]["at"])

    async def test_host_still_working(self):
        """群主干活时让成员做了一件事、自己还没答完：能分；群主在新群里知道用户最后问的是什么。"""
        self._host("h2", "做个大的", None, None)
        r = await self.ask("g", "帮我做一块", "dev", by="host")
        chats = self.pf.chats()
        chats["g"]["busy"] = True
        self.pf.store.write(chats)
        new = self.pf.fork_chat("g", None, mention=r["id"])["id"]
        self.assertEqual(self.meta(new)["fork_at"], "H1")
        note = self.pf._fork_note(new, self.pf.meta(new))
        self.assertIn("那时你还没答完：）\n做个大的", note)
        # 从群主答完的回答分的没有这句
        self._host("h3", "好了吗", "好了", "H3")
        chats = self.pf.chats()
        chats["g"].pop("busy")
        self.pf.store.write(chats)
        new = self.pf.fork_chat("g", len(self.log.read("g")) - 1)["id"]
        self.assertNotIn("还没答完", self.pf._fork_note(new, self.pf.meta(new)))

    async def test_joined_and_report(self):
        one = await self.ask("g", "第一问", "dev")
        self.log.append("g", {"type": "user", "id": "j1", "text": "补充一句", "to": ["dev"]})
        self.log.append("g", {"type": "mention", "id": one["id"], "joined": ["j1"]})
        self.log.append("g", {"type": "user", "id": "x", "text": "后来的"})
        new = self.pf.fork_chat("g", None, mention=one["id"])["id"]
        self.assertEqual([r["text"] for r in self.log.read(new) if r["type"] == "user"], ["先说说", "第一问", "补充一句"])
        # 派出去的活做完来汇报的那条，前面没有问题
        self.log.append("g", {"type": "mention", "id": "r-1:dev", "msg": "r-1", "agent": "dev", "chat": "m-g-dev", "state": "done", "text": "汇报", "report": True})
        self.log.append("g", {"type": "user", "id": "y", "text": "更后来的"})
        new = self.pf.fork_chat("g", None, mention="r-1:dev")["id"]
        texts = [r["text"] for r in self.log.read(new)]
        self.assertEqual(texts[-2:], ["后来的", "汇报"])

    async def test_private_chat_before_first_mention(self):
        """分出来的群里还没 @ 过它，直接点「单独聊」：也接着它的会话。"""
        one = await self.ask("g", "第一问", "dev")
        new = self.pf.fork_chat("g", None, mention=one["id"])["id"]
        solo = self.pf.split_sub(f"m-{new}-dev")
        self.assertEqual((self.meta(solo)["fork_from"], self.meta(solo)["fork_at"]), (one["node"]["sid"], one["node"]["at"]))
        self.assertEqual([r["text"] for r in self.log.read(solo)], ["第一问", one["text"]])

    async def test_not_done(self):
        self.log.append("g", {"type": "mention", "id": "u9:dev", "msg": "u9", "agent": "dev", "chat": "m-g-dev", "state": "stopped", "text": "一半"})
        with self.assertRaises(platform.Problem):
            self.pf.fork_chat("g", None, mention="u9:dev")


if __name__ == "__main__":
    unittest.main()
