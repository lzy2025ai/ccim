"""重启打断正在做的一轮（#1053）：只有跑平台的进程才盯排队重启；被打断的一轮记下步骤、群里那条留着；
发起重启的对话也接着做；接着做完时群里前后两段步骤接在一起。不跑真实对话。"""
import asyncio
import os
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

from ccim import devpanel, registry, runtime, session
from ccim.mentions import Mentions
from ccim.platform import CUT_TEXT, Logs, Platform, WebChannel


class DevWatchTests(unittest.TestCase):
    """测试里建的平台：开发页的后台线程活过测试后会去动真实的排队记录、抢先重启。只在跑这个平台的进程里起。"""

    def started(self, process, home):
        hit = threading.Event()
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(runtime, "_stable", lambda: tmp), \
                patch.object(runtime, "_is_dev_install", lambda: False), \
                patch.object(devpanel.Dev, "_watch", lambda self: hit.set()), \
                patch.dict(os.environ, {"CCIM_PROCESS": process}):
            devpanel.Dev(types.SimpleNamespace(home=home))
            return hit.wait(1)

    def test_only_in_platform_process(self):
        with tempfile.TemporaryDirectory() as home:
            self.assertTrue(self.started(os.path.realpath(home), home))
            self.assertFalse(self.started("/somewhere/else", home))


class AfterRestartTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for p in (patch.object(registry, "HOME", self.tmp.name),
                  patch.object(runtime, "proc_label", lambda p: "网页平台"),
                  patch("ccim.daemon.running", lambda p: (1, "bg"))):
            p.start()
            self.addCleanup(p.stop)
        self.path = os.path.join(self.tmp.name, "plat")

    def test_caller_resumes_too(self):
        """发起重启的那个对话这一轮没做完被打断了：照样接着做，重启结果也照样说。"""
        registry.write_state(self.path, started="2026-12-31 08:51:13", online=True,
                             restart_cut={"at": "2026-12-31 08:51:05", "chats": ["c-caller", "c-other"]},
                             restart_report={"chat": "c-caller", "since": "2026-12-31 08:48:00", "paths": [self.path], "label": "重启"})
        resume, notes = runtime.after_restart_note(self.path)
        self.assertEqual(resume, ["c-caller", "c-other"])
        self.assertEqual([c for c, _ in notes], ["c-caller"])
        self.assertEqual(registry.read_state(self.path).get("restart_cut"), None)


class FakeChat:
    def __init__(self):
        self.queue, self.busy = [], False

    def submit(self, task):
        self.queue.append(task)

    def waiting(self):
        return []

    def carrying(self):
        return {}


def fake_platform(home, chats):
    pf = object.__new__(Platform)
    pf.meta_, pf.objs = chats, {}
    pf.chats = pf.chats_view = lambda: pf.meta_
    pf.meta = lambda cid: pf.meta_.get(cid) or {}
    pf.store = types.SimpleNamespace(write=lambda c: None)
    pf.background, pf.works = set(), set()
    pf.channel = types.SimpleNamespace(logs=Logs(home), progress_of={}, done_steps={}, secrets={},
                                       _emit=lambda cid, rec: None, shown_in=lambda c: c, platform=pf)
    pf.channel.cut = lambda cid, snap: WebChannel.cut(pf.channel, cid, snap)
    pf.channel._job = lambda cid: WebChannel._job(pf.channel, cid)

    def bridge(cid):
        c = pf.objs.setdefault(cid, FakeChat())
        return types.SimpleNamespace(chat=lambda c_, t: c, chats={cid: c})
    pf._bridge = bridge
    pf.bridges = {}
    pf.mentions = Mentions(pf)
    return pf


class CutTurnTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pf = fake_platform(self.tmp.name, {"w-g": {"members": ["dev"], "title": "群"},
                                                "m-w-g-dev": {"agent": "dev", "mention_of": "w-g"}})

    def chat(self, steps, said):
        """正在做一轮的会话：只要 _cut / _finish 用到的那几样。"""
        t = session.Turn()
        t.steps, t.said = list(steps), [list(x) for x in said]
        c = types.SimpleNamespace(turn=t, chat_id="m-w-g-dev", session_id=None, outcome=None, stopping=True,
                                  b=types.SimpleNamespace(channel=self.pf.channel))
        c._snap = lambda t, state="working": session.Chat._snap(c, t, state)
        return c, t

    def card(self):
        return next(r for r in self.pf.channel.logs.read("w-g") if r.get("type") == "mention")

    async def test_cut_keeps_progress_and_resumes(self):
        logs = self.pf.channel.logs
        logs.append("w-g", {"type": "mention", "id": "u-1:dev", "msg": "u-1", "agent": "dev", "chat": "m-w-g-dev", "state": "queued"})
        task = session.Task("改代码、跑完整测试")
        self.pf.mentions.running.add("u-1:dev")
        self.pf.mentions._note("w-g", "u-1:dev", "m-w-g-dev", task, text="改代码、跑完整测试")
        task.claim.sent()
        run = asyncio.create_task(self.pf.mentions._run("w-g", "u-1:dev", "m-w-g-dev", None, None, "", task=task))
        await asyncio.sleep(0)

        # 进程要退出：这一轮记下来，_finish 不再记「已停止」
        c, t = self.chat(["改 platform.py", "跑完整测试"], [[1, "改好了，开始跑测试"]])
        c.current = (task, None)
        self.pf.bridges = {"b": types.SimpleNamespace(chats={"m-w-g-dev": c})}
        session.Chat._cut(c)
        await session.Chat._finish(c, t, None, None, None)
        self.assertEqual(c.outcome, ("stopped", ""))
        rows = [r for r in logs.read("m-w-g-dev") if r.get("type") == "answer"]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["state"], rows[0]["text"], rows[0]["steps"], rows[0]["said"]),
                         ("lost", CUT_TEXT, ["改 platform.py", "跑完整测试"], [[1, "改好了，开始跑测试"]]))

        task.finish("stopped", cut=True)      # 退出时这一轮被结束
        await run
        card = self.card()
        self.assertEqual((card["state"], card["steps"], card["text"]), ("lost", ["改 platform.py", "跑完整测试"], ""))

        self.pf.meta_["m-w-g-dev"]["hit"] = {"job": "u-1:dev"}
        # 重启好了：接着做，群里那条改回干活中，做完后前后两段步骤接起来
        self.assertTrue(await Platform.resume_cut(self.pf, "m-w-g-dev"))
        again = self.pf.objs["m-w-g-dev"].queue[0]
        self.assertEqual(self.card()["state"], "queued")
        await asyncio.sleep(0)
        logs.append("m-w-g-dev", {"type": "answer", "text": "测试都过了", "steps": ["看测试结果"], "state": "done", "elapsed": 3, "job": "u-1:dev"})
        again.finish("ok", "测试都过了")
        for _ in range(20):
            await asyncio.sleep(0.01)
            if self.card()["state"] == "done":
                break
        card = self.card()
        self.assertEqual((card["state"], card["text"]), ("done", "测试都过了"))
        self.assertEqual(card["steps"], ["改 platform.py", "跑完整测试", "看测试结果"])

    async def test_user_stop_keeps_steps(self):
        """群里点了停止：照旧是「停下了」，步骤也留着。"""
        logs = self.pf.channel.logs
        task = session.Task("x")
        run = asyncio.create_task(self.pf.mentions._run("w-g", "u-2:dev", "m-w-g-dev", None, None, "", task=task))
        await asyncio.sleep(0)
        self.pf.mentions._note("w-g", "u-2:dev", "m-w-g-dev", task)
        logs.append("m-w-g-dev", {"type": "answer", "text": "已停止。", "steps": ["读文件"], "state": "stopped", "elapsed": 1, "job": "u-2:dev"})
        task.finish("stopped")
        await run
        card = next(r for r in logs.read("w-g") if r.get("id") == "u-2:dev")
        self.assertEqual((card["state"], card["steps"], card["text"]), ("stopped", ["读文件"], ""))

    def test_no_turn_nothing_logged(self):
        c = types.SimpleNamespace(turn=None, chat_id="m-w-g-dev", b=types.SimpleNamespace(channel=self.pf.channel))
        session.Chat._cut(c)
        self.assertEqual(self.pf.channel.logs.read("m-w-g-dev"), [])


class UnsentTests(unittest.IsolatedAsyncioTestCase):
    """消息刚发出去、还没交给 Agent 就重启（#644）：原话记下来，重启后带给它。"""

    async def quit(self, current, queued=(), **turn):
        saved = {}
        q = asyncio.Queue()
        for p in queued:
            q.put_nowait((p, None, None))
        t = session.Turn()
        for k, v in turn.items():
            setattr(t, k, v)
        c = types.SimpleNamespace(turn=t, current=(current, None), queue=q, chat_id="w-1",
                                  b=types.SimpleNamespace(save=lambda cid, **kw: saved.update(kw), saved=lambda cid: saved))
        session.Chat._note_unsent(c)
        return saved

    async def test_words_survive(self):
        saved = await self.quit("任务怎么没显示？\n/tmp/image.png", ["顺便看看手机上"])
        text = runtime.resume_text(saved)
        self.assertTrue(text.startswith(runtime.FRESH))
        self.assertIn("任务怎么没显示？\n/tmp/image.png", text)
        self.assertIn("顺便看看手机上", text)
        self.assertNotIn(runtime.RESUME, text)

    async def test_already_sent(self):
        self.assertEqual(await self.quit("改代码", sent=1.0), {})
        self.assertEqual(await self.quit("改代码", steps=["读文件"]), {})
        self.assertEqual(runtime.resume_text({}), runtime.RESUME)
        text = runtime.resume_text(await self.quit("改代码", ["再加个测试"], sent=1.0))
        self.assertTrue(text.startswith(runtime.RESUME))
        self.assertIn("再加个测试", text)
        self.assertNotIn("改代码", text)

    async def test_not_wrapped_twice(self):
        first = runtime.resume_text(await self.quit("改代码"))
        self.assertEqual(runtime.resume_text(await self.quit(first)), first)
        self.assertEqual(runtime.resume_text(await self.quit(runtime.RESUME)), runtime.RESUME)
        self.assertEqual(runtime.resume_text(await self.quit("/compact")), "/compact")

    async def test_who_may_drop_the_words(self):
        """没交过去的话：网页上别的一轮开工不能删，带着它的才能；飞书、微信没人来补，新的一轮开工就不留了。"""
        for resumes, left in ((True, True), (False, False)):
            saved = {"unsent": {"now": "改代码", "later": ["再加个测试"]}}
            c = object.__new__(session.Chat)
            c.chat_id, c.queue, c.parked = "w-1", asyncio.Queue(), []
            c.b = types.SimpleNamespace(saved=lambda cid: saved, channel=types.SimpleNamespace(resumes=resumes))
            self.assertEqual("unsent" not in c._starting("新说的"), left)
            self.assertEqual("unsent" not in c._starting(session.Task("交回来的")), left)
        c.b.channel.resumes = True
        self.assertEqual(c._starting(session.Carry("x", {"later": ["再加个测试"]}))["unsent"], {"now": "改代码", "later": []})
        t = session.Task("x")
        t.carries = {"now": True, "later": ["再加个测试"]}
        self.assertIsNone(c._starting(t)["unsent"])

    async def test_others_words_left_out(self):
        saved = await self.quit(session.Speaker("访客的话", "guest"), [session.Speaker("访客又说", "guest"), session.Task("派来的活")])
        self.assertEqual(saved, {})

    async def test_platform_resumes_with_words(self):
        with tempfile.TemporaryDirectory() as tmp:
            pf = fake_platform(tmp, {"w-1": {"agent": "dev", **await self.quit("查一下这个报错")}})
            self.assertTrue(await Platform.resume_cut(pf, "w-1"))
            self.assertIn("查一下这个报错", pf.objs["w-1"].queue[0])


if __name__ == "__main__":
    unittest.main()
