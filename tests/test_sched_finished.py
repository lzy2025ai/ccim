"""只跑一次的定时任务跑完后从任务列表收走（#1126）：看过的才收，出错、没跑、改了时间的留着；30 天后连记录清掉。"""
import asyncio
import datetime as dt
from pathlib import Path
import shutil
import subprocess
import time
import unittest

from ccim.schedules import finished_at, next_time
from tests import test_sched_fresh as fresh

DAY = 86400


class RuleTests(unittest.TestCase):
    S = {"freq": "once", "date": "2026-01-02", "time": "09:00", "on": False}

    def test_rules(self):
        due = next_time(self.S, 0)
        run = lambda state, at=due + 1: [{"state": state, "at": at, "done_at": at + 5}]
        self.assertEqual(finished_at(self.S, run("done")), due + 6)
        self.assertEqual(finished_at(self.S, run("quiet")), due + 6)
        for state in ("error", "working", "lost"):
            self.assertIsNone(finished_at(self.S, run(state)))
        self.assertIsNone(finished_at(self.S, []))                                 # 暂停了、没跑过
        self.assertIsNone(finished_at(self.S, run("done", due - 60)))              # 提前试跑过 / 改到以后再跑
        self.assertIsNone(finished_at(dict(self.S, on=True), run("done")))
        self.assertIsNone(finished_at(dict(self.S, freq="daily"), run("done")))
        self.assertIsNone(finished_at(self.S, run("done") + run("error", due + 99)))   # 看最近一次

    def test_precheck_found_nothing(self):
        due = next_time(self.S, 0)
        self.assertEqual(finished_at(dict(self.S, pre={"ok_at": due + 2}), []), due + 2)
        self.assertIsNone(finished_at(dict(self.S, pre={"ok_at": due - 2}), []))
        self.assertIsNone(finished_at(dict(self.S, pre={"ok_at": due + 2, "fail": 1}), []))


class SweepTests(unittest.TestCase):
    setUp = fresh.FreshTests.setUp

    def task(self, days, state="done", seen=True, **kw):
        """days 天前跑完的一次性任务。"""
        pf, at = self.pf, time.time() - days * DAY
        soon = dt.datetime.now() + dt.timedelta(days=1)
        sid = pf.call(pf.schedules.save, None, {"name": "提醒", "prompt": "提醒一下", "freq": "once", "date": soon.strftime("%Y-%m-%d"),
                                                "time": "09:00", "target": {"kind": "chat", "id": self.cid}})["id"]
        day = dt.datetime.fromtimestamp(at - DAY)

        def put():
            data = pf.schedules.all()
            data[sid].update(dict({"on": False, "next_run": None, "date": day.strftime("%Y-%m-%d"),
                                   "seen_at": at + 60 if seen else at - 60}, **kw))
            pf.schedules._write(data)
        pf.call(put)
        pf.channel.logs.append(pf.schedules._log(sid), {"type": "run", "id": sid + ":r1", "state": state, "at": at, "done_at": at + 5,
                                                        "text": "该买了", "chat": self.cid})
        return sid

    def sweep(self):
        asyncio.run_coroutine_threadsafe(self.pf.schedules._sweep(), self.pf.loop).result(10)
        return set(self.pf.schedules.all())

    def test_sweep(self):
        old = self.task(40)
        keep = {self.task(3), self.task(40, state="error"), self.task(40, seen=False),
                self.task(40, stars=["x:r1"]), self.task(40, app="demo")}
        self.assertEqual(self.sweep(), keep)
        self.assertEqual(self.pf.channel.logs.read(self.pf.schedules._log(old)), [])
        self.assertIn(self.cid, self.pf.chats())                                   # 发到的那个对话不动

    def test_sweep_keeps_recent_talk(self):
        """跑完后在它自己的对话里又聊过：从最后一句算起。"""
        pf, sid = self.pf, self.task(40)
        own = f"s-{sid}-r1"

        def put():
            chats = pf.chats()
            chats[own] = {"type": "p2p", "agent": self.aid, "schedule": sid, "title": "提醒"}
            pf.store.write(chats)
        pf.call(put)
        pf.channel.logs.append(own, {"type": "user", "id": "u1", "text": "再说说", "at": time.time() - DAY})
        self.assertIn(sid, self.sweep())
        pf.channel.logs.remove(own)
        pf.channel.logs.append(own, {"type": "user", "id": "u1", "text": "再说说", "at": time.time() - 35 * DAY})
        self.assertNotIn(sid, self.sweep())
        self.assertNotIn(own, pf.chats())

    def test_summary_and_feed(self):
        """收走的只是任务列表那一行：结果还在动态里。"""
        sid = self.task(3)
        row = next(r for r in self.pf.call(self.pf.schedules.summary) if r["id"] == sid)
        self.assertTrue(row["finished"])
        self.assertEqual(row["unseen"], 0)
        self.assertEqual([p["sid"] for p in self.pf.call(self.pf.schedules.feed, [sid])["posts"]], [sid])


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class ListUITests(unittest.TestCase):
    def test_listed(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        i = html.index("const schedListed =")
        script = 'const assert = require("node:assert/strict"); let current = {id: "b"};\n' + html[i:html.index("\n", i)] + """
assert.equal(schedListed({id: "a", finished: true, unseen: 0}), false);
assert.equal(schedListed({id: "a", finished: true, unseen: 1}), true);
assert.equal(schedListed({id: "b", finished: true, unseen: 0}), true);
assert.equal(schedListed({id: "a", finished: false}), true);
assert.equal(schedListed({id: "a"}), true);
"""
        r = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
