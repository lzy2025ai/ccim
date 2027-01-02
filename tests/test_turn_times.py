"""对话启动耗时（#1164）：每一轮记一条，没等到回应的也记，按天、按段汇总。"""
import asyncio
import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from ccim import perf, registry, session
from tests.test_keep_turns import KeepCase


class TurnStatsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = patch.object(registry, "HOME", self.tmp.name)
        p.start()
        self.addCleanup(p.stop)

    def add(self, days_ago, **kw):
        at = time.time() - days_ago * 86400
        rec = {"at": at, "st": "ok", "cold": True, "wait": 0, "start": 1000, "hand": 0, "reply": 2000, **kw}
        rec.setdefault("ms", sum(rec[k] for k in perf.TURN_PARTS))
        os.makedirs(perf._dir(), exist_ok=True)
        with open(perf._turn_file(at), "a") as f:
            f.write(json.dumps(rec) + "\n")

    def test_periods_and_days(self):
        self.add(0, start=9000)
        self.add(0, start=500, cold=False)              # 接着聊的不算进「启动会话」
        self.add(1, ms=60000, st="stop")                # 没等到就停下的：不进中位数，进「等得最久」
        self.add(8)
        self.add(200)
        d = perf.turns(7)
        self.assertEqual((d["now"]["n"], d["now"]["none"], d["now"]["cold"]), (2, 1, 1))
        self.assertEqual(d["now"]["parts"]["start"], {"n": 1, "p50": 9000, "p90": 9000})
        self.assertEqual(d["before"]["parts"]["start"]["p50"], 1000)
        self.assertEqual(len(d["by_day"]), 7)
        self.assertEqual((d["by_day"][-1]["n"], d["by_day"][-2]["n"], d["by_day"][-2]["none"]), (2, 0, 1))
        self.assertEqual(d["slowest"][0]["ms"], 60000)

    def test_empty_and_broken(self):
        self.assertEqual(perf.turns("x")["now"]["n"], 0)
        self.assertIsNone(perf.turns(7)["before"])
        self.add(0)
        with open(perf._turn_file(time.time()), "a") as f:
            f.write("{坏的一行\n")
        self.assertEqual(perf.turns(7)["now"]["n"], 1)

    def test_year_kept(self):
        os.makedirs(perf._dir())
        y, m = time.localtime()[:2]
        for n in (f"turns-{y - 2}-12.jsonl", f"turns-{y - 1}-{m:02d}.jsonl"):
            open(os.path.join(perf._dir(), n), "w").close()
        perf.turn({"st": "ok"}, wait=None, start=.5, hand=0, reply=1)
        names = sorted(os.listdir(perf._dir()))
        self.assertEqual(names, [f"turns-{y - 1}-{m:02d}.jsonl", os.path.basename(perf._turn_file(time.time()))])
        r = perf._turn_rows(0)[0]
        self.assertEqual((r["ms"], r["start"], "wait" in r), (1500, 500, False))


class RecordTests(KeepCase):
    def setUp(self):
        super().setUp()
        p = patch.dict(os.environ, {"CCIM_PROCESS": os.path.realpath(self.h)})
        p.start()
        self.addCleanup(p.stop)

    async def test_only_in_real_process(self):
        """不是跑平台的进程（比如测试）里建的会话不记。"""
        os.environ["CCIM_PROCESS"] = "/somewhere/else"
        pf = self.platform()
        await pf.send("c-1", "在吗")
        await self.until(lambda: self.rows(pf) and not self.chat(pf).busy)
        self.assertEqual(self.turns(), [])
        await pf.shutdown()

    def turns(self):
        return perf._turn_rows(0)

    async def test_each_turn_once(self):
        pf = self.platform()
        await pf.send("c-1", "第一句", came=time.time() - 3)
        await self.until(lambda: self.rows(pf) and not self.chat(pf).busy)
        await pf.send("c-1", "第二句")
        await self.until(lambda: len(self.rows(pf)) == 2 and not self.chat(pf).busy)
        a, b = self.turns()
        self.assertEqual((a["st"], a["cold"], a["kind"], a["base"], a["chat"]), ("ok", True, "chat", "claude", "c-1"))
        self.assertGreaterEqual(a["wait"], 3000)           # 请求到了、还没轮到它的时间也算
        self.assertEqual(a["ms"], a["wait"] + a["start"] + a["hand"] + a["reply"])
        self.assertFalse(b["cold"])
        self.assertLess(b["wait"], 1000)
        self.assertNotIn("第一句", json.dumps(a, ensure_ascii=False))
        await pf.shutdown()

    async def test_restart_keeps_one_record(self):
        """做到一半重启：已经开始回应的那次记过了，接手的不再记。"""
        pf = self.platform()
        await pf.send("c-1", self.script(["bash", "echo"], ["wait", self.f("a")], ["done", "好了"]))
        await self.until(lambda: self.turns())
        new, _ = await self.restart(pf, between=lambda: self.touch("a"))
        await self.until(lambda: self.rows(new) and not self.chat(new).busy)
        self.assertEqual([r["st"] for r in self.turns()], ["ok"])

    async def test_queued_behind_work(self):
        """前一轮还在做时排上的：等它做完的时间不算启动慢。"""
        pf = self.platform()
        await pf.send("c-1", self.script(["wait", self.f("a")], ["done", "好了"]))
        await self.until(lambda: self.chat(pf).kept_on)
        self.chat(pf).submit("下一件")
        await asyncio.sleep(0.5)
        self.touch("a")
        await self.until(lambda: len(self.turns()) == 2)
        self.assertNotIn("wait", self.turns()[1])
        await pf.shutdown()

    async def test_no_answer(self):
        """连不上、没等到就停下的也记。"""
        async def broken(chat, kept=None):
            raise RuntimeError("起不来")
        pf = self.platform()
        with patch.object(session.Chat, "_connect", broken):
            await pf.send("c-1", "在吗")
            await self.until(lambda: self.turns())
        self.assertEqual(self.turns()[0]["st"], "error")
        await self.until(lambda: not self.chat(pf).busy)

        async def slow(chat, kept=None):
            await asyncio.sleep(0.5)
            raise RuntimeError("停了")
        with patch.object(session.Chat, "_connect", slow):
            await pf.send("c-1", "在吗")
            await self.until(lambda: self.chat(pf).turn)
            await self.chat(pf).stop()
            await self.until(lambda: len(self.turns()) == 2)
        self.assertEqual(self.turns()[1]["st"], "stop")
        await pf.shutdown()


if __name__ == "__main__":
    unittest.main()
