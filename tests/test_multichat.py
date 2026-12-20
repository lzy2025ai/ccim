"""临时对话多选。保留真实的子会话、日志和任务调度，只替换最后调用模型的一步。"""
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ccim import agents, multichat, platform, registry, session

OPUS = {"base": "claude", "model": "opus"}
SONNET = {"base": "claude", "model": "sonnet"}
WRITER = {"agent": "writer"}


class MultiChatTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(registry, "HOME", tmp.name))
        self.enterContext(patch.object(agents, "all_agents", return_value={
            "writer": {"name": "作者", "role": "作者", **OPUS}}))
        pf = self.pf = platform.Platform(tmp.name, {})
        pf.loop = asyncio.get_running_loop()
        pf.peers = SimpleNamespace(me={"id": "local"}, cache={})
        pf.channel = platform.WebChannel(tmp.name, {}, None, pf.handlers())
        pf.channel.platform = pf
        pf.channel.on_answer = lambda cid: None
        pf.store.write({"t": {"type": "p2p", "temp": OPUS}, "other": {"type": "p2p", "temp": SONNET}})
        self.log = pf.channel.logs
        self.calls = []

        def submit(chat, task):
            self.calls.append((chat, str(task)))
            task.finish("ok", "答案 " + chat.chat_id)

        self.enterContext(patch.object(session.Chat, "submit", submit))

    async def send(self, targets, **kw):
        out = await multichat.send(self.pf, dict(id="t", targets=targets, **kw))
        await asyncio.gather(*self.pf.background)
        return out

    async def test_independent_and_follow(self):
        out = await self.send([OPUS, SONNET, WRITER], text="https://example.org/video")
        subs = out["chats"]
        self.assertEqual(len(set(subs)), 3)
        self.assertEqual(len({chat.b.path for chat, _ in self.calls}), 3)
        self.assertEqual([chat.b.entry["model"] for chat, _ in self.calls], ["opus", "sonnet", "opus"])
        self.assertEqual(self.pf.meta(subs[2])["agent"], "writer")
        for chat, prompt in self.calls:
            self.assertIn("example.org/video", prompt)
            self.assertNotIn("ask_agent", {tool.name for tool in chat._tool_list()})
        rows = self.log.read("t")
        self.assertEqual([r["type"] for r in rows], ["user"] + ["mention"] * 3)
        self.assertTrue(all(r["state"] == "done" and "elapsed" in r for r in rows[1:]))
        self.assertEqual(self.pf.mentions.unseen("t"), "")
        await self.send([{"sub": subs[1]}], text="细说")
        self.assertEqual(self.calls[-1][0].chat_id, subs[1])
        self.assertEqual([len(self.log.read(sub)) for sub in subs], [1, 2, 1])
        more = await self.send([{"sub": s} for s in subs], text="分别举例")
        self.assertEqual(more["chats"], subs)
        self.assertNotIn("答案", self.calls[-1][1])

    async def test_append_with_attachment(self):
        path = Path(registry.pdir(self.pf.home), "uploads", "video.txt")
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text("example")
        out = await self.send([OPUS, SONNET], text="请看", files=[dict(key=str(path), name=path.name)])
        await self.send([WRITER], append=out["id"], text="不该转发")
        prompt = self.calls[-1][1]
        self.assertIn(str(path), prompt)
        self.assertIn("请看", prompt)
        self.assertNotIn("答案", prompt)
        self.assertNotIn("不该转发", prompt)
        with self.assertRaises(ValueError):
            await self.send([OPUS], append=out["id"])

    async def test_append_normal_and_seed_once(self):
        self.log.append("t", dict(type="user", id="u1", text="原问题", asked_model=SONNET))
        self.log.append("t", dict(type="answer", text="原答"))
        self.log.append("t", dict(type="user", id="u2", text="另一题"))
        await self.send([OPUS, WRITER], append="u1")
        records = [r for r in self.log.read("t") if r.get("original")]
        self.assertEqual(len(records), 1)
        self.assertNotIn("原答", self.calls[0][1])
        target = {"sub": records[0]["original"]["chat"]}
        await self.send([target], text="为什么")
        self.assertIn("原答", self.calls[-1][1])
        self.assertNotIn("另一题", self.calls[-1][1])
        await self.send([target], text="继续")
        self.assertNotIn("原答", self.calls[-1][1])

    async def test_validate_before_write(self):
        for targets in ([OPUS], [OPUS, OPUS], [OPUS, {"agent": "gone"}], [OPUS, {"sub": "other"}], [OPUS]*7):
            with self.assertRaises(ValueError):
                await self.send(targets, text="拒绝")
        with self.assertRaises(ValueError):
            await multichat.send(self.pf, dict(id="t", text="拒绝", targets=[OPUS, SONNET]), "guest")
        self.assertEqual(set(self.pf.chats()), {"t", "other"})
        self.assertEqual(self.log.read("t"), [])
        sub = (await self.send([OPUS, SONNET], text="问题"))["chats"][0]
        with self.assertRaises(ValueError):
            await multichat.send(self.pf, dict(id="other", text="跨对话", targets=[{"sub": sub}]))

    async def test_partial_failure(self):
        def submit(chat, task):
            task.finish({"opus": "error", "sonnet": "stopped"}.get(chat.b.entry["model"], "ok"), "结果")

        with patch.object(session.Chat, "submit", submit):
            await self.send([OPUS, SONNET, {"base": "codex", "model": "gpt-5.4"}], text="问题")
        self.assertEqual([r["state"] for r in self.log.read("t")[1:]], ["error", "stopped", "done"])
        self.assertFalse(self.pf.mentions.running)
