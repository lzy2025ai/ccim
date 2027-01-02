"""退回时群成员的会话一起退（#630）。不跑真实对话：submit 假装答了，rewind 只记下要接到哪。"""
import asyncio
import os
import re
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ccim import agents, platform, registry, session


class RewindMembersTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.realpath(tmp.name)
        self.enterContext(patch.object(registry, "HOME", self.dir))
        self.enterContext(patch.object(agents, "all_agents", return_value={
            "host": {"name": "群主", "base": "claude"}, "dev": {"name": "开发", "base": "claude"},
            "qa": {"name": "测试", "base": "claude"}, "cx": {"name": "小柯", "base": "codex"}}))
        pf = self.pf = platform.Platform(self.dir, {})
        pf.loop = asyncio.get_running_loop()
        pf.peers = SimpleNamespace(me={"id": "local"}, cache={}, agent_home=lambda a: None)
        pf.channel = platform.WebChannel(self.dir, {}, None, pf.handlers())
        pf.channel.platform = pf
        pf.channel.on_answer = lambda cid: None
        self.log = pf.channel.logs
        self.calls, self.back, self.n, self.failing = [], [], 0, None
        test = self

        def submit(chat, task, *args):
            test.calls.append((chat.chat_id, str(task)))
            test.n += 1
            sid = chat.session_id or f"s{test.n}"
            chat.session_id = sid
            chat.b.save(chat.chat_id, **{chat.SID_KEY: sid})
            state, text = test.failing or "done", f"答{test.n}"
            test.log.append(chat.chat_id, {"type": "answer", "text": text, "state": state, "prompt": f"q{test.n}", "job": getattr(task, "job", None),
                                           **({"fork": {"sid": sid, "at": f"p{test.n}"}} if state == "done" and chat.SID_KEY == "session_id" else {})})
            if hasattr(task, "finish"):
                task.finish("ok" if state == "done" else state, text)
            return 0

        async def rewind(chat, files_at, sid, at, dry=False, only_files=False):
            test.back.append((chat.chat_id, files_at, sid, at, "dry" if dry else "files" if only_files else "session"))
            if dry:
                return [os.path.join(chat.b.path, chat.chat_id + ".txt")]
            if not only_files:
                chat._attach(sid, at) if sid else chat._forget()

        self.enterContext(patch.object(session.Chat, "submit", submit))
        self.enterContext(patch.object(session.Chat, "rewind", rewind))
        pf.store.write({"g": {"type": "p2p", "agent": "host", "members": ["dev", "qa", "cx"], "title": "群", "cwd": self.dir}})

    async def ask(self, text, *to, fail=None):
        self.failing = fail
        if to:
            await self.pf.mentions.send("g", text, list(to))
            await asyncio.gather(*self.pf.background)
        else:
            await self.pf.send("g", text)
            await asyncio.sleep(0)
        self.failing = None
        rows = self.log.read("g")
        return max(i for i, r in enumerate(rows) if r["type"] == "user")

    def meta(self, cid):
        return self.pf.chats()[cid]

    def info(self, i):
        return self.pf.rewindable("g", self.log.read("g")).get(i)

    def texts(self, cid):
        return [r.get("text") for r in self.log.read(cid) if r["type"] in ("user", "answer", "mention")]

    async def test_back_to_earlier_answer(self):
        await self.ask("第一问", "dev")
        node = [r for r in self.log.read("g") if r["type"] == "mention"][-1]["node"]
        i = await self.ask("第二问", "dev")
        await self.ask("第三问", "dev")
        self.back.clear()
        r = await self.pf.rewind_chat("g", i, False)
        self.assertEqual(r["text"], "第二问")
        self.assertEqual(self.back, [("m-g-dev", None, node["sid"], node["at"], "session")])   # 群主没参与，不动它
        self.assertEqual(self.texts("g"), ["第一问", "答1"])
        self.assertEqual(self.texts("m-g-dev"), ["第一问", "答1"])
        self.assertIn(node["sid"], self.meta("m-g-dev")["left_sids"])
        first = self.log.read("g")[0]
        self.assertEqual((self.meta("g")["ctx_upto"]["dev"], self.meta("m-g-dev")["seen_upto"]), (first["at"], first["at"]))
        await self.ask("重新问", "dev")
        self.assertNotRegex(self.calls[-1][1], "第[一二三]问")

    async def test_first_turn_starts_over(self):
        """前面没答过的重新开始；带给它的群聊内容、群聊说明下次重新带上。"""
        await self.pf.send("g", "暗号是蓝鲸")
        chats = self.pf.chats()
        chats["g"].update(note="说中文", note_at=1.0, member_ctx={"dev": {"at": "1"}})
        self.pf.store.write(chats)
        i = await self.ask("暗号是什么", "dev", "qa")
        subs = [r["chat"] for r in self.log.read("g") if r["type"] == "mention"]
        await self.pf.rewind_chat("g", i, False)
        self.assertEqual(len(subs), 2)
        for sub in subs:
            self.assertIn((sub, None, None, None, "session"), self.back)
            self.assertIsNone(self.meta(sub).get("session_id"))
            self.assertEqual(self.log.read(sub), [])
        self.assertNotIn("dev", self.meta("g")["member_ctx"])
        await self.ask("再问", "dev")
        self.assertIn("暗号是蓝鲸", self.calls[-1][1])
        self.assertIn("说中文", self.calls[-1][1])
        self.assertNotIn("暗号是什么", self.calls[-1][1])

    async def test_failed_turns(self):
        """成员出错、停下的那轮也能退；退回到它之后的消息，接到更早答完的那份，没答完的问题下次补给它。"""
        await self.ask("第一问", "dev")
        node = [r for r in self.log.read("g") if r["type"] == "mention"][-1]["node"]
        for state in ("error", "stopped"):
            i = await self.ask("没做完的", "dev", fail=state)
            self.assertTrue(self.info(i))
        j = await self.ask("第三问", "dev")
        self.back.clear()
        await self.pf.rewind_chat("g", j, False)
        self.assertEqual(self.back, [("m-g-dev", None, node["sid"], node["at"], "session")])
        await self.ask("重新问", "dev")
        self.assertIn("没做完的", self.calls[-1][1])
        self.assertNotIn("第三问", self.calls[-1][1])

    async def test_host_failed_turn(self):
        """群主那一轮出错之后的消息也能退：接到更早的回答，出错那轮问的话补给它一次。"""
        await self.ask("第一问")
        await self.ask("出错的一问", fail="error")
        i = await self.ask("第三问")
        self.assertTrue(self.info(i))
        await self.pf.rewind_chat("g", i, False)
        self.assertEqual(self.back[-1], ("g", None, "s1", "p1", "session"))
        await self.ask("重新问")
        self.assertIn("出错的一问", self.calls[-1][1])
        self.assertNotIn("第三问", self.calls[-1][1])
        await self.ask("再问")
        self.assertNotIn("出错的一问", self.calls[-1][1])

    async def test_host_first_turn_failed(self):
        await self.ask("出错的一问", fail="error")
        i = await self.ask("第二问")
        await self.pf.rewind_chat("g", i, False)
        self.assertEqual(self.back[-1], ("g", None, None, None, "session"))

    async def test_done_without_position_stays_unrewindable(self):
        self.log.append("g", {"type": "user", "id": "a", "text": "老的"})
        self.log.append("g", {"type": "answer", "text": "老回答", "state": "done"})
        i = await self.ask("新的")
        self.assertIsNone(self.info(i))

    async def test_host_sees_member_answers_again(self):
        """群主看过的成员回答在撤掉的那轮里：下次重新带上。"""
        await self.ask("成员的事", "dev")
        i = await self.ask("你看呢")
        self.assertIn("成员的事", self.calls[-1][1])
        await self.pf.rewind_chat("g", i, False)
        await self.ask("再看看")
        self.assertIn("成员的事", self.calls[-1][1])

    async def test_codex_and_far(self):
        """Codex 之前答过的、别的电脑上的退不了，写明是谁；Codex 只有撤掉的这几轮时重新开始就行。"""
        i = await self.ask("第一问", "cx", "dev")
        cx, dev = [r["chat"] for r in self.log.read("g") if r["type"] == "mention"]
        self.assertNotIn("stuck", self.info(i))
        j = await self.ask("第二问", "cx", "dev")
        self.assertEqual(self.info(j)["stuck"], ["小柯"])
        self.back.clear()
        await self.pf.rewind_chat("g", j, False)
        self.assertEqual([b[0] for b in self.back], [dev])
        self.assertTrue(self.meta(cx)["codex_session_id"])
        self.log.append("g", {"type": "user", "id": "f1", "text": "远处的", "to": ["far"]})
        self.log.append("g", {"type": "mention", "id": "f1:far", "msg": "f1", "agent": "far", "chat": "m-g-far", "machine": "mac-b",
                              "state": "done", "text": "远答"})
        self.pf.peers.cache = {"mac-b": {"agents": [{"id": "far", "name": "远处"}]}}
        self.assertEqual(self.info(len(self.log.read("g")) - 2)["stuck"], ["远处"])
        self.back.clear()
        await self.pf.rewind_chat("g", i, False)
        self.assertEqual({b[:4] for b in self.back}, {(cx, None, None, None), (dev, None, None, None)})

    async def test_busy_member(self):
        i = await self.ask("第一问", "dev")
        self.pf.mentions.running.add("u-x:dev")
        self.pf.mentions.where["u-x:dev"] = ("g", "dev", "m-g-dev")
        with self.assertRaisesRegex(platform.Problem, "先停下"):
            await self.pf.rewind_chat("g", i, False)
        self.assertEqual(await self.pf.rewind_preview("g", i), {"files": []})
        self.assertTrue(self.log.read("g"))

    async def test_joined(self):
        """补充进它那一轮的话被撤：那份回答答的是两句合起来的，一起撤，会话退到那一轮之前。"""
        await self.ask("第一问", "dev")
        node = [r for r in self.log.read("g") if r["type"] == "mention"][-1]["node"]
        await self.ask("第二问", "dev")
        rid = self.log.read("g")[-1]["id"]
        self.log.append("g", {"type": "user", "id": "j1", "text": "补充一句", "to": ["dev"]})
        self.log.append("g", {"type": "mention", "id": rid, "joined": ["j1"]})
        self.back.clear()
        await self.pf.rewind_chat("g", len(self.log.read("g")) - 1, False)
        self.assertEqual(self.back, [("m-g-dev", None, node["sid"], node["at"], "session")])
        self.assertEqual(self.texts("g"), ["第一问", "答1", "第二问"])
        self.assertEqual(self.texts("m-g-dev"), ["第一问", "答1"])

    async def test_queued_question_in_own_log(self):
        """排队的那句在前一轮答完之前就记进它自己的记录：退回到它时只撤它，前一轮的回答留下。"""
        for r in ({"type": "user", "id": "a", "text": "一", "to": ["dev"], "at": 1}, {"type": "mention", "id": "a:dev", "msg": "a", "agent": "dev", "chat": "m-g-dev",
                  "state": "done", "text": "答一", "at": 1.1, "done_at": 5, "elapsed": 4, "node": {"sid": "S", "at": "P"}},
                  {"type": "user", "id": "b", "text": "二", "to": ["dev"], "at": 2}, {"type": "mention", "id": "b:dev", "msg": "b", "agent": "dev", "chat": "m-g-dev",
                  "state": "done", "text": "答二", "at": 2.1, "done_at": 9, "elapsed": 4, "node": {"sid": "S", "at": "P2"}}):
            self.log.append("g", r)
        chats = self.pf.chats()
        chats["m-g-dev"] = {"type": "p2p", "agent": "dev", "mention_of": "g", "session_id": "S"}
        self.pf.store.write(chats)
        for t, x, at in (("user", "一", 1.2), ("user", "二", 2.2), ("answer", "答一", 4.9), ("answer", "答二", 8.9)):
            self.log.append("m-g-dev", {"type": t, "text": x, "at": at})
        await self.pf.rewind_chat("g", 2, False)
        self.assertEqual(self.back, [("m-g-dev", None, "S", "P", "session")])
        self.assertEqual(self.texts("m-g-dev"), ["一", "答一"])

    async def test_files(self):
        """成员改的文件也列出来、一起恢复，先恢复文件再动会话；后改的先恢复。"""
        await self.ask("零")
        i = await self.ask("一", "dev")
        await self.ask("二")
        self.assertTrue(self.info(i)["files"])
        self.assertEqual(await self.pf.rewind_preview("g", i), {"files": ["g.txt", "m-g-dev.txt"]})
        self.back.clear()
        await self.pf.rewind_chat("g", i, True)
        self.assertEqual([(b[0], b[1], b[4]) for b in self.back],
                         [("g", "q3", "files"), ("m-g-dev", "q2", "files"), ("m-g-dev", None, "session"), ("g", None, "session")])

    async def test_files_in_own_copies(self):
        """几个成员各自的副本里有同名文件：写明是谁的。"""
        i = await self.ask("并行做", "dev", "qa")
        chats = self.pf.chats()
        for k, m in chats.items():
            if m.get("work_root"):
                m["cwd"] = os.path.join(tempfile.gettempdir(), "copy-" + m["agent"])
        self.pf.store.write(chats)
        with patch.object(self.pf, "_bridge", lambda cid: SimpleNamespace(
                path=self.pf.meta(cid).get("cwd"), chat=lambda c, t: SimpleNamespace(rewind=lambda *a, **kw: self._one(c)))):
            self.assertEqual(await self.pf.rewind_preview("g", i), {"files": ["a.txt（开发）", "a.txt（测试）"]})

    async def _one(self, cid):
        return [os.path.join(self.pf.meta(cid)["cwd"], "a.txt")]

    async def test_same_file_by_two(self):
        """两人都改过同一个文件：以最早动它的那个恢复出来的为准，和谁先参与无关。"""
        from ccim import rewind
        f = os.path.join(self.dir, "x.txt")
        old = {"g": "原来的", "m-g-dev": "群主改过的"}

        def chat(cid):
            async def go(*a, **kw):
                with open(f, "w") as fh:
                    fh.write(old[cid])
            return SimpleNamespace(rewind=go)
        self.pf._bridge = lambda cid: SimpleNamespace(chat=lambda c, t: chat(c))
        await rewind.restore(self.pf, [{"chat": "g", "files_at": "a", "since": 2, "touched": {f: 3}},
                                       {"chat": "m-g-dev", "files_at": "b", "since": 1, "touched": {f: 4}}])
        with open(f) as fh:
            self.assertEqual(fh.read(), "原来的")

    async def test_own_copy(self):
        """撤掉的那句给它开的副本：之后接着用之前的会话。"""
        await self.ask("第一问", "dev")
        chats = self.pf.chats()
        chats["m-g-task-1-dev"] = {"type": "p2p", "agent": "dev", "mention_of": "g", "work_root": self.dir, "session_id": "W"}
        chats["g"]["work_members"] = {"dev": "m-g-task-1-dev"}
        self.pf.store.write(chats)
        i = await self.ask("并行做", "dev")
        self.assertEqual(self.calls[-1][0], "m-g-task-1-dev")
        await self.pf.rewind_chat("g", i, False)
        self.assertNotIn("dev", self.meta("g")["work_members"])
        await self.ask("重新做", "dev")
        self.assertEqual(self.calls[-1][0], "m-g-dev")


class RewindPageTest(unittest.TestCase):
    """网页：成员的回答（不管答没答完）到了都重新算哪些能退；有人在答时不给按钮。"""

    def setUp(self):
        with open(os.path.join(os.path.dirname(platform.__file__), "web.html"), encoding="utf-8") as f:
            self.page = f.read()

    def test_recompute(self):
        line = next(x for x in self.page.splitlines() if "rewindSoon()" in x and "ev.type" in x)
        self.assertRegex(line, re.escape('ev.type === "mention" && rec.state && rec.state !== "queued"'))

    def test_hidden_while_answering(self):
        line = next(x for x in self.page.splitlines() if "退回到这里</button>" in x)
        self.assertIn('x.type === "mention" && x.state === "queued"', line)


if __name__ == "__main__":
    unittest.main()
