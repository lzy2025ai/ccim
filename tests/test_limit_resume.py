"""额度用完停下的对话（#563）：认出报错、算刷新时间、错开唤醒、派来的活等接着做完再交结果、总台右栏分组。不跑真实对话。"""
import asyncio
import datetime
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

from ccim import board, desk, limits, owed
from ccim.platform import Logs, Platform
from ccim.session import Chat, Task

SH = ZoneInfo("Asia/Shanghai")


def sh(*a):
    return datetime.datetime(*a, tzinfo=SH).timestamp()


class ParseTests(unittest.TestCase):
    def test_hit(self):
        self.assertTrue(limits.hit("You've hit your 5-hour limit · resets 1:20am (Asia/Shanghai)"))
        self.assertTrue(limits.hit("Prompt is too long · automatic compaction failed: You've hit your 5-hour limit · resets 1:50am (Asia/Shanghai)"))
        self.assertTrue(limits.hit("You've hit your weekly limit · resets Nov 27, 3pm (Asia/Shanghai)"))
        self.assertFalse(limits.hit("Prompt is too long"))
        self.assertFalse(limits.hit(None))

    def test_until_from_text(self):
        now = sh(2026, 11, 24, 1, 15)
        self.assertEqual(limits.until("You've hit your 5-hour limit · resets 1:20am (Asia/Shanghai)", now), sh(2026, 11, 24, 1, 20))
        self.assertEqual(limits.until("You've hit your 5-hour limit · resets 12am (Asia/Shanghai)", sh(2026, 11, 24, 22, 0)),
                         sh(2026, 11, 25, 0, 0))             # 只写了几点、已经过了：明天
        self.assertEqual(limits.until("You've hit your weekly limit · resets Nov 27, 3pm (Asia/Shanghai)", now),
                         sh(2026, 11, 27, 15, 0))
        self.assertEqual(limits.until("You've hit your weekly limit · resets Jan 2, 9:30am (Asia/Shanghai)", sh(2026, 12, 30, 8, 0)),
                         sh(2027, 1, 2, 9, 30))              # 跨年

    def test_until_fallbacks(self):
        now = 1_800_000_000
        rate = {"windows": {"five_hour": {"utilization": 1.0, "resetsAt": now + 900, "status": "rejected"},
                            "seven_day": {"utilization": 0.5, "resetsAt": now + 99999, "status": "allowed"}}}
        with mock.patch("ccim.usage.cached", lambda: rate):
            self.assertEqual(limits.until("You've hit your limit", now), now + 900)
        with mock.patch("ccim.usage.cached", lambda: None):
            self.assertEqual(limits.until("You've hit your limit", now), now + limits.FALLBACK)

    def test_text(self):
        now = time.time()
        at = time.mktime(time.localtime(now)[:3] + (23, 59, 0, 0, 0, -1))
        self.assertEqual(limits.text(at), "额度用完了，23:59 后自动继续")

    def test_due_staggers(self):
        now = 10_000
        w = [("a", {"until": now - 300, "at": 5}), ("b", {"until": now - 300, "at": 3})]
        self.assertEqual(limits.due(w, 0, now), ["b"])                   # 刷新后先放最早停下的一个试试
        self.assertEqual(limits.due(w, now - 10, now), [])               # 刚放过：看看它会不会又撞上限
        self.assertEqual(limits.due(w, now - limits.PROBE - 1, now), ["b", "a"])   # 没撞上：剩下的一起放
        self.assertEqual(limits.due(w + [("c", {"until": now + 600, "at": 9})], now - 100, now), [])   # 又撞上限的：大家一起等
        self.assertEqual(limits.due([("a", {"until": now - 10, "at": 1})], 0, now), [])       # 刚到点：再等一会儿


class FakeChannel:
    live = True
    cards = False
    resumes = True

    def __init__(self):
        self.sent = []

    async def progress(self, cid, snap):
        pass

    async def typing(self, cid, on):
        pass

    async def send_text(self, cid, text, reply_to=None, uid=None):
        self.sent.append(text)


class ChatParkTests(unittest.IsolatedAsyncioTestCase):
    def chat(self, channel):
        saved = {}
        b = SimpleNamespace(channel=channel, saved=lambda cid: saved, save=lambda cid, **kw: saved.update(kw))
        c = object.__new__(Chat)
        c.b, c.chat_id, c.stopping, c.skipping, c.limited, c.parked = b, "w-1", False, False, False, []
        return c, saved

    async def test_limit_parks_task_and_says_chinese(self):
        c, saved = self.chat(FakeChannel())
        task = Task("去做")
        got = []
        task.on_limit = lambda until, snap: got.append(snap)   # 群里 @ 它的那一轮：群里那条也要知道几点继续，带上做过的步骤
        c.current = (task, None)
        t = SimpleNamespace(steps=["读 a.py", "改 b.py"], card_id=None, start=time.monotonic(), said=[], live="", text="", retry=None,
                            writing={}, changed=[], created=[], uuid=None, prompt=None, stalled=lambda: None)
        with mock.patch("ccim.limits.until", lambda e: time.time() + 600):
            await c._finish(t, None, "You've hit your 5-hour limit · resets 1:20am (Asia/Shanghai)", None)
        self.assertTrue(c.limited)
        self.assertIn("额度用完了", c.b.channel.sent[-1])
        self.assertIn("后自动继续", c.b.channel.sent[-1])
        self.assertNotIn("hit your", c.b.channel.sent[-1])
        self.assertIn("until", saved["limit"])
        self.assertEqual(c.parked, [task])
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["steps"], ["读 a.py", "改 b.py"])
        self.assertTrue(task.carried)
        self.assertFalse(task.future.done())
        c.unpark("ok", "做完了")                 # 接着做完的那一轮把结果交过去
        self.assertEqual(task.future.result(), ("ok", "做完了"))

    async def test_resumed_turn_hits_limit_again(self):
        """刷新后接着做的那一轮（RESUME，不是派来的活）又撞上：在等的派活也要再写一次几点继续，带上这一轮的步骤。"""
        c, saved = self.chat(FakeChannel())
        task, got = Task("去做"), []
        task.on_limit = lambda until, snap: got.append(snap["steps"])
        task.carried, c.parked = True, [task]
        c.current = (Task(limits.RESUME), None)
        t = SimpleNamespace(steps=["跑测试"], card_id=None, start=time.monotonic(), said=[], live="", text="", retry=None,
                            writing={}, changed=[], created=[], uuid=None, prompt=None, stalled=lambda: None)
        with mock.patch("ccim.limits.until", lambda e: time.time() + 600):
            await c._finish(t, None, "You've hit your 5-hour limit · resets 1:20am (Asia/Shanghai)", None)
        self.assertEqual(got, [["跑测试"]])
        self.assertFalse(task.future.done())

    async def test_stop_clears_waiting(self):
        c, saved = self.chat(FakeChannel())
        task = Task("去做")
        c.parked, saved["limit"] = [task], {"until": 1, "at": 1}
        c.unpark("stopped")
        self.assertIsNone(saved["limit"])
        self.assertEqual(task.future.result()[0], "stopped")

    async def test_restart_keeps_waiting(self):
        c, saved = self.chat(FakeChannel())
        c.parked, saved["limit"] = [Task("去做")], {"until": 1, "at": 1}
        c.unpark("stopped", keep=True)          # 进程退出（重启）：重启后还要到点唤醒
        self.assertEqual(saved["limit"], {"until": 1, "at": 1})
        from ccim.bridge import Bridge
        got = []
        fake = SimpleNamespace(stop=lambda **kw: got.append(kw) or asyncio.sleep(0), worker=None)
        await Bridge.shutdown(SimpleNamespace(chats={"w-1": fake}))
        self.assertEqual(got, [{"quitting": True}])

    async def test_other_channels_only_translate(self):
        ch = FakeChannel()
        ch.resumes = False
        c, saved = self.chat(ch)
        c.current = (Task("去做"), None)
        t = SimpleNamespace(steps=[], card_id=None, start=time.monotonic(), said=[], live="", text="", retry=None,
                            writing={}, changed=[], created=[], uuid=None, prompt=None, stalled=lambda: None)
        await c._finish(t, None, "You've hit your 5-hour limit · resets 1:20am (Asia/Shanghai)", None)
        self.assertIn("刷新后可以接着聊", ch.sent[-1])
        self.assertNotIn("limit", saved)
        self.assertEqual(c.parked, [])


class WakeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.logs = Logs(self.dir.name)
        now = time.time()
        self.meta = {"w-a": {"limit": {"until": now - 200, "at": now - 5000}},
                     "w-b": {"limit": {"until": now - 200, "at": now - 6000}},
                     "w-old": {"limit": {"until": now - 200, "at": now - limits.KEEP - 10}},
                     "w-busy": {"busy": True, "limit": {"until": now - 200, "at": now - 9000}}}
        self.pf = pf = object.__new__(Platform)
        pf.channel = SimpleNamespace(logs=self.logs, _emit=lambda cid, rec: None)
        pf.chats = lambda: self.meta
        pf.meta = lambda cid: self.meta[cid]
        pf.store = SimpleNamespace(write=lambda chats: None)
        pf.mentions = SimpleNamespace(tasks={}, where={})
        self.sub = []
        pf._bridge = lambda cid: SimpleNamespace(chat=lambda c, t: SimpleNamespace(
            busy=False, waiting=lambda: [], carrying=lambda: {}, submit=lambda task: self.sub.append((c, task))))
        pf.bridges = {}

    def tearDown(self):
        self.dir.cleanup()

    async def test_wakes_one_at_a_time(self):
        at = self.pf.wake_limited(0)
        self.assertTrue(at)
        self.assertEqual(self.sub[0][0], "w-b")              # 先放最早停下的一个；在干活的不管
        self.assertIn("额度用完被打断", self.sub[0][1])
        self.assertNotIn("limit", self.meta["w-b"])
        self.assertNotIn("limit", self.meta["w-old"])        # 等太久的算了
        self.assertIn("额度刷新了", [r.get("text") for r in self.logs.read("w-b")][-1])
        self.assertIsNone(self.pf.wake_limited(at))         # 先放的那个没再撞上限，才放剩下的
        self.pf.wake_limited(at - limits.PROBE - 1)
        self.assertEqual(self.sub[-1][0], "w-a")


    async def test_wake_reconnects_group_after_restart(self):
        from ccim.mentions import Mentions
        pf = self.pf
        pf.background = set()
        pf.bridges = {}
        pf.mentions = Mentions(pf)
        self.meta["g"] = {"members": ["dev"]}
        self.meta["w-b"].update(mention_of="g", agent="dev", ats={"r": owed.record("看一下日志", fence=None, text="看一下日志")})
        self.meta["w-b"]["limit"]["own"] = False
        self.meta["w-b"]["ats"]["r"]["stage"] = owed.QUOTA
        self.logs.append("w-b", {"type": "user", "from_chat": "g"})
        self.logs.append("g", {"type": "mention", "id": "r", "chat": "w-b", "agent": "dev",
                               "state": "queued", "limit": {"until": 1}})
        pf.wake_limited(0)
        self.assertEqual(len(self.sub), 1)
        self.assertEqual((self.sub[0][1].group, self.sub[0][1].job), ("g", "r"))
        self.assertIsNone(self.logs.read("g")[-1]["limit"])
        self.sub[0][1].finish("ok", "处理好了")
        await asyncio.gather(*pf.background)
        row = self.logs.read("g")[-1]
        self.assertEqual((row["state"], row["text"]), ("done", "处理好了"))
        self.assertEqual(len(self.sub), 1)

    async def test_wake_clears_group_line(self):
        self.meta["g"] = {}
        self.logs.append("g", {"type": "mention", "id": "m1:dev", "state": "queued", "limit": {"until": 1, "text": "x"}})
        self.pf.mentions.tasks["m1:dev"] = ("w-b", None)
        self.pf.mentions.where["m1:dev"] = ("g", "dev", "w-b")
        self.pf.wake_limited(0)
        self.assertIsNone(self.logs.read("g")[-1]["limit"])


class GroupStepsTests(unittest.TestCase):
    """群里 @ 的成员额度用完：停下前的步骤记在群里那条上，接着做完时接在刷新后那一轮前面（#563 第四轮）。"""
    def setUp(self):
        from ccim.mentions import Mentions
        self.dir = tempfile.TemporaryDirectory()
        self.logs = Logs(self.dir.name)
        self.emitted = []
        pf = SimpleNamespace(channel=SimpleNamespace(logs=self.logs, _emit=lambda cid, rec: self.emitted.append(rec)),
                             chats=lambda: {"g": {}})
        self.m = Mentions(pf)
        self.logs.append("g", {"type": "mention", "id": "r1", "chat": "m-g-dev", "state": "queued"})

    def tearDown(self):
        self.dir.cleanup()

    def test_limit_keeps_steps_across_hits(self):
        self.m._limited("g", "r1", time.time() + 600, {"steps": ["a", "b"], "said": [[1, "先看看"]], "elapsed": 10})
        r = self.logs.read("g")[-1]
        self.assertEqual(r["steps"], ["a", "b"])
        self.assertIn("后自动继续", r["limit"]["text"])
        self.logs.append("g", {"type": "mention", "id": "r1", "limit": None})        # 刷新后接着做
        self.m._limited("g", "r1", time.time() + 900, {"steps": ["c"], "said": [[0, "接着做"]], "elapsed": 5})
        r = self.logs.read("g")[-1]
        self.assertEqual(r["steps"], ["a", "b", "c"])
        self.assertEqual(r["said"], [[1, "先看看"], [2, "接着做"]])
        self.assertEqual(r["elapsed"], 15)
        self.assertEqual(self.m._before("g", "r1")["steps"], ["a", "b", "c"])

    def test_done_record_has_no_before(self):
        self.logs.append("g", {"type": "mention", "id": "r1", "state": "done", "steps": ["x"]})
        self.assertIsNone(self.m._before("g", "r1"))   # 做完的那条不算「之前的步骤」

    def test_join(self):
        from ccim.mentions import _join
        self.assertEqual(_join(None, {"steps": ["x"], "said": None, "elapsed": 3}), {"steps": ["x"], "said": None, "elapsed": 3})
        j = _join({"steps": ["a"], "said": None, "elapsed": 2}, {"steps": ["b", "c"], "said": [[2, "好了"]], "elapsed": None})
        self.assertEqual(j, {"steps": ["a", "b", "c"], "said": [[3, "好了"]], "elapsed": 2})


class DeskPanelTests(unittest.TestCase):
    def test_error_card_waits_and_limit_works(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        logs = Logs(d.name)
        meta = {"w-desk": {"helper": "desk"}, "w-err": {"agent": "dev"}, "w-lim": {"agent": "dev"}, "w-ok": {"agent": "dev"}}
        now = time.time()
        for cid, st in (("w-err", "error"), ("w-lim", "working"), ("w-ok", "done")):
            logs.append("w-desk", {"type": "work", "id": "k-" + cid, "chat": cid, "agent": "dev", "title": cid, "state": st,
                                   "desk": "new", "start": now - 100, **({} if st == "working" else {"done_at": now - 10})})
        logs.append("w-err", {"type": "answer", "text": "出错了", "state": "error", "at": now - 12})
        pf = object.__new__(Platform)
        pf.channel = SimpleNamespace(logs=logs)
        pf.chats = lambda: meta
        pf.works = {"k-w-lim"}
        views = {"w-err": {}, "w-ok": {}, "w-lim": {"limit": {"until": now + 600, "text": "额度用完了，01:20 后自动继续"}}}
        pf.chat_view = lambda cid: dict(views[cid], title=cid)
        with mock.patch("ccim.share.owner_map", lambda pf: {}):
            p = desk.panel(pf)
        self.assertEqual([r["chat"] for r in p["waiting"]], ["w-err"])
        self.assertEqual([r["chat"] for r in p["done"]], ["w-ok"])
        self.assertEqual([(r["chat"], r["line"]) for r in p["working"]], [("w-lim", "额度用完了，01:20 后自动继续")])


class BoardTests(unittest.TestCase):
    def test_waiting_for_quota_is_not_attention(self):
        summ = {"answer_at": 10, "answer_state": "error"}
        self.assertEqual(board.attention({}, summ), "err")
        self.assertIsNone(board.attention({"limit": {"until": 1}}, summ))
        self.assertFalse(board.answered({"limit": {"until": 1}}, summ))


if __name__ == "__main__":
    unittest.main()
