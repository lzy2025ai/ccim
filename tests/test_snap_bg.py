"""这一轮开始前的快照放后台拍（#835）：消息先发出去，工具调用和收尾等快照拍完；快照失败、出错不卡住。不跑真实对话。"""
import asyncio
import time
import unittest
from types import SimpleNamespace

from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

from ccim.codex import CodexChat
from ccim.session import Chat

SNAP = 0.3


class FakeChannel:
    cards = False
    live = False

    def __init__(self, fail=False):
        self.fail = fail
        self.snapped = None                   # 快照拍完的时刻

    async def turn_begin(self, chat_id):
        await asyncio.sleep(SNAP)
        if self.fail:
            raise RuntimeError("git 出错")
        self.snapped = time.monotonic()

    async def typing(self, chat_id, on):
        pass


class FakeClient:
    def __init__(self, chat):
        self.chat, self.sent = chat, None

    async def query(self, prompt):
        self.sent = time.monotonic()
        await self.chat.inbox.put(AssistantMessage(content=[TextBlock("好的")], model="m"))
        await self.chat.inbox.put(ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                                                num_turns=1, session_id="s1", result="好的"))


def make_chat(cls=Chat, fail=False):
    store = {}
    b = SimpleNamespace(entry={}, home="/x", app_translate=lambda cid: None, path="/tmp", channel=FakeChannel(fail),
                        saved=lambda cid: store.get(cid, {}),
                        save=lambda cid, **kw: store.setdefault(cid, {}).update(kw))
    c = object.__new__(cls)
    c.b, c.chat_id, c.chat_type = b, "w-1", "p2p"
    c.perm, c.perm_once, c.turn_free, c.allow_once = None, True, False, []
    c.session_id, c.turn, c.snapping, c.snap_s = "s1", None, None, None
    c.stopping = c.skipping = False
    c.current = None
    c.held, c.inbox, c.tasks, c.tail = None, asyncio.Queue(), {}, None
    c.client = FakeClient(c)
    c.finished = []

    async def finish(t, result, error, reply_to):
        c.finished.append((result, error, b.channel.snapped, time.monotonic()))

    async def nothing(*a, **k):
        pass
    c._finish, c._context = finish, nothing
    return c


class SnapBgTests(unittest.IsolatedAsyncioTestCase):
    async def test_message_goes_out_before_snapshot_and_finish_waits(self):
        c = make_chat()
        await c._turn("你好", None)
        result, error, snapped, at = c.finished[0]
        self.assertEqual((result, error), ("好的", None))
        self.assertIsNotNone(snapped)
        self.assertLess(c.client.sent, snapped)           # 没等快照就发出去了
        self.assertGreaterEqual(at, snapped)              # 收尾时快照已经拍完
        self.assertGreaterEqual(c.snap_s, SNAP - 0.05)

    async def test_tool_call_waits_for_snapshot(self):
        c = make_chat()
        c.snapping = asyncio.create_task(c._snap_begin(c.b.channel.turn_begin))
        t0 = time.monotonic()
        await c._pre_tool({"tool_name": "Read", "tool_input": {"file_path": "/tmp/x"}}, "t1", None)
        self.assertIsNotNone(c.b.channel.snapped)
        self.assertGreaterEqual(time.monotonic() - t0, SNAP - 0.05)
        t0 = time.monotonic()                             # 拍完之后的工具调用不再等
        await c._pre_tool({"tool_name": "Read", "tool_input": {"file_path": "/tmp/y"}}, "t2", None)
        self.assertLess(time.monotonic() - t0, 0.05)

    async def test_hook_cancelled_does_not_cancel_snapshot(self):
        c = make_chat()
        c.snapping = asyncio.create_task(c._snap_begin(c.b.channel.turn_begin))
        hook = asyncio.create_task(c._pre_tool({"tool_name": "Read", "tool_input": {}}, "t1", None))
        await asyncio.sleep(0.05)
        hook.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await hook
        await c.snapping
        self.assertIsNotNone(c.b.channel.snapped)

    async def test_snapshot_failure_does_not_block_turn(self):
        c = make_chat(fail=True)
        with self.assertLogs("ccim.session", "WARNING"):
            await asyncio.wait_for(c._turn("你好", None), 5)
        self.assertEqual(c.finished[0][:3], ("好的", None, None))

    async def test_turn_error_cancels_pending_snapshot(self):
        c = make_chat()

        async def broken():
            raise RuntimeError("连不上")
        c._connect = broken
        c.client = None
        with self.assertRaises(RuntimeError):
            await asyncio.wait_for(c._turn("你好", None), 5)
        self.assertIsNone(c.snapping)
        await asyncio.sleep(SNAP + 0.1)
        self.assertIsNone(c.b.channel.snapped)            # 取消了，不会过后再写进来
        await c._snap_ready()                             # 之后的工具调用不受影响

    async def test_codex_still_waits_before_starting(self):
        c = make_chat(CodexChat)
        seen = []

        async def inner(prompt, reply_to):
            seen.append(c.b.channel.snapped)
        c._turn_inner = inner
        await c._turn("你好", None)
        self.assertIsNotNone(seen[0])


if __name__ == "__main__":
    unittest.main()
