"""Claude Code 自动换了模型回答时标出来（#882）：识别换模型的事件、兜底比较回答的模型，网页记在回答上、
对话状态里一直标着，飞书 / 微信在回答末尾附一句。不跑真实对话。"""
import asyncio
import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage, TextBlock

from ccim import registry
from ccim.session import Chat, same_model, swap_text

# 照真实对话记录里的那条事件写的（SDK 流里字段是下划线命名）
REFUSAL = {
    "type": "system", "subtype": "model_refusal_fallback",
    "content": "Sonnet 5.5's safeguards flagged this session. ... Sonnet 5 is answering instead, or you can edit and retry "
               "with Sonnet 5.5.\n\nDetails: `[cyber]`",
    "trigger": "refusal", "direction": "retry", "scope": "session",
    "original_model": "claude-sonnet-5-5", "fallback_model": "claude-sonnet-5",
    "request_id": "req_x", "api_refusal_category": "cyber", "retracted_message_uuids": [],
    "refused_user_message_uuid": "u1", "uuid": "e1", "session_id": "s1",
}
WANT, BY = "claude-sonnet-5-5", "claude-sonnet-5"


def init(model):
    return SystemMessage(subtype="init", data={"type": "system", "subtype": "init", "session_id": "s1", "model": model})


def answer(model, text="好的"):
    return AssistantMessage(content=[TextBlock(text)], model=model)


def done(text="好的"):
    return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                         session_id="s1", result=text)


class FakeChannel:
    cards = False

    def __init__(self, live):
        self.live = live
        self.sent, self.snaps = [], []

    async def progress(self, cid, snap):
        self.snaps.append(snap)

    async def typing(self, cid, on):
        pass

    async def send_text(self, cid, text, reply_to=None, uid=None):
        self.sent.append(text)


class FakeClient:
    def __init__(self, chat):
        self.chat, self.next = chat, []

    async def query(self, prompt):
        for m in self.next.pop(0):
            await self.chat.inbox.put(m)

    async def get_server_info(self):
        return {}

    async def disconnect(self):
        pass


def make_chat(live=True):
    store = {}
    b = SimpleNamespace(entry={}, home="/x", app_translate=lambda cid: None, path="/tmp", channel=FakeChannel(live),
                        saved=lambda cid: store.get(cid, {}),
                        save=lambda cid, **kw: store.setdefault(cid, {}).update(kw))
    c = object.__new__(Chat)
    c.b, c.chat_id, c.chat_type, c.agent = b, "w-1", "p2p", "claude"
    c.perm, c.perm_once, c.turn_free, c.allow_once = None, True, False, []
    c.session_id, c.turn, c.snapping, c.snap_s = "s1", None, None, None
    c.stopping = c.skipping = c.limited = False
    c.parked, c.plain_error, c.current = [], False, None
    c.held, c.inbox, c.tasks, c.tail, c.pump = None, asyncio.Queue(), {}, None, None
    c.client = FakeClient(c)
    c.turns = []
    real_finish = c._finish

    async def finish(t, result, error, reply_to):
        c.turns.append(t)
        await real_finish(t, result, error, reply_to)

    async def nothing(*a, **k):
        pass
    c._finish, c._context, c._deliver = finish, nothing, lambda a, r: b.channel.send_text(c.chat_id, a, r)
    return c, store


class SwapTests(unittest.IsolatedAsyncioTestCase):
    async def turn(self, c, *msgs):
        c.client.next.append(list(msgs))
        await asyncio.wait_for(c._turn("你好", None), 5)
        return c.turns[-1]

    async def test_refusal_fallback_marks_turn_and_stays(self):
        c, store = make_chat()
        t = await self.turn(c, init(WANT), SystemMessage(subtype="model_refusal_fallback", data=REFUSAL), answer(BY), done())
        self.assertEqual(t.answered, {"want": WANT, "by": BY})
        self.assertEqual(store["w-1"]["swap"], {"want": WANT, "by": BY})
        self.assertEqual(c.b.channel.snaps[-1]["swap"], {"want": WANT, "by": BY})   # 网页：记在这条回答上
        self.assertEqual(c.b.channel.sent[-1], "好的")                              # 网页的回答正文不加字
        # 整个会话换了：下一轮没有事件、init 也报的是替补，照样标着
        t = await self.turn(c, init(BY), answer(BY), done())
        self.assertEqual(t.answered, {"want": WANT, "by": BY})
        self.assertEqual(store["w-1"]["swap"], {"want": WANT, "by": BY})

    async def test_reconnect_back_to_original_clears(self):
        c, store = make_chat()
        await self.turn(c, init(WANT), SystemMessage(subtype="model_refusal_fallback", data=REFUSAL), answer(BY), done())
        client = c.client
        await c._disconnect()
        c.client = client
        t = await self.turn(c, init(WANT), answer(WANT), done())
        self.assertIsNone(t.answered)
        self.assertIsNone(store["w-1"]["swap"])
        self.assertNotIn("swap", c.b.channel.snaps[-1])

    async def test_turn_scoped_fallback(self):
        c, store = make_chat()
        ev = {"subtype": "model_fallback", "trigger": "overloaded", "original_model": "claude-opus-5-5",
              "fallback_model": "claude-sonnet-5-5"}
        t = await self.turn(c, init("claude-opus-5-5[1m]"), SystemMessage(subtype="model_fallback", data=ev),
                            answer("claude-sonnet-5-5"), done())
        self.assertEqual(t.answered, {"want": "claude-opus-5-5", "by": "claude-sonnet-5-5"})
        t = await self.turn(c, answer("claude-opus-5-5"), done())         # 只管那一轮，下一轮回到原来的
        self.assertIsNone(t.answered)
        self.assertIsNone(store["w-1"]["swap"])

    async def test_subagent_fallback_ignored(self):
        c, store = make_chat()
        t = await self.turn(c, init(WANT), SystemMessage(subtype="model_refusal_fallback", data=dict(REFUSAL, scope="local")),
                            answer(WANT), done())
        self.assertIsNone(t.answered)
        self.assertNotIn("swap", store.get("w-1", {}))

    async def test_model_mismatch_without_event(self):
        c, store = make_chat()
        t = await self.turn(c, init(WANT), answer(BY), done())
        self.assertEqual(t.answered, {"want": WANT, "by": BY})
        t = await self.turn(c, init(WANT), answer(WANT + "-20261201"), done())   # 带日期的是同一个
        self.assertIsNone(t.answered)

    async def test_synthetic_ignored(self):
        c, _ = make_chat()
        t = await self.turn(c, init(WANT), answer(WANT), answer("<synthetic>", "x"), done())
        self.assertIsNone(t.answered)

    async def test_feishu_gets_note_at_end(self):
        c, _ = make_chat(live=False)
        await self.turn(c, init(WANT), SystemMessage(subtype="model_refusal_fallback", data=REFUSAL), answer(BY), done())
        self.assertEqual(c.b.channel.sent[-1], "好的\n\n这条由 Sonnet 5 回答（Sonnet 5.5 未接这轮）")

    async def test_changing_model_clears(self):
        c, store = make_chat()
        await self.turn(c, init(WANT), SystemMessage(subtype="model_refusal_fallback", data=REFUSAL), answer(BY), done())
        c.set(model="opus")
        self.assertIsNone(store["w-1"]["swap"])

    def test_helpers(self):
        self.assertTrue(same_model("claude-opus-5-5[1m]", "claude-opus-5-5"))
        self.assertFalse(same_model("claude-sonnet-5", "claude-sonnet-5-5"))
        self.assertEqual(swap_text({"want": "claude-opus-5-5", "by": "claude-sonnet-5-5"}),
                         "这条由 Sonnet 5.5 回答（Opus 5.5 未接这轮）")


class WebRecordTests(unittest.TestCase):
    """网页：回答记录带上 swap，对话详情里带上现在的 swap。"""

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
        h = os.path.join(home, ".ccim", "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18982}
        pf = self.pf = platform.Platform(h, entry)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        loop = self.loop = asyncio.new_event_loop()
        threading.Thread(target=loop.run_forever, daemon=True).start()
        self.addCleanup(loop.call_soon_threadsafe, loop.stop)
        pf.loop = loop

    def run_(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(10)

    def test_answer_record_and_chat_view(self):
        cid = self.pf.new_chat(temp={"dir": os.environ["HOME"]})
        sw = {"want": WANT, "by": BY}
        self.run_(self.pf.channel.progress(cid, {"state": "done", "steps": [], "said": [], "elapsed": 1.0, "swap": sw}))
        self.run_(self.pf.channel.send_text(cid, "好的"))
        rec = [r for r in self.pf.channel.logs.read(cid) if r.get("type") == "answer"][-1]
        self.assertEqual(rec["swap"], sw)
        self.pf._bridge(cid).save(cid, swap=sw)
        self.assertEqual(self.pf.chat_view(cid)["swap"], sw)
        self.pf._bridge(cid).save(cid, swap=None)
        self.assertIsNone(self.pf.chat_view(cid)["swap"])


if __name__ == "__main__":
    unittest.main()
