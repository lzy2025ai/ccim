"""平台重启不打断正在干活的对话（#1151）：真的平台、会话、托管进程，Claude 换成 fake_claude.py，不联网。
「重启」就是把一个平台停掉、在同一个主目录里再起一个。"""
import asyncio, json, os, shutil, socket, sys, tempfile, time, types, unittest
from unittest.mock import patch

from ccim import acp, agents, cli, drain, dsh, keep, keeper, registry, runtime, session, share
from tests.test_appconn import TmpHome

FAKE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_claude.py")


class KeepCase(TmpHome, unittest.IsolatedAsyncioTestCase):
    ON = "all"

    def setUp(self):
        super().setUp()
        from ccim import platform
        self.P = P = platform
        short = tempfile.mkdtemp(prefix="ck", dir="/tmp")     # unix socket 的路径不能太长
        self.addCleanup(shutil.rmtree, short, True)
        cli = os.path.join(short, "claude")
        with open(cli, "w") as f:
            f.write(f"#!/bin/sh\nexec {sys.executable} -I {FAKE}\n")
        os.chmod(cli, 0o755)
        home = self.home = os.path.realpath(self.tmp.name)
        self.short = short
        for p in (patch.dict(os.environ, {"HOME": home}), patch.object(session, "CLI", cli), patch.object(keep, "_dir", lambda: short),
                  patch.object(acp, "ROOT", os.path.join(home, "acp")), patch.object(dsh, "ROOT", os.path.join(home, "dsh")),
                  patch.object(registry, "global_config", lambda: {"keep_turns": self.ON}),
                  patch.object(P.board_mod, "refresh_brief", lambda *a, **kw: None)):
            p.start()
            self.addCleanup(p.stop)
        self.h = os.path.join(home, "platform")
        os.makedirs(self.h, exist_ok=True)
        self.work = os.path.join(home, "work")
        os.makedirs(self.work, exist_ok=True)
        registry.write_state(self.h, chats={"c-1": {"type": "p2p", "temp": {"base": "claude", "dir": self.work}, "created": registry.now()}})

    async def asyncTearDown(self):
        for c in keep.found(self.h):
            await keep.drop(c)

    def platform(self):
        P = self.P
        entry = {"kind": "platform", "channel": "web", "port": 18994}
        pf = P.Platform(self.h, entry)
        ch = pf.channel = P.WebChannel(self.h, entry, None, {"platform": pf})
        ch.platform = pf
        ch.events.tag = lambda ev: share.tag(pf, ev)
        pf.loop = asyncio.get_running_loop()
        return pf

    async def restart(self, pf, crash=False, between=None):
        """停掉 pf，起一个新的。crash：直接没了，来不及交代。返回 (新平台, 接上了哪些)。"""
        if crash:
            for b in pf.bridges.values():
                for c in b.chats.values():
                    link = c.link or c.taking
                    if link:
                        link.frozen, c.left_to_keeper = True, True
                    c.worker and c.worker.cancel()
            await asyncio.sleep(0.3)
        else:
            await pf.shutdown()
        if between:
            between()
            await asyncio.sleep(0.4)
        new = self.platform()
        return new, await new.adopt()

    async def until(self, f, secs=15):
        end = time.monotonic() + secs
        while time.monotonic() < end:
            r = f()
            if r:
                return r
            await asyncio.sleep(0.03)
        self.fail("等不到：" + (f.__doc__ or "条件成立"))

    def script(self, *steps):
        return "脚本：" + json.dumps(list(steps), ensure_ascii=False)

    def f(self, name):
        return os.path.join(self.work, name)

    def touch(self, name):
        open(self.f(name), "w").close()

    def rows(self, pf, kind="answer"):
        return [r for r in pf.channel.logs.read("c-1") if r.get("type") == kind]

    def chat(self, pf):
        return pf._bridge("c-1").chat("c-1", "p2p")

    def steps(self, pf):
        return (pf.channel.progress_of.get("c-1") or {}).get("steps") or []


class KeepTests(KeepCase):
    async def test_turn_survives(self):
        """重启前做了一步、停机时又做了一步、起来后做完：一条回答，步骤、中途说的话都在，开始时间不变。"""
        pf = self.platform()
        await pf.send("c-1", self.script(["say", "先看看"], ["bash", "echo one"], ["wait", self.f("a")], ["say", "停机时说的"], ["touch", self.f("went")],
                                         ["wait", self.f("b")], ["bash", "echo two"], ["done", "做完了"]))
        await self.until(lambda: len(self.steps(pf)) == 1 and self.chat(pf).kept_on)
        since = pf.meta("c-1")["since"]
        self.assertFalse(self.chat(pf).unsettled())                     # 重启不用等它
        new, taken = await self.restart(pf, between=lambda: self.touch("a"))
        self.assertTrue(os.path.exists(self.f("went")))                 # 平台不在时它接着干
        self.assertEqual(taken, {"c-1"})
        self.assertTrue(self.chat(new).busy)
        await self.until(lambda: [x[1] for x in (new.channel.progress_of.get("c-1") or {}).get("said", [])] == ["先看看", "停机时说的"])
        self.assertEqual((new.meta("c-1")["busy"], new.meta("c-1")["since"]), (True, since))
        self.assertEqual(self.rows(new), [])
        self.touch("b")
        r = (await self.until(lambda: self.rows(new)))[0]
        self.assertEqual((r["text"], r["state"], len(r["steps"])), ("做完了", "done", 2))
        self.assertEqual([x[1] for x in r["said"]], ["先看看", "停机时说的", "做完了"])
        await self.until(lambda: not self.chat(new).busy)
        self.assertEqual(self.rows(new, "note"), [])                    # 没有「重启打断了」之类的话
        self.assertFalse(new.meta("c-1").get("kept"))
        await new.send("c-1", "再问一句")                                # 同一个会话接着聊
        r = (await self.until(lambda: self.rows(new)[1:]))[0]
        self.assertTrue(r["text"].startswith("收到："))
        self.assertEqual(r["steps"], [])
        await new.shutdown()
        await self.until(lambda: not keep.found(self.h))                # 没在干活的：停下就收掉，不留进程

    async def test_restart_while_starting(self):
        """会话还在启动、话还没交给 Claude 时重启（#644）：等它交过去再走，照样不断。"""
        real = session.Chat._connect

        async def slow(chat, kept=None):
            await asyncio.sleep(0 if kept else 1)
            await real(chat, kept)
        with patch.object(session.Chat, "_connect", slow):
            pf = self.platform()
            await pf.send("c-1", self.script(["wait", self.f("a")], ["bash", "echo"], ["done", "做完了"]))
            await self.until(lambda: self.chat(pf).turn)
            self.assertFalse(self.chat(pf).kept_on)
            new, taken = await self.restart(pf, between=lambda: self.touch("a"))
        self.assertEqual(taken, {"c-1"})
        r = (await self.until(lambda: self.rows(new)))[0]
        self.assertEqual((r["text"], r["state"], len(r["steps"])), ("做完了", "done", 1))
        self.assertEqual(self.rows(new, "note"), [])

    async def test_restart_starting_too_slow(self):
        """启动得太久、等不及：重启后带着原话重新开始。"""
        async def never(chat, kept=None):
            await asyncio.sleep(60)
        with patch.object(session, "START_WAIT", 0.3), patch.object(session.Chat, "_connect", never):
            pf = self.platform()
            await pf.send("c-1", "查一下这个报错")
            await self.until(lambda: self.chat(pf).turn)
            new, taken = await self.restart(pf)
        self.assertEqual(taken, set())
        self.assertIn("查一下这个报错", new.meta("c-1")["unsent"]["now"])
        self.assertTrue(await new.resume_cut("c-1"))
        r = (await self.until(lambda: [x for x in self.rows(new) if x["state"] == "done"]))[0]
        self.assertIn("查一下这个报错", r["text"])
        self.assertFalse(new.meta("c-1").get("unsent"))

    async def test_done_while_away(self):
        """平台不在的时候做完了：起来后把回答发出来。再重启一次不会重复发。"""
        pf = self.platform()
        await pf.send("c-1", self.script(["wait", self.f("a")], ["done", "好了"]))
        await self.until(lambda: self.chat(pf).kept_on)
        new, _ = await self.restart(pf, between=lambda: self.touch("a"))
        await self.until(lambda: self.rows(new))
        await self.until(lambda: not self.chat(new).busy)
        again, taken = await self.restart(new)
        self.assertEqual(taken, set())
        self.assertEqual([r["text"] for r in self.rows(again)], ["好了"])

    async def test_crash_twice(self):
        """进程直接没了（没来得及交代），连着两次，照样接得上。"""
        pf = self.platform()
        await pf.send("c-1", self.script(["bash", "echo 1"], ["wait", self.f("a")], ["bash", "echo 2"], ["wait", self.f("b")], ["done", "好了"]))
        await self.until(lambda: len(self.steps(pf)) == 1 and self.chat(pf).kept_on)
        pf, _ = await self.restart(pf, crash=True)
        self.touch("a")
        await self.until(lambda: len(self.steps(pf)) == 2)
        pf, _ = await self.restart(pf, crash=True)
        self.touch("b")
        r = (await self.until(lambda: self.rows(pf)))[0]
        self.assertEqual((r["text"], len(r["steps"])), ("好了", 2))

    async def test_answer_not_sent_twice(self):
        """回答已经发出去、还没收尾时断了：接上后不再发一遍。"""
        pf = self.platform()
        with patch.object(keep.Link, "trim", lambda self, *a, **kw: None):
            await pf.send("c-1", self.script(["done", "好了"]))
            await self.until(lambda: self.rows(pf))
            await self.until(lambda: not self.chat(pf).busy)
            pf, taken = await self.restart(pf, crash=True)
        self.assertEqual(taken, {"c-1"})
        await self.until(lambda: not self.chat(pf).busy)
        self.assertEqual(len(self.rows(pf)), 1)
        self.assertNotIn("c-1", pf.channel.progress_of)

    async def test_pending_approval(self):
        """等审批时重启：旧卡片作废，新的卡片批准后接着做。"""
        pf = self.platform()
        await pf.send("c-1", self.script(["wait", self.f("a")], ["perm", "rm x"], ["done", "好了"]))
        await self.until(lambda: self.chat(pf).kept_on)
        self.touch("a")
        old = pf._bridge("c-1").approvals
        await self.until(lambda: old.pending)
        new, _ = await self.restart(pf)
        self.assertFalse(old.pending)
        ap = new._bridge("c-1").approvals
        pid = await self.until(lambda: next(iter(ap.pending), None))
        ap.resolve(pid, "allow")
        r = (await self.until(lambda: self.rows(new)))[0]
        self.assertEqual([x[1] for x in r["said"]], ["批准结果：allow", "好了"])

    async def test_tools_after_restart(self):
        """接上之后 ccim 的工具照常能用；断开时正在跑的，会产生效果的不重来。"""
        calls, block = [], asyncio.Event()

        def tools(chat):
            async def slow(args):
                calls.append(args["n"])
                if args["n"] == 1:
                    await block.wait()
                return {"content": [{"type": "text", "text": f"第 {args['n']} 次"}]}
            return [session.tool("slow", "慢", {"n": int})(slow)]
        with patch.object(session.Chat, "_tool_list", tools):
            pf = self.platform()
            await pf.send("c-1", self.script(["wait", self.f("a")], ["tool", "slow", {"n": 1}], ["tool", "slow", {"n": 2}], ["done", "好了"]))
            await self.until(lambda: self.chat(pf).kept_on)
            self.touch("a")
            await self.until(lambda: calls == [1])
            new, _ = await self.restart(pf)
            r = (await self.until(lambda: self.rows(new)))[0]
        self.assertEqual(calls, [1, 2])
        self.assertEqual([x[1] for x in r["said"]], ["工具说：" + keep.LOST_CALL, "工具说：第 2 次", "好了"])

    async def test_followup_and_queue(self):
        """重启前补充的话还在步骤里，排队的消息做完后照常处理。"""
        pf = self.platform()
        await pf.send("c-1", self.script(["wait", self.f("a")], ["bash", "echo"], ["done", "好了"]))
        await self.until(lambda: self.chat(pf).kept_on)
        self.assertTrue(await self.chat(pf).inject("顺便看看"))
        self.chat(pf).submit("下一件")
        new, _ = await self.restart(pf, between=lambda: self.touch("a"))
        await self.until(lambda: any("下一件" in r["text"] for r in self.rows(new)))
        self.assertEqual(self.rows(new)[0]["steps"][0], "收到补充：顺便看看")
        self.assertEqual(sum("下一件" in r["text"] for r in self.rows(new)), 1)

    async def test_stop_after_restart(self):
        """接上之后照样能停；停的那一刻正好重启，也当成已停止，不当出错。"""
        pf = self.platform()
        await pf.send("c-1", self.script(["bash", "echo"], ["wait", self.f("a")], ["done", "好了"]))
        await self.until(lambda: self.chat(pf).kept_on)
        new, _ = await self.restart(pf)
        await self.until(lambda: len(self.steps(new)) == 1)
        self.assertTrue(await self.chat(new).stop())
        await self.until(lambda: not self.chat(new).busy)
        self.assertEqual([(r["text"], r["state"]) for r in self.rows(new)], [("已停止。", "stopped")])

        await new.send("c-1", self.script(["wait", self.f("a")], ["done", "好了"]))
        await self.until(lambda: self.chat(new).kept_on)
        self.chat(new).link.note("stop")
        again, _ = await self.restart(new)
        await self.until(lambda: not self.chat(again).busy)
        self.assertEqual([r["state"] for r in self.rows(again)], ["stopped", "stopped"])

    async def test_background_task(self):
        """一轮答完了、还有后台任务在跑：重启不停掉它，网页上还看得到。"""
        pf = self.platform()
        await pf.send("c-1", self.script(["bg", "跑测试"], ["done", "在后台跑着"]))
        await self.until(lambda: self.rows(pf) and not self.chat(pf).busy)
        new, taken = await self.restart(pf)
        self.assertEqual(taken, {"c-1"})
        await self.until(lambda: [t["desc"] for t in new.channel.bg_of.get("c-1", [])] == ["跑测试"])
        self.assertFalse(self.chat(new).busy)

    async def test_sdk_changed(self):
        """SDK 换了版本、拼不出启动命令：不用托管进程，照原来的方式启动，对话照常。"""
        pf = self.platform()
        with patch.object(keep, "command", side_effect=ImportError("没有了")), patch.dict(os.environ, {"CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK": "1"}):
            await pf.send("c-1", self.script(["done", "好了"]))
            r = (await self.until(lambda: self.rows(pf)))[0]
        self.assertEqual(r["text"], "好了")
        self.assertIsNone(self.chat(pf).link)
        self.assertEqual(keep.found(self.h), [])
        await pf.shutdown()

    async def test_quit_stops(self):
        """关停（不是重启）：照旧停下，不留托管进程。"""
        pf = self.platform()
        await pf.send("c-1", self.script(["wait", self.f("a")], ["done", "好了"]))
        await self.until(lambda: self.chat(pf).kept_on)
        registry.write_state(self.h, quit=True)
        await pf.shutdown()
        await self.until(lambda: not keep.found(self.h))

    async def test_held_not_doubled_by_keeper(self):
        """交接时收下的两条，第一条在跑、第二条还排着时又普通重启（#1170）：第二条只做一次。"""
        pf = self.platform()
        b = self.chat(pf).b
        for x in (self.script(["wait", self.f("a")], ["done", "a 做完了"]), self.script(["done", "第二条做了"])):
            drain.store(b, "c-1", drain.record(x))
        drain.Gate(self.h, pf)
        self.addCleanup(drain.GATES.clear)
        pf.take_held()
        await self.until(lambda: self.chat(pf).kept_on and len(self.chat(pf).queue._queue) == 1)
        self.assertEqual(pf.unsettled(), [])
        new, taken = await self.restart(pf)
        drain.Gate(self.h, new)
        new.take_held()
        self.touch("a")
        await self.until(lambda: len(self.rows(new)) >= 2)
        await asyncio.sleep(1)
        self.assertEqual([r["text"] for r in self.rows(new)], ["a 做完了", "第二条做了"])

    async def test_task_waits_as_before(self):
        """派来的活有人在等结果：不算能接上的，重启照旧先等它。"""
        pf = self.platform()
        self.chat(pf).submit(session.Task(self.script(["wait", self.f("a")], ["done", "好了"])))
        await self.until(lambda: self.chat(pf).turn and self.chat(pf).turn.sent)
        self.assertFalse(self.chat(pf).kept_on)
        self.assertTrue(self.chat(pf).unsettled())
        self.touch("a")
        await self.until(lambda: self.rows(pf))

    async def test_lost_keeper_resumes(self):
        """托管进程也没了：和以前一样唤醒它接着做。"""
        pf = self.platform()
        await pf.send("c-1", self.script(["wait", self.f("a")], ["done", "好了"]))
        await self.until(lambda: self.chat(pf).kept_on)
        with patch.object(self.P.Platform, "resume_cut") as woke, patch.object(session.Chat, "_connect", side_effect=OSError("断了")):
            await self.restart(pf)
            await self.until(lambda: woke.called)
        woke.assert_called_once_with("c-1")

    async def test_claude_dies_while_away(self):
        """平台不在的时候 Claude 自己退出了：照常说出错，不会一直显示在干活。"""
        pf = self.platform()
        await pf.send("c-1", self.script(["wait", self.f("a")], ["exit", 3]))
        await self.until(lambda: self.chat(pf).kept_on)
        new, _ = await self.restart(pf, between=lambda: self.touch("a"))
        await self.until(lambda: any("出错了" in r["text"] for r in self.rows(new, "note")))
        await self.until(lambda: not self.chat(new).busy)
        await self.until(lambda: not keep.found(self.h))


class ReviewTests(KeepCase):
    """Review 时找到的几种情况。"""

    async def begin(self, *steps):
        pf = self.platform()
        await pf.send("c-1", self.script(*steps))
        await self.until(lambda: self.chat(pf).kept_on)
        return pf

    async def test_many_restarts(self):
        """一轮里上线很多次：每次都接得上。"""
        pf = await self.begin(["bash", "echo"], ["wait", self.f("a")], ["done", "好了"])
        for _ in range(keep.MAX_TRIES + 2):
            pf, taken = await self.restart(pf)
            self.assertEqual(taken, {"c-1"})
            await self.until(lambda: len(self.steps(pf)) == 1)
        self.touch("a")
        await self.until(lambda: self.rows(pf))
        self.assertEqual([r["text"] for r in self.rows(pf)], ["好了"])

    async def test_crash_loop_gives_up(self):
        """一接手就崩，连着好几次：不再接，收掉它。"""
        pf = await self.begin(["wait", self.f("a")], ["done", "好了"])
        for _ in range(keep.MAX_TRIES):
            pf, taken = await self.restart(pf, crash=True)
            self.assertEqual(taken, {"c-1"})
            # 客户端连上后，等接手完成、记过重试次数，再模拟下一次崩溃。
            await self.until(lambda: self.chat(pf).link and self.chat(pf).client and self.chat(pf).link.opened.is_set())
        pf, taken = await self.restart(pf, crash=True)
        self.assertEqual(taken, set())
        await self.until(lambda: not keep.found(self.h))

    async def test_stop_while_reconnecting(self):
        """还没接上时点了停止：接上后真的停下，后面的事没有做。"""
        pf = await self.begin(["bash", "echo"], ["wait", self.f("a")], ["touch", self.f("bad")], ["done", "好了"])
        new, _ = await self.restart(pf)
        self.assertTrue(self.chat(new).busy)
        self.assertIsNone(self.chat(new).client)          # 还没接上
        self.assertTrue(await self.chat(new).stop())
        await self.until(lambda: not self.chat(new).busy)
        self.assertEqual([(r["text"], r["state"], len(r["steps"])) for r in self.rows(new)], [("已停止。", "stopped", 1)])
        self.touch("a")
        await asyncio.sleep(0.5)
        self.assertFalse(os.path.exists(self.f("bad")))

    async def test_restart_while_taking_over(self):
        """正在接手时又重启、又崩：Claude 不受影响；这时点的停止、发的消息也都带过去。"""
        pf = await self.begin(["bash", "echo"], ["wait", self.f("a")], ["done", "好了"])
        real = session.Chat._connect

        async def slow(chat, kept=None):
            if kept and busy:
                await asyncio.sleep(60)
            return await real(chat, kept)
        busy = [1]
        with patch.object(session.Chat, "_connect", slow):
            pf, _ = await self.restart(pf)
            self.chat(pf).submit("第二件")
            pf, _ = await self.restart(pf)
            pf, _ = await self.restart(pf, crash=True, between=busy.clear)
        self.touch("a")
        await self.until(lambda: len(self.rows(pf)) == 2)
        self.assertEqual([r["text"] for r in self.rows(pf)], ["好了", "收到：第二件"])

    async def test_stop_then_restart_while_taking_over(self):
        pf = await self.begin(["wait", self.f("a")], ["touch", self.f("bad")], ["done", "好了"])

        real, busy = session.Chat._connect, [1]

        async def slow(chat, kept=None):
            if busy:
                await asyncio.sleep(60)
            return await real(chat, kept)
        with patch.object(session.Chat, "_connect", slow):
            pf, _ = await self.restart(pf)
            await self.chat(pf).stop()
            pf, _ = await self.restart(pf, between=busy.clear)
        await self.until(lambda: not self.chat(pf).busy)
        self.assertEqual([r["text"] for r in self.rows(pf)], ["已停止。"])
        self.touch("a")
        await asyncio.sleep(0.4)
        self.assertFalse(os.path.exists(self.f("bad")))

    async def test_stop_after_it_was_done(self):
        """停机时其实已经做完了，还没接上时点的停止：回答照常发出来。"""
        pf = await self.begin(["wait", self.f("a")], ["done", "好了"])
        new, _ = await self.restart(pf, between=lambda: self.touch("a"))
        await self.chat(new).stop()
        await self.until(lambda: not self.chat(new).busy)
        self.assertEqual([(r["text"], r["state"]) for r in self.rows(new)], [("好了", "done")])

    async def test_stop_then_lost(self):
        """点了停止、偏偏又没接上：不再唤醒它接着做。"""
        pf = await self.begin(["wait", self.f("a")], ["done", "好了"])
        with patch.object(self.P.Platform, "resume_cut") as woke, patch.object(session.Chat, "_connect", side_effect=OSError("断了")):
            new, _ = await self.restart(pf)
            await self.chat(new).stop()
            await self.until(lambda: not self.chat(new).busy)
            woke.assert_not_called()
        await self.until(lambda: not keep.found(self.h))

    async def test_queue_survives_crash(self):
        """平台突然没了：排着的消息不丢，也不会做两遍。"""
        pf = await self.begin(["wait", self.f("a")], ["done", "好了"])
        self.chat(pf).submit("第二件")
        self.chat(pf).submit("第三件")
        await asyncio.sleep(0.1)
        pf, _ = await self.restart(pf, crash=True)
        pf, _ = await self.restart(pf, crash=True)
        self.touch("a")
        await self.until(lambda: len(self.rows(pf)) == 3)
        await self.until(lambda: not self.chat(pf).busy)
        self.assertEqual([r["text"] for r in self.rows(pf)], ["好了", "收到：第二件", "收到：第三件"])

    async def test_queue_between_turns(self):
        """上一轮刚收尾、下一条还没交过去时断了：排着的照样做。"""
        pf = self.platform()
        await pf.send("c-1", self.script(["done", "好了"]))
        await self.until(lambda: self.rows(pf) and not self.chat(pf).busy)
        self.chat(pf).link.keep(queue=[{"text": "第二件", "reply_to": None}])
        await asyncio.sleep(0.1)
        pf, taken = await self.restart(pf, crash=True)
        self.assertEqual(taken, set())
        await self.until(lambda: len(self.rows(pf)) == 2)
        self.assertEqual(self.rows(pf)[1]["text"], "收到：第二件")

    async def test_turn_perms_stay(self):
        """「这一轮都允许」、只用这一轮的逐条确认、刚批准的那一条：重启后还在，这一轮做完才收回。"""
        pf = await self.begin(["wait", self.f("a")], ["done", "好了"])
        c = self.chat(pf)
        await c.set_perm("ask", once=True, turn_free=True)
        c.allow_once.append("Bash\n{}")
        c._note_allow()
        for crash in (False, True):
            pf, _ = await self.restart(pf, crash=crash)
            c = self.chat(pf)
            await self.until(lambda: c.client and c.link and c.link.opened.is_set())
            self.assertEqual((c.perm, c.perm_once, c.turn_free, c.allow_once), ("ask", True, True, ["Bash\n{}"]))
        self.touch("a")
        await self.until(lambda: not c.busy)
        self.assertEqual((c.perm, c.turn_free, c.allow_once), (None, False, []))

    async def test_tool_called_while_away(self):
        """停机期间才发起的工具调用，以前的平台没收到过：接上后照常执行。"""
        calls = []

        def tools(chat):
            async def go(args):
                calls.append(args["n"])
                return {"content": [{"type": "text", "text": "发好了"}]}
            return [session.tool("go", "发", {"n": int})(go)]
        with patch.object(session.Chat, "_tool_list", tools):
            pf = await self.begin(["wait", self.f("a")], ["tool", "go", {"n": 1}], ["done", "好了"])
            new, _ = await self.restart(pf, between=lambda: self.touch("a"))
            r = (await self.until(lambda: self.rows(new)))[0]
        self.assertEqual(calls, [1])
        self.assertEqual([x[1] for x in r["said"]], ["工具说：发好了", "好了"])

    async def test_stopped_not_said_twice(self):
        """「已停止」发出去了、还没收尾时断了：不再说一遍。"""
        with patch.object(keep.Link, "trim", lambda self, *a, **kw: None):
            pf = await self.begin(["wait", self.f("a")], ["done", "好了"])
            await self.chat(pf).stop()
            await self.until(lambda: not self.chat(pf).busy)
            pf, taken = await self.restart(pf, crash=True)
        self.assertEqual(taken, {"c-1"})
        await self.until(lambda: not self.chat(pf).busy)
        self.assertEqual([r["text"] for r in self.rows(pf)], ["已停止。"])

    async def test_old_version_takes_over(self):
        """换上的版本不会接（试用老分支、退回老稳定版）：收掉托管进程，记成被打断的，起来后照老办法唤醒。"""
        pf = await self.begin(["wait", self.f("a")], ["done", "好了"])
        self.assertEqual((self.chat(pf).unsettled(), self.chat(pf).unsettled(keeps=False)), (False, True))    # 这种重启要先等它
        await pf.shutdown()
        with patch.object(registry, "HOME", self.short):
            os.symlink(self.short, os.path.join(self.short, "run"))
        real = registry.HOME
        with patch.object(runtime.registry, "HOME", self.short), patch.object(registry, "read_state", lambda p, f=registry.read_state: self.at(real, f, p)), \
                patch.object(registry, "write_state", lambda p, f=registry.write_state, **kw: self.at(real, f, p, **kw)):
            runtime._hand_back(self.h)
        self.assertEqual(registry.read_state(self.h)["restart_cut"]["chats"], ["c-1"])
        await self.until(lambda: not keep.found(self.h))

    def at(self, home, f, *a, **kw):
        with patch.object(registry, "HOME", home):
            return f(*a, **kw)

    def test_can_keep(self):
        with tempfile.TemporaryDirectory() as d, patch.object(runtime, "launch_env", lambda p: {"PYTHONPATH": d}), \
                patch.object(runtime, "_in_stable", lambda p: False):
            self.assertFalse(runtime._can_keep("py"))
            os.makedirs(os.path.join(d, "ccim"))
            open(os.path.join(d, "ccim", "keeper.py"), "w").close()
            self.assertTrue(runtime._can_keep("py"))

    def test_big_output_not_kept(self):
        """存着的那份不留大段的工具输出，别的原样。"""
        m = {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "长" * 30000}]},
             "uuid": "u1", "tool_use_result": {"stdout": "长" * 30000}}
        got = json.loads(keeper.Keeper.slim(json.dumps(m, separators=(",", ":")).encode() + b"\n"))
        self.assertEqual(got, {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": ""}]},
                               "uuid": "u1"})
        for line in (b'{"type":"user","message":{"content":"x"}}\n', b'{"type":"assistant","message":"' + b"tool_result" * 9000 + b'"}\n'):
            self.assertEqual(keeper.Keeper.slim(line), line)


class AdoptTests(KeepCase):
    async def test_cut_list(self):
        """没接上的补进「被打断」的名单，接上了的从里面去掉。"""
        async def adopt():
            return {"a", "b"}
        registry.write_state(self.h, restart_cut={"at": "1", "chats": ["a", "x"]})
        await cli._adopt(self.h, types.SimpleNamespace(adopt=adopt), ["b", "c"], None)
        self.assertEqual(registry.read_state(self.h)["restart_cut"]["chats"], ["x", "c"])
        registry.write_state(self.h, restart_cut={"at": "1", "chats": ["a"]})
        await cli._adopt(self.h, types.SimpleNamespace(adopt=adopt), [], None)
        self.assertIsNone(registry.read_state(self.h).get("restart_cut"))


class OffTests(KeepCase):
    ON = ""

    def test_default_off(self):
        self.assertFalse(keep.enabled("x"))
        with patch.object(registry, "global_config", lambda: {"keep_turns": "a-1, 小助手"}), \
                patch.object(agents, "get", lambda i: {"name": "小助手"} if i == "a-2" else {"name": "别的"}):
            self.assertEqual([keep.enabled(x) for x in ("a-1", "a-2", "a-3", None)], [True, True, False, False])

    def test_queue_skips_kept(self):
        """上线后排队等重启：重启不会断的对话不算在要等的里面。"""
        registry.write_state(self.h, chats={"a": {"busy": True, "since": "1", "kept": True}, "b": {"busy": True, "since": "2"}})
        with patch("ccim.daemon.running", lambda p: (1, "bg")):
            self.assertEqual([r["chat"] for r in drain.state_rows(self.h)], ["b"])
            self.assertEqual([r["chat"] for r in drain.state_rows(self.h, {"nokeep": True})], ["a", "b"])


class KeeperTests(KeepCase):
    async def test_key_and_grace(self):
        """钥匙不对不理；平台一直不回来就收掉 Claude、自己退出。"""
        opts = session.ClaudeAgentOptions(cwd=self.work, cli_path=session.CLI)
        link = await keep.fresh(opts, {"home": self.h, "chat": "c-1"})
        with patch.object(keep.json, "dumps", lambda d, **k: json.JSONEncoder(**k).encode(dict(d, grace=1) if isinstance(d, dict) and "cmd" in d else d)):
            await link.connect()
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(5)
            s.connect(link.card["sock"])
            s.sendall(b'{"ccim": "hello", "key": "wrong"}\n')
            self.assertEqual(await asyncio.to_thread(s.recv, 10), b"")
        for p in (link.card["sock"], link.card["sock"][:-5] + ".json"):
            self.assertEqual(os.stat(p).st_mode & 0o077, 0)
        pid = link._process.pid
        await link.freeze()
        await link.close()
        await self.until(lambda: not keep.found(self.h))
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)


if __name__ == "__main__":
    unittest.main()
