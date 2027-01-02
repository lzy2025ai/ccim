"""一轮收尾的先后（#939）：上下文占用等这一轮完全收尾再取，排着消息时不取；/stop 只清排队的消息，排着的重置、接入、退回留着。
不连真实会话：一轮本身、取占用都换成假的，跑真的 worker 循环。"""
import asyncio
import unittest
from types import SimpleNamespace

from ccim import session
from ccim.codex import CodexChat
from ccim.session import ATTACH, RESET, REWIND, Chat, Task


def make_chat(cls=Chat):
    store, log = {}, []
    b = SimpleNamespace(home="/x", entry={}, path="/tmp", channel=SimpleNamespace(),
                        saved=lambda cid: store.get(cid, {}),
                        save=lambda cid, **kw: store.setdefault(cid, {}).update(kw),
                        caffeinate=SimpleNamespace(acquire=lambda: None, release=lambda: None))
    c = object.__new__(cls)
    c.b, c.chat_id, c.chat_type, c.log = b, "w-1", "p2p", log
    c.queue, c.inbox, c.client, c.worker = asyncio.Queue(), None, None, None
    c.turn = c.current = c.outcome = c.as_fence = None
    c.stopping = c.skipping = c.limited = c.reconnect = False
    c.parked, c.tasks = [], {}

    async def turn(prompt, reply_to):
        c.turn = object()
        log.append(("turn", str(prompt)))
        c.outcome = ("ok", "答：" + str(prompt))

    async def context():
        log.append(("context", c.turn is None, c.current is None))

    async def nothing(*a, **k):
        pass

    async def interrupt():
        return True

    c._turn, c._context, c._unreact, c._disconnect, c._interrupt = turn, context, nothing, nothing, interrupt
    c._guest = lambda: None
    c._eff = lambda fence: None
    c._stale = lambda: False
    return c


async def run_until_idle(c):
    w = asyncio.create_task(c._work())
    for _ in range(200):
        await asyncio.sleep(0.005)
        if c.queue.empty() and c.turn is None and c.current is None:
            break
    w.cancel()
    try:
        await w
    except asyncio.CancelledError:
        pass


class TurnTailTests(unittest.IsolatedAsyncioTestCase):
    async def test_context_after_turn_is_fully_over(self):
        c = make_chat()
        task = Task("查一下")
        done_before_context = []
        real = c._context

        async def context():
            done_before_context.append(task.future.done())      # 派来的活：结果已经交回去了
            await real()
        c._context = context
        c.queue.put_nowait((task, None, None))
        await run_until_idle(c)
        self.assertEqual(c.log, [("turn", "查一下"), ("context", True, True)])   # 取占用时这一轮已经不在了
        self.assertEqual(done_before_context, [True])
        self.assertEqual(task.future.result(), ("ok", "答：查一下"))

    async def test_skipped_while_more_is_queued(self):
        c = make_chat()
        for text in ("一", "二", "三"):
            c.queue.put_nowait((text, None, None))
        await run_until_idle(c)
        self.assertEqual([x[0] for x in c.log], ["turn", "turn", "turn", "context"])   # 只在最后一轮之后取一次

    async def test_codex_does_not_fetch_again(self):
        c = make_chat(CodexChat)
        c.queue.put_nowait(("一", None, None))
        await run_until_idle(c)
        self.assertEqual([x[0] for x in c.log], ["turn"])        # 它在一轮里自己取过了


class StopKeepsControlTests(unittest.IsolatedAsyncioTestCase):
    async def test_stop_drops_messages_keeps_operations(self):
        c = make_chat()
        task, fut = Task("排着的活"), asyncio.get_running_loop().create_future()
        items = [("排着的消息", None, None), (RESET, None, None), (task, None, None),
                 (ATTACH, ("s2", None, False), None), (REWIND, (None, "s1", None, fut, True), None)]
        for it in items:
            c.queue.put_nowait(it)
        self.assertTrue(await c.stop())
        left = [c.queue.get_nowait() for _ in range(c.queue.qsize())]
        self.assertEqual([x[0] for x in left], [RESET, ATTACH, REWIND])       # 顺序不变
        self.assertIs(left[2][1][3], fut)                                     # 退回等的那个结果还在，后面会被处理
        self.assertEqual(task.future.result(), ("stopped", ""))               # 排着的活照旧算停下

    async def test_new_then_stop_still_starts_new_session(self):
        c = make_chat()
        forgot = []
        c._forget = lambda: forgot.append(1)
        c.worker = asyncio.create_task(asyncio.sleep(60))                     # 有一轮还在收尾：重置要排进队列
        await c.reset()
        await c.stop()                                                        # 紧接着又停了一次
        c.worker.cancel()
        await run_until_idle(c)
        self.assertEqual(forgot, [1])


if __name__ == "__main__":
    unittest.main()
