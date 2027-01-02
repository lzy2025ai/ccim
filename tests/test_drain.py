"""重启前的等待和交接（#1170）：一直等到没有会被打断的对话才停，收住之后来的消息存好、起来后马上处理。
真的平台、会话、等待的那一方，Claude 换成 fake_claude.py，不交给托管进程（和 Codex 等底座一样会被打断）；停、起用假的。
真的停、换、起，以及做到一半被杀，在 test_restart_faults.py。"""
import asyncio, json, os, subprocess, sys, threading, time, types, unittest
from unittest.mock import patch

from ccim import acp, cli, codex, daemon, drain, dsh, jobs, registry, runtime, session
from tests.contract_env import PlatformCase
from tests.test_appconn import TmpHome
from tests.test_keep_turns import KeepCase

DONE = {"ok": True, "online": True, "back": False, "msg": "好了"}


class DrainCase(KeepCase):
    ON = ""

    def setUp(self):
        super().setUp()
        self.swaps, self.runs, self.own = [], {"up": True}, None
        for p in (patch.object(daemon, "running", lambda p: (os.getpid(), "bg") if self.runs["up"] else None),
                  patch.object(registry, "get", lambda p: {"kind": "platform", "channel": "web"}),
                  patch.object(runtime, "proc_label", lambda p: "网页平台"),
                  patch.object(runtime, "spawn_waiter", lambda p, *a: self.swaps.append("又起了一个"))):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(drain.GATES.clear)
        self.pfs = []

    async def asyncTearDown(self):
        for pf in self.pfs:                   # 先停主循环里的那段，不然下面一清，收下的又开工了
            hasattr(pf, "ticking") and pf.ticking.cancel()
        self.clear()
        for pf in self.pfs:
            await pf.shutdown()
        await super().asyncTearDown()

    def clear(self):
        drain.cancel(self.h)
        drain._drop(drain._f(self.h, drain.DOING))
        drain.GATES.clear()
        self.own and self.own.close()
        self.own = None

    def up(self, caps=(drain.CAP,)):
        """起一个平台，主循环里跑着 Gate。"""
        pf = self.platform()
        registry.write_state(self.h, caps=list(caps), pid=os.getpid(), started=registry.now(), online=True)
        pf.gate = drain.Gate(self.h, pf)
        if caps:
            pf.ticking = asyncio.create_task(pf.gate.loop())
        self.pfs.append(pf)
        return pf

    async def down(self, pf, cut=False):
        """cut：为重启停的，没做完的那几轮起来后接着做。"""
        if cut:
            drain._write(drain._f(self.h, drain.DOING), {"id": "r", "pid": os.getpid()})
        if hasattr(pf, "ticking"):
            pf.ticking.cancel()
        await pf.shutdown()
        self.pfs.remove(pf)

    def wait(self, path=None, **kw):
        """另一边：等到能停（独立进程里做的事）。返回结果放进去的字典。"""
        path, out = path or self.h, {}
        drain.ask(path, **kw)

        def work(d):
            time.sleep(0.8)                   # 停掉之前要记一笔、请它退出：这期间那边的主循环还在转
            g = drain.of(path)
            self.swaps.append((path, g and g.phase, [r["chat"] for r in drain.state_rows(path, d)], d))
            return DONE
        t = threading.Thread(target=lambda: out.update(r=drain.run(path, work)), daemon=True)
        t.start()
        return out

    async def still(self, out, secs=2.5):
        """过一会儿还在等。"""
        await asyncio.sleep(secs)
        self.assertNotIn("r", out)

    def job(self, name):
        return self.script(["wait", self.f(name)], ["done", name + " 做完了"])

    def texts(self, pf, cid="c-1"):
        return [r["text"] for r in pf.channel.logs.read(cid) if r.get("type") == "answer"]

    async def held(self, pf, **kw):
        """有人在等，它收住了：说好能停，还没被认领。"""
        drain.ask(self.h, **kw)
        self.own = self.own or drain._flock(self.h, ".restart-waiter.lock", 1)
        await self.until(lambda: pf.gate.phase == "hold")

    async def go(self, pf):
        await self.held(pf)
        self.assertTrue(drain.take(self.h, drain.load(self.h)))
        await self.until(lambda: pf.gate.phase == "go")

    async def boot(self):
        """重启好了：新的平台起来，接着处理收下的。"""
        runtime.note_busy(self.h)
        st = registry.read_state(self.h)
        for c in (st.get("chats") or {}).values():      # 起来时清掉上一个进程留下的（cli._serve）
            c["busy"] = False
        registry.write_state(self.h, chats=st.get("chats"))
        self.clear()
        new = self.up()
        await new.adopt()
        with patch.object(runtime, "after_restart_note", lambda p, stop=None: ([], [])):
            await cli._after_restart(self.h, new.channel, new, cli.logging.getLogger("t"), new.gate)
        return new

    async def chatted(self):
        """聊过一句、闲着的平台。"""
        pf = self.up()
        await pf.send("c-1", "先聊一句")
        await self.until(lambda: self.texts(pf) and not pf.unsettled())
        return pf


class WaitTests(DrainCase):
    async def test_next_turn_right_after(self):
        """验收 1：A 做完马上又开一轮（排着的、后来才开始的）——接着等，都做完了才停。"""
        pf = self.up()
        await pf.send("c-1", self.job("a"))
        self.chat(pf).submit(session.Task(self.job("b")))
        out = self.wait()
        await self.still(out, 1)
        self.touch("a")
        await self.until(lambda: self.texts(pf) == ["a 做完了"])
        await self.still(out)
        await pf.send("c-1", "/queue " + self.job("c"))    # 等的时候又来的，也等
        self.touch("b")
        await self.still(out)
        rows = drain.rows_of(self.h)
        self.assertEqual([(r["chat"], r["open"], r["base"], r["from"]) for r in rows], [("c-1", "c-1", "claude", "chat")])
        self.touch("c")
        await self.until(lambda: "r" in out)
        self.assertTrue(out["r"]["ok"])
        self.assertEqual([(s[1], s[2]) for s in self.swaps], [("go", [])])     # 说好要停了才停，没有被打断的
        self.assertEqual(self.texts(pf), ["a 做完了", "b 做完了", "c 做完了"])
        with open(os.path.join(registry.HOME, "perf", "restart-waits.jsonl"), encoding="utf-8") as f:
            r = json.loads(f.read())
        self.assertEqual((r["kind"], r["now"], r["cut"], {(w["chat"], w["base"], w["from"]) for w in r["waits"]}), ("platform", False, 0, {("c-1", "claude", "chat")}))
        self.assertGreaterEqual(r["waited"], 5)

    async def test_just_submitted(self):
        """刚交过去，状态里的 busy 还没写：也算在干活。"""
        pf = self.up()
        g, c = pf.gate, self.chat(pf)
        c.submit(self.job("a"))
        self.assertFalse(pf.meta("c-1").get("busy"))
        self.assertEqual(len(g.blockers({})), 1)
        await asyncio.sleep(0)                # 取走了，这一轮还没立起来
        for _ in range(200):
            self.assertTrue(g.blockers({}))
            if c.turn and c.turn.sent:
                break
            await asyncio.sleep(0.01)
        self.touch("a")
        await self.until(lambda: not g.blockers({}))
        self.assertEqual(self.texts(pf), ["a 做完了"])

    async def test_dead_worker_not_waited(self):
        """没有人取的队列：等多久都不会动，不等。里面派来的活（定时任务在等它的结果）当场报没做完，不会一直挡着。"""
        pf = self.up()
        c, task = self.chat(pf), session.Task("跑日报")
        c.queue.put_nowait(("x", None, None))
        c.queue.put_nowait((task, None, None))

        async def run():
            return await task.future
        t = pf.schedules.running["s1:abc"] = asyncio.create_task(run())
        t.add_done_callback(lambda _: pf.schedules.running.pop("s1:abc"))
        with patch.object(pf.schedules, "all", lambda: {"s1": {"name": "早报", "target": {"kind": "chat", "id": "c-1"}}}):
            pf.gate.blockers({})
            await asyncio.sleep(0.1)
            self.assertEqual(pf.gate.blockers({}), [])
        self.assertEqual(task.future.result()[0], "error")
        self.assertEqual([str(i[0]) for i in c.queue._queue], ["x"])      # 人说的话留着，重启后会接着做

    async def test_force(self):
        """验收 3：等着的时候点「立即重启」——马上执行，没做完的记下来接着做。"""
        pf = self.up()
        await pf.send("c-1", self.job("a"))
        out = self.wait()
        await self.still(out)
        t = time.time()
        drain.force(self.h)
        await self.until(lambda: "r" in out)
        self.assertLess(time.time() - t, 4)
        self.assertEqual(self.swaps[0][1:3], ("go", ["c-1"]))

    async def test_each_on_its_own(self):
        """验收 5：一个机器人一直在忙，别的照常重启。"""
        self.up()
        other = os.path.join(self.home, "bot")
        os.makedirs(other, exist_ok=True)
        registry.write_state(other, caps=[], pid=os.getpid(), chats={"x": {"busy": True, "since": "1"}})
        busy, free = self.wait(other), self.wait()
        await self.until(lambda: "r" in free)
        self.assertNotIn("r", busy)
        self.assertEqual([s[0] for s in self.swaps], [self.h])
        drain.cancel(other)
        await self.until(lambda: "r" in busy)
        self.assertIsNone(busy["r"])

    async def test_cancel_and_merge(self):
        """等着的能取消；又来一次合到同一次里，另一个来等的自己退出；等的时候不占着重启锁。"""
        pf = self.up()
        await pf.send("c-1", self.job("a"))
        out = self.wait(labels=["#1"], steps={"pull": True})
        await self.still(out, 1.2)
        a = drain.ask(self.h, labels=["#2"], steps={"try": None})
        self.assertEqual((a["labels"], a["steps"]), (["#1", "#2"], {"pull": True, "try": None}))
        self.assertIsNone(await asyncio.to_thread(drain.run, self.h, self.fail))
        lock = drain._flock(self.h, ".restart.lock")
        self.assertTrue(lock)
        lock.close()
        drain.cancel(self.h)
        await self.until(lambda: "r" in out)
        self.assertEqual((out["r"], self.swaps), (None, []))
        await self.until(lambda: pf.gate.phase is None)

    async def test_owner_is_the_lock(self):
        """谁在等看锁在谁手里，不看进程号：记着的进程号被别的 ccim 进程用掉了，照样认得出没有人在等，补起一个。"""
        pf = self.up()
        drain.ask(self.h)
        drain.edit(self.h, waiter=os.getpid(), touched=0)
        self.assertFalse(drain.owned(self.h))
        await self.until(lambda: "又起了一个" in self.swaps)
        self.assertNotEqual(pf.gate.phase, "hold")     # 没有人在等，不收住
        out = self.wait()
        await self.until(lambda: "r" in out)

    async def test_silent_process_not_stopped(self):
        """会回答的平台主循环卡住了：不替它做主去看 busy，说它没有响应；用户点了立即重启才停。"""
        self.up()
        for t in self.pfs:
            t.ticking.cancel()
        with patch.object(drain, "SILENT", 1), patch.object(drain, "FORCE", 1):
            out = self.wait()
            await self.still(out, 4)
            self.assertEqual(drain.problem(self.h), "silent")
            drain.force(self.h)
            await self.until(lambda: "r" in out)

    async def test_old_process(self):
        """被重启的还是旧版本（不会自己回答）：看它状态里的 busy，同样等到做完；进程已经不在了的不等。"""
        self.up(caps=())
        registry.write_state(self.h, chats={"a": {"busy": True, "since": "1"}, "k": {"busy": True, "kept": True}})
        out = self.wait()
        await self.still(out, 4)
        registry.write_state(self.h, chats={"a": {"busy": True, "since": "2"}})      # 又开了一轮
        await self.still(out, 4)
        registry.write_state(self.h, chats={"a": {"busy": False}})
        await self.until(lambda: "r" in out)
        registry.write_state(self.h, chats={"a": {"busy": True, "since": "3"}})
        self.runs["up"] = False
        out = self.wait()
        await self.until(lambda: "r" in out, 5)
        self.assertEqual(self.swaps[1][2], [])

    async def test_old_caller_limit(self):
        """旧版本发起、重启旧版本（代码已经先换过了）：照旧最多等一会儿，不会比以前更差。"""
        self.up(caps=())
        registry.write_state(self.h, chats={"a": {"busy": True, "since": "1"}})
        out = self.wait(limit=2)
        await self.until(lambda: "r" in out, 6)
        self.assertEqual(self.swaps[0][2], ["a"])

    def test_weixin_two_levels(self):
        st = {"chats": {"/p": {"u": {"busy": True, "since": "1", "asked": "查一下"}}, "/q": {"u": {"busy": False}}}}
        registry.write_state(self.h, **st)
        with patch.object(registry, "get", lambda p: {"kind": "weixin"}):
            self.assertEqual(drain.state_rows(self.h), [{"chat": "u", "title": "查一下", "since": "1"}])

    async def test_settling_not_forever(self):
        """收尾的事（做完了、结果还没取走）只等一小会儿。"""
        pf = self.up()
        pf.peer_results["t"], pf.peer_runs["t"] = {"done": True}, ("c-1", 0)
        self.assertEqual(len(pf.gate.blockers({})), 1)
        pf.gate.soft = {"t": time.time() - drain.SOFT - 1}
        self.assertEqual(pf.gate.blockers({}), [])

    async def test_soft_clock_restarts(self):
        """取消过一次、隔了很久再重启：后台任务从头等半小时，不沿用上次的时刻。"""
        pf = self.up()
        self.chat(pf).tasks = {"t": {"start": 1, "desc": "跑测试"}}
        pf.gate.soft = {"c-1": time.time() - session.BG_WAIT - 1}
        drain.ask(self.h)
        await self.until(lambda: pf.gate.id)
        await asyncio.sleep(0.6)
        self.assertEqual(len(pf.gate.rows), 1)

    async def test_remote_command_reopens(self):
        """收住之后别的电脑让这台执行命令：放开、照做、等它做完；已经被认领了就说过几秒再试。"""
        pf = self.up()
        await self.held(pf)
        with patch.object(self.P.remote_mod, "execute", lambda *a: (time.sleep(1), {"code": 0})[1]):
            run = asyncio.create_task(asyncio.to_thread(self.P.remote_exec, pf, {}, {}))
            await self.until(lambda: pf.remote_runs)
            await self.until(lambda: pf.gate.phase == "wait")
            self.assertEqual(await run, {"code": 0})
            await self.until(lambda: pf.gate.phase == "hold")
            drain.take(self.h, drain.load(self.h))
            with self.assertRaises(self.P.Problem):
                await asyncio.to_thread(self.P.remote_exec, pf, {}, {})

    async def test_background_task(self):
        """这一轮做完了、后台还有命令在跑：会话一停它也停了，等它；不会自己结束的只等半小时。"""
        pf = self.up()
        c = self.chat(pf)
        c.tasks = {"t": {"start": 1, "desc": "跑测试"}}
        self.assertEqual([(r["from"], r["soft"]) for r in pf.unsettled()], [("bg", session.BG_WAIT)])
        self.assertEqual(len(pf.gate.blockers({})), 1)
        pf.gate.soft = {"c-1": time.time() - session.BG_WAIT - 1}
        self.assertEqual(pf.gate.blockers({}), [])

    async def test_group_schedule_limited(self):
        """群里几个人一起跑的定时任务，有人在等额度刷新：不等。"""
        pf = self.up()
        pf.schedules.running["s1:abc"] = None
        chats = pf.chats()
        chats["m-c-1-dev"] = {"mention_of": "c-1", "limit": {"until": 1}}
        pf.store.write(chats)
        with patch.object(pf.schedules, "all", lambda: {"s1": {"name": "早报", "target": {"kind": "group", "id": "c-1"}}}):
            self.assertEqual(pf.unsettled(), [])

    async def test_schedule_counts(self):
        """定时任务在预检、在记结果：对话不忙也算；在等额度刷新的不算。"""
        pf = self.up()
        pf.schedules.running["s1:abc"] = None
        with patch.object(pf.schedules, "all", lambda: {"s1": {"name": "早报", "target": {"kind": "chat", "id": "c-1"}}}):
            self.assertEqual([(r["title"], r["from"], r["open"]) for r in pf.unsettled()], [("早报", "sched", "c-1")])
            self.chat(pf).b.save("c-1", limit={"until": 1})
            self.assertEqual(pf.unsettled(), [])


class HandshakeTests(DrainCase):
    async def test_take_checks_everything(self):
        """认领的那一下：它还收着、请求没改过、没过期、还是那个进程，哪样变了都认领不了。"""
        pf = self.up()
        await self.held(pf)
        a = drain.load(self.h)
        pf.ticking.cancel()                   # 主循环停在这里，看各种过时的样子
        s = drain._read(drain._f(self.h, drain.SAY))
        for bad in ({"until": time.time() - 1}, {"phase": "wait"}, {"pid": 1}, {"ver": 0}):
            drain._write(drain._f(self.h, drain.SAY), dict(s, **bad))
            self.assertIsNone(drain.take(self.h, a), bad)
        drain._write(drain._f(self.h, drain.SAY), s)
        b = drain.ask(self.h, delay=150, nokeep=True)      # 收住之后请求又改了
        self.assertIsNone(drain.take(self.h, a))
        self.assertIsNone(drain.take(self.h, b))
        self.assertEqual(drain.load(self.h)["id"], a["id"])

    async def test_changed_request_holds_again(self):
        """收住之后请求改了：放开、按新的重新等、重新收。"""
        pf = self.up()
        await self.held(pf)
        hold = pf.gate.hold
        drain.ask(self.h, labels=["#2"])
        await self.until(lambda: pf.gate.phase == "hold" and pf.gate.hold != hold)
        await self.until(lambda: drain.take(self.h, drain.load(self.h)))

    async def test_claimed_never_reopens_on_time(self):
        """认领之后，过了 30 秒、又来了新的请求都不放开；来的消息照样存着。没认领的到时间才放开。"""
        pf = self.up()
        await self.go(pf)
        pf.gate.until = time.time() - 100
        drain.ask(self.h, labels=["#2"])
        await asyncio.sleep(1)
        self.assertEqual(pf.gate.phase, "go")
        self.assertFalse(pf.gate.release("试试"))
        await pf.send("c-1", "正在停的时候说的")
        self.assertEqual(len(pf.meta("c-1")["handover"]), 1)

    async def test_leaves_by_itself(self):
        """认领了、还没停，认领它的进程就没了：平台看到自己被认领就退出，不用等人来停；停掉之后的事由启动器做。"""
        pf = self.up()
        out = []
        pf.gate.stop = lambda: out.append(1)
        await self.held(pf)
        self.assertEqual(out, [])
        drain.take(self.h, drain.load(self.h))
        self.own.close()
        self.own = None
        await self.until(lambda: out)
        await pf.send("c-1", "正在停的时候说的")
        self.assertEqual([x["text"] for x in pf.meta("c-1")["handover"]], ["正在停的时候说的"])

    async def test_cut_only_when_really_stopped(self):
        """立即重启、却一直没停下来：不留「被打断」的名单，那一轮照常做完，下次重启不再叫它接着做。真的停了才记。"""
        pf = self.up()
        await pf.send("c-1", self.job("a"))
        await self.until(lambda: self.chat(pf).turn and self.chat(pf).turn.sent)
        d = {"id": "r", "pid": 1}
        with patch.object(daemon, "halt", lambda *a: False), patch.object(runtime, "_tell", lambda *a: None):
            r = runtime._finish(self.h, d)
        self.assertEqual((r["ok"], r["online"], registry.read_state(self.h).get("restart_cut")), (False, True, None))
        await self.down(pf, cut=True)
        runtime.note_busy(self.h)
        self.assertEqual(registry.read_state(self.h)["restart_cut"]["chats"], ["c-1"])

    def test_same_request_never_twice(self):
        """认领那一下断在中间、请求的文件多留了一份，或者已经有结果了：都不算还没做的请求。"""
        registry.write_state(self.h, caps=[])
        a = drain.ask(self.h)
        ask = drain._read(drain._f(self.h, drain.ASK))
        d = drain.take(self.h, a)
        drain._write(drain._f(self.h, drain.ASK), ask)
        self.assertIsNone(drain.load(self.h))
        drain.finish(self.h, d, **DONE)
        drain._drop(drain._f(self.h, drain.DOING))
        self.assertIsNone(drain.load(self.h))
        self.assertIsNone(drain.run(self.h, self.fail))
        self.assertNotEqual(drain.ask(self.h)["id"], a["id"])

    def test_later_request_kept_whole(self):
        """认领了 A，又来了 B，等着的进程没了：接着做完 A，B 的编号、参数都在，另起一个等它。"""
        registry.write_state(self.h, caps=[])
        a = drain.ask(self.h, steps={"pull": "x"})
        drain.take(self.h, a)
        b = drain.ask(self.h, target="stable", now=True, caller={"process": "/p", "chat": "c-9"})
        did = []

        def work(d):
            did.append(d["id"])
            drain.finish(self.h, d, **DONE)
            drain._drop(drain._f(self.h, drain.DOING))
            return DONE
        drain.run(self.h, work)
        self.assertEqual((did, self.swaps), ([a["id"]], ["又起了一个"]))
        self.assertEqual(drain.load(self.h), b)
        self.runs["up"] = False
        drain.run(self.h, work)
        self.assertEqual((did, drain.load(self.h)), ([a["id"], b["id"]], None))

    def test_cannot_prepare_not_stopped(self):
        """要换的代码取不到：不停，说没有重启。"""
        self.runs["up"] = False
        a = drain.ask(self.h)
        self.assertIsNone(drain.run(self.h, self.fail, prepare=lambda a: (_ for _ in ()).throw(RuntimeError("取不到要换上的代码"))))
        self.assertEqual((drain.last(self.h)["id"], drain.last(self.h)["ok"], drain.load(self.h), drain.doing(self.h)), (a["id"], False, None, None))

    def test_parked_until_really_done(self):
        """等另一个进程换代码：它认领了、还在停都不算完；换成了才放行；取消、没换成的说清楚。立即重启也不能越过。"""
        p, b = self.h, os.path.join(self.home, "bot")
        os.makedirs(b, exist_ok=True)
        a = drain.ask(p)
        w = drain.ask(b, after={"path": p, "id": a["id"]}, now=True)
        self.assertEqual(drain.parked(w), "wait")
        registry.write_state(p, caps=[])
        d = drain.take(p, a)
        self.assertEqual((drain.load(p), drain.parked(w)), (None, "wait"))
        registry.write_state(b, caps=[])
        self.assertIsNone(drain.take(b, w))
        for ok, want in ((True, None), (False, "failed")):
            drain.finish(p, d, **dict(DONE, ok=ok))
            self.assertEqual(drain.parked(w), want)
        self.assertIsNone(drain.run(b, self.fail))
        self.assertEqual((drain.load(b), drain.last(b)["ok"]), (None, False))
        c = drain.ask(p)
        self.assertEqual(drain.parked({"after": {"path": p, "id": c["id"]}}), "wait")
        drain.cancel(p)
        self.assertEqual(drain.parked({"after": {"path": p, "id": c["id"]}}), "gone")


class HandoverTests(DrainCase):
    async def test_message_saved_and_done(self):
        """验收 2：确认能停之后来的消息——存好、不开工，起来后马上处理，只处理一次，没有「被打断」的话。"""
        pf = await self.chatted()
        await self.held(pf)
        await pf.send("c-1", "收住之后说的")
        self.assertFalse(self.chat(pf).busy)
        self.assertEqual(pf.gate.phase, "hold")     # 人说的话能存盘，不用反悔
        drain.take(self.h, drain.load(self.h))
        await self.until(lambda: pf.gate.phase == "go")
        await pf.send("c-1", "说好要停之后说的")
        pf.quitting = True
        await pf.send("c-1", "正在退出时说的")
        await self.down(pf)
        self.assertEqual(len(self.texts(pf)), 1)
        new = await self.boot()
        await self.until(lambda: len(self.texts(new)) == 4)
        self.assertEqual([x.split("收到：")[1] for x in self.texts(new)], ["先聊一句", "收住之后说的", "说好要停之后说的", "正在退出时说的"])
        self.assertEqual(self.rows(new, "note"), [])
        self.assertIsNone(new.meta("c-1").get("handover"))

    async def test_not_stopped_recovers(self):
        """30 秒没人来认领：自动恢复，收下的照常开始，过一会儿再试。"""
        pf = self.up()
        await self.held(pf)
        await pf.send("c-1", "等着")
        pf.gate.until = time.time() - 1
        await self.until(lambda: self.texts(pf))
        self.assertEqual((pf.gate.phase, self.texts(pf)), ("wait", ["收到：等着"]))
        self.assertIsNone(pf.meta("c-1").get("handover"))
        await self.until(lambda: not pf.unsettled())
        await asyncio.sleep(1)
        self.assertEqual(pf.gate.phase, "wait")
        pf.gate.retry_at = 0
        await self.until(lambda: pf.gate.phase == "hold")

    async def test_task_reopens(self):
        """收住之后来了派来的活（有人在等结果）：放开，照常做，做完再停。"""
        pf = self.up()
        await self.held(pf)
        t = session.Task(self.job("a"))
        self.chat(pf).submit(t)
        self.assertEqual(pf.gate.phase, "wait")
        await asyncio.sleep(1)
        self.assertEqual(pf.gate.phase, "wait")
        self.touch("a")
        self.assertEqual((await asyncio.wait_for(t.future, 10)), ("ok", "a 做完了"))
        await self.until(lambda: pf.gate.phase == "hold")

    async def test_new_session_reopens(self):
        """开新会话、退回这类存不了盘：先放开照常做；已经被认领了，开新会话直接改记录，退回说过会儿再试。"""
        pf = await self.chatted()
        self.assertTrue(pf.meta("c-1").get("session_id"))
        await self.held(pf)
        await self.chat(pf).reset()
        self.assertEqual(pf.gate.phase, "wait")
        await self.until(lambda: not pf.meta("c-1").get("session_id"))
        self.chat(pf).b.save("c-1", session_id="s-9")
        await self.until(lambda: pf.gate.phase == "hold")
        drain.take(self.h, drain.load(self.h))
        await self.chat(pf).reset()           # 刚被认领，主循环还没看到：也不会当成还能反悔
        self.assertIsNone(pf.meta("c-1").get("session_id"))
        with self.assertRaises(RuntimeError):
            await self.chat(pf).rewind(None, None, None)

    async def test_last_second_task(self):
        """被认领之后才到的任务、交回的结果：存好，起来后照来的先后接着做，等结果的那一方接得上。"""
        pf = self.up()
        await self.go(pf)
        chats = pf.chats()
        chats["c-1"]["jobs_in"] = {"k-0123456789": {"start": time.time()}}
        pf.store.write(chats)
        await pf.send("c-1", "用户先说的")
        self.assertTrue(pf.hand_back("c-1", {"type": "report", "title": "查资料", "text": "查到了", "chat": "w-x"}, "【查资料】查到了", 1))
        task = session.Task(self.job("a"))
        self.chat(pf).submit(task)
        jobs._watch(pf, "k-0123456789", "c-1", task, time.time())
        self.assertFalse(self.chat(pf).busy)
        self.assertEqual(len(pf.meta("c-1")["handover"]), 3)
        await self.down(pf)
        new = await self.boot()
        self.touch("a")
        await self.until(lambda: len(self.texts(new)) == 3)
        self.assertEqual(len(self.rows(new, "report")), 1)
        self.assertEqual(["用户先说的" in t and 1 or "【查资料】" in t and 2 or 3 for t in self.texts(new)], [1, 2, 3])
        self.assertIn("a 做完了", self.texts(new))
        await self.until(lambda: new.meta("c-1")["jobs_in"]["k-0123456789"].get("state") == "done")
        self.assertIsNone(new.meta("c-1").get("handover"))

    async def test_same_order_when_not_stopped(self):
        """没停成放开时，也是照来的先后：用户先说的在前，交回的结果在后。"""
        pf = self.up()
        await self.go(pf)
        await pf.send("c-1", "用户先说的")
        pf.hand_back("c-1", {"type": "report", "title": "查资料", "text": "查到了", "chat": "w-x"}, "【查资料】查到了", 1)
        drain._drop(drain._f(self.h, drain.DOING))      # 没动手就退回了
        await self.until(lambda: len(self.texts(pf)) == 2)
        self.assertIn("用户先说的", self.texts(pf)[0])
        self.assertIn("【查资料】", self.texts(pf)[1])

    async def test_speaker_kept(self):
        """多人群聊里收下的：按谁的权限跑原样带回，None、空字符串、访客编号不混；每条各自一轮；没记下是谁说的不做、说一声。"""
        pf = self.up()
        b = self.chat(pf).b
        said = []
        for fence in (None, "", "guest-1"):
            t = session.Task("任务")
            t.fence = fence
            said += [drain.record(t), drain.record(session.Speaker("一句话", fence))]
        said += [drain.record(session.Task("没有说话人的")), drain.record("对话自己的")]
        for x in said:
            drain.store(b, "c-1", x)
        rows = b.saved("c-1")["handover"]
        del rows[-1]["by"]
        b.save("c-1", handover=rows)
        got, lost = [], []
        chat = types.SimpleNamespace(agent="claude", submit=lambda p, **kw: got.append(p))
        drain.restore(b, "c-1", chat, lost=lambda: lost.append(1))
        self.assertEqual([(type(p).__name__, p.fence) for p in got[:6]],
                         [(k, f) for f in (None, "", "guest-1") for k in ("Task", "Speaker")])
        self.assertFalse(hasattr(got[6], "fence"))
        self.assertEqual((len(got), lost), (7, [1]))

    async def test_restored_one_by_one(self):
        """恢复时有一条没接上：只有它留着下次再试，别的照做；话真的交给 Agent 了才删记录。"""
        pf = self.up()
        b, c = self.chat(pf).b, self.chat(pf)
        for t in ("一", "二", "三"):
            drain.store(b, "c-1", drain.record(t))
        real = c.submit

        def submit(p, **kw):
            if p == "二":
                raise OSError("磁盘满了")
            return real(p, **kw)
        with patch.object(c, "submit", submit):
            drain.restore(b, "c-1", c)
        self.assertEqual(len(b.saved("c-1")["handover"]), 3)       # 还没轮到、没交过去
        await self.until(lambda: self.texts(pf) == ["收到：一", "收到：三"])
        self.assertEqual([x["text"] for x in b.saved("c-1")["handover"]], ["二"])

    async def test_restored_again_if_killed_before_handed(self):
        """恢复之后、话还没交给 Agent 又重启了：记录还在，起来再来一次，只做一次，也不算被打断。"""
        pf = self.up()
        drain.store(self.chat(pf).b, "c-1", drain.record("这句"))
        gate = asyncio.Event()
        real = session.Chat._connect

        async def slow(chat, kept=None):
            await gate.wait()
            await real(chat, kept)
        with patch.object(session.Chat, "_connect", slow):
            pf.take_held()
            await self.until(lambda: self.chat(pf).turn)
            await self.down(pf, cut=True)
        self.assertEqual(len(registry.read_state(self.h)["chats"]["c-1"]["handover"]), 1)
        self.assertIsNone(registry.read_state(self.h).get("restart_cut"))
        new = await self.boot()
        await self.until(lambda: self.texts(new))
        await asyncio.sleep(0.5)
        self.assertEqual(self.texts(new), ["收到：这句"])

    async def test_not_twice_when_released_again(self):
        """收下的还排着、没轮到时又收住、又放开（立即重启之后取消了）：不再交一遍。"""
        pf = self.up()
        b = self.chat(pf).b
        for x in (self.job("a"), "第二条"):
            drain.store(b, "c-1", drain.record(x))
        pf.take_held()
        await self.until(lambda: self.chat(pf).turn and self.chat(pf).turn.sent)
        await self.held(pf, now=True)
        drain.cancel(self.h)
        await self.until(lambda: pf.gate.phase is None)
        self.touch("a")
        await self.until(lambda: len(self.texts(pf)) == 2 and not pf.unsettled())
        self.assertEqual(self.texts(pf), ["a 做完了", "收到：第二条"])
        self.assertIsNone(b.saved("c-1").get("handover"))

    async def test_not_stored_twice_when_closed(self):
        """还没恢复完又要重启了：没轮到恢复的就留在盘上，不又存一份；放开了再交。"""
        pf = self.up()
        drain.store(self.chat(pf).b, "c-1", drain.record("这句"))
        await self.go(pf)
        pf.take_held()
        self.assertEqual(len(pf.meta("c-1")["handover"]), 1)
        drain._drop(drain._f(self.h, drain.DOING))
        await self.until(lambda: self.texts(pf) == ["收到：这句"])
        self.assertIsNone(pf.meta("c-1").get("handover"))

    async def test_report_cut_before_handed(self):
        """交回的结果刚开头、话还没交给 Agent 就立即重启：没存过盘的照旧记成没交过去的话，不能当成盘上有；和存过盘的合成一轮时两件都在。"""
        for stored in (False, True):
            pf = self.up()
            gate, real = asyncio.Event(), session.Chat._connect

            async def slow(chat, kept=None):
                await gate.wait()
                await real(chat, kept)
            with patch.object(session.Chat, "_connect", slow):
                if stored:
                    drain.store(self.chat(pf).b, "c-1", {"text": "【乙】好了", "by": None, "back": {"type": "report", "title": "乙", "text": "好了"}, "depth": 1})
                    pf.take_held()
                pf.hand_back("c-1", {"type": "report", "title": "甲", "text": "好了"}, "【甲】好了", 1)
                await self.until(lambda: self.chat(pf).turn)
                await self.down(pf, cut=True)
            new = await self.boot()
            await self.until(lambda: self.texts(new) and not new.unsettled())
            said = "".join(self.texts(new)[-2:])
            self.assertIn("【甲】好了", said)
            self.assertEqual(said.count("【乙】好了"), int(stored))
            self.assertIsNone(new.meta("c-1").get("handover"))
            await self.down(new)

    async def test_cut_with_mail_goes_first(self):
        """几个被打断的对话一个个错开唤醒：还收着消息的先来、不等，用户这时新说的不会跑到前面。"""
        pf = await self.chatted()
        chats = pf.chats()
        for c in ("c-2", "c-3"):
            chats[c] = {"type": "p2p", "temp": {"base": "claude", "dir": self.work}, "created": registry.now()}
        pf.store.write(chats)
        drain.store(self.chat(pf).b, "c-1", drain.record("先说的"))
        registry.write_state(self.h, restart_cut={"at": "1", "chats": ["c-2", "c-3", "c-1"]})
        await self.down(pf)
        self.clear()
        new = self.up()
        await new.adopt()
        with patch.object(runtime, "after_restart_note", lambda p, stop=None: ([], [])):
            t = asyncio.create_task(cli._after_restart(self.h, new.channel, new, cli.logging.getLogger("t"), new.gate))
            await asyncio.sleep(0.1)
            await new.send("c-1", "/queue 后说的")
            await self.until(lambda: len(self.texts(new)) == 4)
            t.cancel()
        self.assertEqual([x[3:] for x in self.texts(new)[2:]], ["先说的", "后说的"])

    async def test_stop_drops_held(self):
        """收下还没做的，用户点了停下：不做了。"""
        pf = self.up()
        await self.held(pf)
        await pf.send("c-1", "算了")
        await self.chat(pf).stop()
        self.assertIsNone(pf.meta("c-1").get("handover"))
        self.assertEqual(pf.gate.live, {})

    async def test_sources_pause(self):
        """正要重启时到点的定时任务不取、下一次的时间不动：起来后马上跑。"""
        pf = self.up()
        await self.go(pf)
        with patch.object(pf.schedules, "all", lambda: self.fail("不该取")):
            await pf.schedules._tick()
        with self.assertRaises(Exception), patch.object(pf.schedules, "get", lambda s: {}):
            pf.schedules.run_now("s1")

    async def test_cut_first_then_held(self):
        """立即重启打断的对话又收下了一句：先接着做打断的，再处理这句；话真的交过去了才从名单里划掉。"""
        pf = await self.chatted()
        registry.write_state(self.h, restart_cut={"at": "1", "chats": ["c-1"]})
        drain.store(self.chat(pf).b, "c-1", drain.record("还有这句"))
        await self.down(pf)
        seen, real = [], session.Chat.handed

        def handed(chat, *a, **kw):
            seen.append((registry.read_state(self.h).get("restart_cut") or {}).get("chats"))
            return real(chat, *a, **kw)
        with patch.object(session.Chat, "handed", handed):
            new = await self.boot()
            await self.until(lambda: len(self.texts(new)) == 3)
        self.assertEqual(seen, [["c-1"], None])
        self.assertIn("被 ccim 重启打断了", self.texts(new)[1])
        self.assertEqual(self.texts(new)[2], "收到：还有这句")


class HttpTests(PlatformCase):
    """重启那几秒的接口：说收到就一定存好了；做不到的请对方过几秒再试。"""
    def setUp(self):
        super().setUp()
        self.gate = drain.Gate(self.pf.home, self.pf)
        self.addCleanup(drain.GATES.clear)
        self.cid = self.api("POST", "/api/chat/new", {"temp": {"base": "hermes"}})[1]["id"]
        self.gate.phase = "go"
        with open(drain._f(self.pf.home, drain.DOING), "w") as f:
            json.dump({"id": "r", "pid": os.getpid()}, f)

    def test_saved_before_reply(self):
        real = self.pf.send

        async def slow(*a, **kw):
            await asyncio.sleep(0.5)
            return await real(*a, **kw)
        with patch.object(self.pf, "send", slow):
            st, d = self.api("POST", "/api/chat/send", {"id": self.cid, "text": "这句"})
        self.assertEqual((st, [x["text"] for x in self.pf.meta(self.cid)["handover"]]), (200, ["这句"]))

    def test_not_saved_is_not_ok(self):
        with patch.object(drain, "store", side_effect=OSError("磁盘满了")):
            st, d = self.api("POST", "/api/chat/send", {"id": self.cid, "text": "这句"})
        self.assertNotEqual(st, 200)
        self.assertFalse(self.pf.meta(self.cid).get("handover"))

    def test_others_told_to_retry(self):
        for path in ("/api/peer/task", "/api/peer/job", "/api/remote/exec", "/api/chat/mention", "/api/chat/stop"):
            self.assertEqual(self.api("POST", path, {"id": self.cid, "text": "x"})[0], 503, path)
        self.gate.sealed = True
        self.assertEqual(self.api("POST", "/api/chat/send", {"id": self.cid, "text": "x"})[0], 503)

    def test_claimed_before_seen(self):
        """已经被认领、主循环还没看到：别的电脑派来的任务、命令不接；没被认领就放开，接下来照常做。"""
        from ccim import jobs, platform
        aid = "a-1"
        p = patch.object(platform.agents, "get", lambda a: {"id": "a-1", "name": "甲", "base": "hermes"} if a == "a-1" else None)
        p.start()
        self.addCleanup(p.stop)
        job = {"id": "k-0123456789", "of": "w-1", "machine": "m1", "text": "做", "agent": aid}
        got = []
        for claimed in (True, False):
            self.gate.phase = "hold"
            if not claimed:
                os.unlink(drain._f(self.pf.home, drain.DOING))
            n = len(self.pf.chats())
            with patch.object(session.Chat, "submit", lambda c, t, **k: got.append(getattr(t, "job", None))), patch.object(platform.remote_mod, "execute", lambda *a: "跑了"):
                fs = [lambda: self.pf.run(self.pf.peer_task("m-x-1", aid, "做", "群", kind="mention", of="w-1")), lambda: self.pf.call(jobs.begin_far, self.pf, job),
                      lambda: platform.remote_exec(self.pf, {}, {})]
                for f in fs:
                    self.gate.phase = "hold"
                    if claimed:
                        with self.assertRaises(platform.Busy) as e:
                            f()
                        self.assertEqual(e.exception.status, 503)
                    else:
                        self.assertTrue(f())
                        self.assertEqual(self.gate.phase, "wait")
            self.assertEqual((len(self.pf.chats()) - n, len(got)), (0, 0) if claimed else (2, 2))
        self.assertEqual(got[1], "k-0123456789")


class NoteTests(TmpHome):
    def setUp(self):
        super().setUp()
        self.h = os.path.join(self.tmp.name, "platform")
        p = patch.object(registry, "get", lambda p: {"kind": "platform", "channel": "web"})
        p.start()
        self.addCleanup(p.stop)

    def test_note_gives_up_on_exit(self):
        """在等别的机器人起来时又要退出了：马上让开，不拖住进程；要说的留着下次说。"""
        registry.write_state(self.h, started="9", online=True, restart_reports=[{"chat": "c-1", "since": "1", "paths": [self.h, "/没起来的"], "label": "重启"}])
        with patch.object(daemon, "running", lambda p: p == self.h):
            self.assertEqual(runtime.after_restart_note(self.h, stop=lambda: True)[1], [])
        self.assertEqual(len(registry.read_state(self.h)["restart_reports"]), 1)

    def test_note_says_failed(self):
        """发起重启的对话里：没换成就说没成功，不说「已上线」。"""
        registry.write_state(self.h, online=True, python="/dev/py", started="9999")
        me = {"process": os.path.realpath(self.h), "chat": "c-1", "label": "上线 #1"}
        drain._write(drain._f(self.h, drain.DOING), {"id": "r", "callers": [me, dict(me, process="/别的")]})
        runtime.note_callers(self.h)
        self.assertEqual([x["chat"] for x in registry.read_state(self.h)["restart_reports"]], ["c-1"])
        drain._write(drain._f(self.h, drain.LAST), {"id": "r", "ok": False, "online": True, "back": False, "err": "不是快进"})
        drain._drop(drain._f(self.h, drain.DOING))
        with patch.object(daemon, "running", lambda p: (1, "bg")):
            _, notes = runtime.after_restart_note(self.h)
        self.assertEqual(notes[0][0], "c-1")
        self.assertTrue(notes[0][1].startswith("上线 #1没有成功：") and "不是快进" in notes[0][1], notes)


class StopTests(TmpHome):
    def test_stop_means_gone(self):
        """停一个不肯退的进程：等够了还在，不说停了，进程号留着；不强杀。"""
        h = os.path.join(self.tmp.name, "p")
        p = subprocess.Popen([sys.executable, "-c", "import signal,time\nsignal.signal(15,signal.SIG_IGN)\nprint('ccim',flush=True)\ntime.sleep(60)", "ccim.cli", "run", h, "--channel", "web"], stdout=subprocess.PIPE)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.addCleanup(p.stdout.close)
        p.stdout.readline()
        registry.write_state(h, pid=p.pid, mode="bg", online=True)
        with patch.object(daemon, "STOP_WAIT", 1), patch.object(daemon, "is_always", lambda p: False):
            self.assertFalse(daemon.halt(h, p.pid))
            with self.assertRaises(SystemExit):
                daemon.stop(h)
        self.assertEqual((p.poll(), registry.read_state(h)["pid"]), (None, p.pid))

    def test_pid_reused(self):
        """状态里的进程号被另一个项目的 ccim 进程用掉了：不当成它，也不去停它。"""
        with patch.object(daemon, "_cmdline", lambda pid: "python -m ccim.cli run /别的项目 --channel web"):
            daemon._ps_seen.clear()
            registry.write_state("/这个项目", pid=os.getpid())
            self.assertIsNone(daemon.running("/这个项目"))
            self.assertTrue(daemon.halt("/这个项目", os.getpid()))
            registry.write_state("/别的项目", pid=os.getpid())
            self.assertTrue(daemon.running("/别的项目"))
        daemon._ps_seen.clear()

    def test_exact_match(self):
        """等着重启它的进程、路径只是开头一样的另一个项目：都不是它。"""
        for args, want in (("py -P -m ccim.cli run /a/p --channel web --mode always", True), ("py -P -m ccim.cli run /a/p2 --channel web --mode always", False),
                           ("py -P -m ccim.cli run /a/p x --channel web", False), ("py -P -m ccim.cli safe-restart-run /a/p --asked", False),
                           ("py -I -S /h/.ccim/launcher/launcher-1.py /h/.ccim/projects/1 /a/p", False)):
            for mode in ("fg", "always"):
                self.assertEqual(daemon._runs(args, "/a/p", mode), want, args)
        self.assertTrue(daemon._runs("py /x/bin/ccim", "/a/p", "fg"))
        self.assertFalse(daemon._runs("py /x/bin/ccim", "/a/p", "always"))

    def test_one_at_a_time(self):
        h = os.path.join(self.tmp.name, "p")
        lock = daemon.run_lock(h)
        with self.assertRaises(SystemExit):
            daemon.run_lock(h, 0.3)
        lock.close()
        daemon.run_lock(h, 0.3).close()

    def test_channel_file_locked(self):
        """升级稳定版和切换试用同时改 channel.json：都在，不互相覆盖。"""
        ts = [threading.Thread(target=lambda k=k: [runtime._save_channel(**{f"{k}{i}": i}) for i in range(30)]) for k in "abcd"]
        [t.start() for t in ts], [t.join() for t in ts]
        self.assertEqual(len(runtime._channel()), 120)

    def test_join_in_chat_returns(self):
        """对话里跑 ccim join：平台要重启，交代完就返回，不在这里等；第一次加入、不带 --restart 也不出错。"""
        from ccim import peers, platform
        args = types.SimpleNamespace(leave=False, host="h", code="1", restart=False)
        with patch.object(platform, "ensure_registered", lambda: ("/h", {})), patch.object(platform, "url", lambda: "x"), patch.object(peers, "hub_url", lambda h: "u"), \
                patch.object(peers, "_load", lambda *a: None), patch.object(peers, "join", lambda *a: "总控"), patch.object(peers, "report", lambda *a, **k: None), \
                patch.object(peers, "identity", lambda: {"name": "x"}), patch.object(daemon, "running", lambda p: (1, "bg")), patch.object(daemon, "is_always", lambda p: True), \
                patch.object(daemon, "linger", lambda: True), patch.object(runtime, "schedule_restart", lambda *a, **k: {"id": "r"}), \
                patch.object(runtime, "follow", lambda *a: self.fail("不该等")), patch.dict(os.environ, {"CCIM_CHAT": "c-1"}), patch("builtins.print"):
            cli.cmd_join(args)


class SwapTests(DrainCase):
    def test_promote_restarts_each(self):
        """升级稳定版：各自去等，还在忙的不挡别的；说结果时它还在等就照实说。"""
        ask = {}
        with patch.object(runtime, "build_stable", lambda: "1-new"), patch.object(runtime, "_channel", lambda: {"current": "1-old"}), \
                patch.object(runtime, "_save_channel", lambda **k: None), patch.object(runtime, "_prune", lambda: None), \
                patch.object(registry, "all_projects", lambda: {"/a": {}, "/b": {}}), patch.object(runtime, "proc_label", lambda p: p), \
                patch.object(runtime, "which", lambda *a: ("py", "稳定版 1-new")), patch.object(runtime, "stable_python", lambda v=None: "/s/bin/python"), \
                patch.object(runtime, "schedule_restart", lambda p, **k: ask.setdefault(p, dict(k, id=p))), patch.dict(os.environ, {"CCIM_PROCESS": ""}), \
                patch.object(drain, "result", lambda p, aid, timeout=None: None if p == "/a" else {"ok": True}):
            _, results = runtime.promote(wait=0)
        self.assertEqual(results, ["/a还在等手头的对话做完，做完自动换上", "/b已升级到 1-new"])
        self.assertEqual({k["old"] for k in ask.values()}, {"1-old"})

    def test_older_version_gets_held(self):
        """换上的是不认识交接的旧版本：对话自己的消息、交回的结果改记成它认识的，起来后会唤醒；指明了说话人的留着不做，说一声，换回来也不补做。"""
        rows = [{"id": "1", "text": "这句", "by": None}, {"id": "2", "text": "访客说的", "by": {"fence": "guest-1", "who": None}},
                {"id": "3", "text": "主人在群里说的", "by": {"fence": "", "who": None}}, {"id": "4", "text": "【结果】", "by": None, "back": {}, "depth": 1}, {"id": "5", "text": "没记下"}]
        registry.write_state(self.h, chats={"c-1": {"handover": rows}, "c-2": {"title": "x"}})
        web = os.path.join(registry.pdir(self.h), "web")
        os.makedirs(web, exist_ok=True)
        open(os.path.join(web, "c-1.jsonl"), "w").close()
        runtime._held_to_old(self.h)
        st = registry.read_state(self.h)
        c = st["chats"]["c-1"]
        self.assertEqual((c["unsent"], st["restart_cut"]["chats"]), ({"now": None, "later": ["这句", "【结果】"]}, ["c-1"]))
        self.assertEqual([(x["id"], x["told"]) for x in c["handover"]], [("2", True), ("3", True), ("5", True)])
        with open(os.path.join(web, "c-1.jsonl"), encoding="utf-8") as f:
            self.assertEqual([json.loads(x)["text"] for x in f], [runtime.NOT_DONE] * 3)
        got = []
        b = types.SimpleNamespace(home=self.h, saved=lambda cid: registry.read_state(self.h)["chats"][cid],
                                  save=lambda cid, **k: registry.write_state(self.h, chats={cid: dict(registry.read_state(self.h)["chats"][cid], **k)}))
        drain.restore(b, "c-1", types.SimpleNamespace(submit=lambda *a, **k: got.append(a)))
        self.assertEqual((got, registry.read_state(self.h)["chats"]["c-1"]["handover"]), ([], None))

    async def test_weixin_and_feishu_take_held(self):
        """飞书、微信机器人的对话：交接时收下的消息起来后也接着处理。"""
        from ccim import bridge, weixin_hub
        got = []
        chat = types.SimpleNamespace(agent="codex", submit=lambda p, message_id=None, **k: (got.append((str(p), message_id)), p.on_sent()))
        proj = os.path.join(self.home, "p")
        rows = {"u-1": {"type": "p2p", "handover": [{"id": "1", "text": "飞书里说的", "mid": "om_1", "by": None}]}, "u-2": {}}
        registry.write_state(self.h, chats=rows)
        b = bridge.Bridge(self.h, {})
        with patch.object(b, "chat", lambda cid, t: chat):
            b.take_held()
        registry.write_state(self.h, chats={proj: rows})
        hub = weixin_hub.Hub(self.h, {})
        with patch.object(hub, "projects", lambda: [(proj, {})]), patch.object(hub.bridge(proj, {}), "chat", lambda cid, t: chat):
            hub.take_held()
        self.assertEqual(got, [("飞书里说的", "om_1")] * 2)
        self.assertEqual(registry.read_state(self.h)["chats"][proj]["u-1"]["handover"], None)
        self.assertEqual(hub.unsettled(), [])

    def test_resume_text_given(self):
        """话交过去了、还不知道对方收没收下：原话带上，说明是同一句。"""
        t = runtime.resume_text({"unsent": {"now": "写个脚本", "later": [], "given": True}})
        self.assertTrue(t.startswith(runtime.GIVEN))
        self.assertIn("写个脚本", t)


class SentTests(unittest.IsolatedAsyncioTestCase):
    """话已经交过去的，重启后不再重复交一遍（接 #644）：Codex 有回执，ACP、DeepSeek 没有回执。"""
    def note(self, t, cls=session.Chat):
        saved = {}
        c = types.SimpleNamespace(turn=t, current=("帮我写个脚本", None), queue=session.Line(), chat_id="w-1",
                                  b=types.SimpleNamespace(save=lambda cid, **k: saved.update(k)))
        cls._note_unsent(c)
        return saved.get("unsent")

    def test_silent_turn(self):
        t = session.Turn()
        self.assertEqual(self.note(t), {"now": "帮我写个脚本", "later": []})             # 还没交过去
        t.sent = time.monotonic()
        self.assertIsNone(self.note(t))                                                 # 交过去了，还没动静
        t.unsure = True
        self.assertEqual(self.note(t)["given"], True)                                   # 没有回执的：带上原话，说明是同一句

    async def test_codex_marks_sent(self):
        """Codex 回了 turn/start 就算交过去了，不用等它说话。"""
        seen = []

        class Srv:
            proc = types.SimpleNamespace(returncode=None)
            turn_id = thread = None
            events = asyncio.Queue()

            async def call(self, m, p=None):
                return {"thread": {"id": "t1"}, "turn": {"id": "u1"}}

            async def close(self):
                pass

            def last_error(self):
                return None
        srv = Srv()

        async def start(*a):
            return srv
        c = object.__new__(codex.CodexChat)
        c.__dict__.update(current=("写", None), stopping=False, session_id="t1", fork_from=None, effort=None, model=None, fast=None, chat_id="w-1", turn=session.Turn(),
                          b=types.SimpleNamespace(path="/", home="/x", saved=lambda c: {}, save=lambda *a, **k: None))
        with patch.object(codex.AppServer, "start", start), patch.object(codex, "mcp_config", lambda e: {}):
            run = asyncio.create_task(c._run_app(c.turn, "codex", "写", None, {}))
            await asyncio.sleep(0.05)
            seen.append((bool(c.turn.sent), self.note(c.turn)))
            srv.events.put_nowait({"method": "turn/completed", "params": {"turn": {"id": "u1", "status": "completed"}}})
            await run
        self.assertEqual(seen, [(True, None)])

    def test_bases_mark_sent(self):
        """每种底座都要记：漏了的话，重启后它会看到两遍同一句话。"""
        import inspect
        for mod in (codex, acp, dsh):
            self.assertIn("self.handed(t", inspect.getsource(mod), mod.__name__)


if __name__ == "__main__":
    unittest.main()
