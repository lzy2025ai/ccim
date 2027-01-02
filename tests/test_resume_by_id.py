"""重启后按编号接着做（#1169）：每件派来的任务、群里 @ 的每一条，各自交回自己的回答和文件，只交一次；用户停掉的不再做。
真的平台和会话，Claude 换成 fake_claude.py，不联网。「重启」照 cli 的真实顺序：列出被打断的 → 停 → 新平台 recover → 接托管的 → 唤醒。"""
import asyncio, json, logging, os, signal, time, unittest
from unittest.mock import patch

from ccim import agents, cli, jobs, owed, people, registry, runtime, session
from ccim.peers import Peers
from tests.test_keep_turns import KeepCase

log = logging.getLogger("ccim")


class ResumeCase(KeepCase):
    ON = ""                                   # 不交给托管进程：重启会打断，靠唤醒接着做

    def setUp(self):
        super().setUp()
        for p in (patch.object(agents, "_sync", lambda a: None), patch.object(jobs, "POLL", .05), patch.object(runtime, "inside", lambda p: False),
                  patch.object(cli, "RESUME_GAP", 0)):
            p.start()
            self.addCleanup(p.stop)
        self.dev = agents.create(name="开发", dir=self.work)["id"]
        self.boss = agents.create(name="群主", dir=self.work)["id"]
        registry.write_state(self.h, chats={"w-g": {"type": "p2p", "agent": self.boss, "members": [self.dev], "title": "群",
                                                    "created": registry.now()}})

    def platform(self):
        pf = self.now = super().platform()
        pf.peers = Peers(pf)
        return pf

    async def until(self, f, secs=60):        # 机器忙的时候，一轮要好几秒
        return await super().until(f, secs)

    async def asyncTearDown(self):
        await self.now.shutdown()
        for t in list(self.now.background):
            t.cancel()
        await super().asyncTearDown()

    async def down(self, pf, crash=False, listed=True):
        """停掉。listed：执行重启的那个进程记下了哪些对话被打断。crash：突然没了，来不及交代。"""
        cut = runtime._wait_idle(self.h, 0)
        if crash:
            for b in pf.bridges.values():
                for c in b.chats.values():
                    c.b.save = lambda *a, **k: None
            pf.store.write = lambda chats: None
            pf.channel.logs.append = lambda cid, rec: dict(rec, at=0)
        await pf.shutdown()
        for t in list(pf.background):         # 进程没了，它里面在等的都没了
            t.cancel()
        await asyncio.sleep(0)
        registry.write_state(self.h, restart_cut={"at": registry.now(), "chats": cut} if listed and cut else None)

    async def up(self, wake=True):
        """照 cli._serve 的顺序起来。wake=False：还没唤醒被打断的（真实里可能等几秒到两分钟）。"""
        new = self.platform()
        jobs.recover(new)                     # attach 里做的，在读状态之前
        chats, kept = registry.read_state(self.h)["chats"], []
        for m in chats.values():
            if m.get("busy"):
                m.update(busy=False, asked=None, since=None, steps=[])
        kept = cli.unsaid(chats)
        registry.write_state(self.h, chats=chats)
        await cli._adopt(self.h, new, kept, log)
        if wake:
            await self.wake(new)
        return new

    async def wake(self, pf):
        await cli._after_restart(self.h, pf.channel, pf, log)

    async def reboot(self, pf, crash=False, listed=True, wake=True, edit=None):
        await self.down(pf, crash, listed)
        if edit:
            st = registry.read_state(self.h)["chats"]
            edit(st)
            registry.write_state(self.h, chats=st)
        return await self.up(wake)

    def log(self, pf, kind, cid="w-g"):
        return [r for r in pf.channel.logs.read(cid) if r.get("type") == kind]

    def made(self, name):
        with open(self.f(name), "w") as f:
            f.write("x")
        return self.f(name)

    def job(self, name, *first):
        """一件活：记下轮到它了，等放行，发一个文件，答完。"""
        return self.script(*first, ["touch", self.f("on-" + name)], ["wait", self.f("go-" + name)],
                           ["tool", "send_file", {"path": self.made(name + ".txt")}], ["done", name + " 的结果"])

    def limited(self, name):
        """额度用完，fresh 有了才做得下去。"""
        return self.job(name, ["limit", self.f("fresh")])

    async def on(self, name):
        await self.until(lambda: self.ran(name))
        os.remove(self.f("on-" + name))

    def ran(self, name):
        return os.path.exists(self.f("on-" + name))

    async def quiet(self, secs=1.5):
        """过一会儿，看有没有不该发生的。"""
        await asyncio.sleep(secs)

    def chat(self, pf, cid):
        return pf._bridge(cid).chats[cid]

    def spy(self, main=False):
        """之后每次真正交给 Agent 的：[(对话, 编号, 话)]。结果交回主对话时它自己会跑一轮，main 才算上。"""
        got, real = [], session.Chat._turn_inner

        async def inner(c, prompt, reply_to):
            if main or c.chat_id != "w-g":
                got.append((c.chat_id, getattr(c.current[0], "job", None), str(prompt)))
            await real(c, prompt, reply_to)
        p = patch.object(session.Chat, "_turn_inner", inner)
        p.start()
        self.addCleanup(p.stop)
        return got

    async def still(self, pf, cid, got, want):
        """补扫过了也没有多开：交给 Agent 的就是这几件，会话空着，没有还挂着的编号。"""
        await self.quiet()
        self.assertEqual([(c, j) for c, j, _ in got], [(cid, j) for j in want])
        c = self.chat(pf, cid)
        self.assertEqual((c.busy, c.current, c.queue.qsize(), c.parked, pf.owed.live), (False, None, 0, [], {}))
        self.assertFalse(pf.meta(cid).get("hit") or pf.meta(cid).get("now"))

    async def taken(self, c):
        """队列里的刚被取走、还没开始做的那一下。"""
        for _ in range(2000):
            if c.queue.empty():
                break
            await asyncio.sleep(0)
        self.assertTrue(c.queue.empty() and not c.current and not c.busy)


class JobsCase(ResumeCase):
    def answers(self, pf):
        """交回主对话的，一条一条都列出来，交两次看得见：[(编号, 状态, 回答, 文件名)]。"""
        return [(r["work"], r["state"], r["text"], [f["name"] for f in r.get("files") or []]) for r in self.log(pf, "report")]

    def give(self, pf, text, cid=None):
        cid, _ = jobs.dispatch(pf, "w-g", text, title="A", agent=self.dev, again=cid)
        return cid, self.log(pf, "work")[-1]["id"]

    async def two(self, pf):
        """A 在做、B 排着。返回 (任务对话, A 的编号, B 的编号)。"""
        cid, a = self.give(pf, self.job("A"))
        await self.on("A")
        return cid, a, self.give(pf, self.job("B"), cid)[1]

    def ok(self, wid, name):
        return wid, "done", name + " 的结果", [name + ".txt"]

    async def back(self, pf, *want):
        """等到交回了这么几件，再等一会儿，还是这几件。"""
        await self.until(lambda: len(self.answers(pf)) >= len(want))
        await self.quiet(.5)
        self.assertEqual(self.answers(pf), list(want))

    async def finish(self, pf, a, b):
        """放行 A、B，各自交回自己的，只交一次。"""
        self.touch("go-A")
        await self.on("B")
        self.touch("go-B")
        await self.back(pf, self.ok(a, "A"), self.ok(b, "B"))

    async def parked(self, pf, *names):
        """几件都停在额度上。返回 (任务对话, *编号)。"""
        cid, ids = None, []
        for n in names:
            cid, w = self.give(pf, self.limited(n), cid)
            ids.append(w)
        await self.until(lambda: len(self.chat(pf, cid).parked) == len(names) and not self.chat(pf, cid).busy)
        return cid, *ids


class RestartTests(JobsCase):
    async def test_each_hands_back_its_own(self):
        pf = self.platform()
        cid, a, b = await self.two(pf)
        new = await self.reboot(pf)
        await self.on("A")                    # 先接着做被打断的 A
        self.assertFalse(self.ran("B"))
        await self.finish(new, a, b)
        self.assertEqual({r["id"]: r["state"] for r in self.log(new, "work")}, {a: "done", b: "done"})
        self.assertNotIn("jobs", new.meta("w-g"))
        es = new.meta(cid)["jobs_in"]
        self.assertEqual([(e["got"], "prompt" in e) for e in es.values()], [(True, False)] * 2)   # 交回了，原话不再留着

    async def test_twice_in_a_row(self):
        """连着两次重启，第二次 A 还没开工。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)
        pf = await self.reboot(pf)            # 唤醒了，马上又停
        pf = await self.reboot(pf, listed=False)
        with patch.object(owed, "SWEEP", 0):
            pf = await self.reboot(pf)
            await self.on("A")
            await self.finish(pf, a, b)

    async def test_restart_while_b_works(self):
        """A 做完、B 做到一半：A 不再做一遍，A 的文件不算到 B 头上。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)
        self.touch("go-A")
        await self.on("B")
        await self.back(pf, self.ok(a, "A"))
        pf = await self.reboot(pf)
        await self.on("B")
        self.assertFalse(self.ran("A"))
        self.touch("go-B")
        await self.back(pf, self.ok(a, "A"), self.ok(b, "B"))

    async def test_done_right_before_restart(self):
        """刚做完、还没交回就重启：重启后交回，不重做，文件也在。"""
        pf = self.platform()
        cid, a = self.give(pf, self.job("A"))
        await self.on("A")
        with patch.object(jobs, "POLL", 60), patch.object(jobs, "_finish", lambda *x, **k: None):
            self.touch("go-A")
            await self.until(lambda: pf.meta(cid)["jobs_in"][a].get("state"))
            await self.until(lambda: not pf.meta(cid).get("busy"))
            await self.down(pf)
        pf = await self.up()
        await self.back(pf, self.ok(a, "A"))
        self.assertFalse(self.ran("A"))

    async def test_platform_gone(self):
        """平台突然没了，来不及交代：照样按编号接着做。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)
        pf = await self.reboot(pf, crash=True)
        await self.on("A")
        await self.finish(pf, a, b)

    async def test_user_talks_first_after_crash(self):
        """突然没了之后，用户先在任务对话里聊了一轮、发了文件：不算到旧任务头上。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)
        pf = await self.reboot(pf, crash=True, wake=False)
        await pf.send(cid, self.job("U"))
        await self.on("U")
        self.touch("go-U")
        await self.until(lambda: [r for r in self.log(pf, "answer", cid) if r["text"] == "U 的结果"])
        await self.wake(pf)
        await self.on("A")
        await self.finish(pf, a, b)

    async def test_not_on_the_list(self):
        """直接停掉重启，没记下哪些对话被打断：过一会儿自己找出来接着做。"""
        pf = self.platform()
        with patch.object(owed, "SWEEP", .3):
            cid, a, b = await self.two(pf)
            pf = await self.reboot(pf, listed=False)
            await self.on("A")
            await self.finish(pf, a, b)

    async def test_gone_and_not_on_the_list(self):
        """做到一半平台突然没了、又不在名单里：那件记成没做完，不反复接着做；排着的照样去做。"""
        pf = self.platform()
        with patch.object(owed, "SWEEP", .3):
            cid, a, b = await self.two(pf)
            pf = await self.reboot(pf, crash=True, listed=False)
            await self.on("B")
            self.assertFalse(self.ran("A"))
            self.touch("go-B")
            await self.until(lambda: len(self.answers(pf)) == 2)
            self.assertEqual(sorted(self.answers(pf)), sorted([(a, "lost", owed.LOST, []), self.ok(b, "B")]))

    async def test_no_endless_retry(self):
        """正常重启后接着做的 A，这次做到一半平台突然没了：不再自动做，免得没完没了。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)
        pf = await self.reboot(pf)
        await self.on("A")
        with patch.object(owed, "SWEEP", 0):
            pf = await self.reboot(pf, crash=True, listed=False)
            await self.on("B")
        self.touch("go-B")
        await self.until(lambda: len(self.answers(pf)) == 2)
        self.assertEqual(sorted(self.answers(pf)), sorted([(a, "lost", owed.LOST, []), self.ok(b, "B")]))
        self.assertFalse(self.ran("A"))

    async def test_sweep_then_wake(self):
        """补扫先到、正常唤醒后到，唤醒又来两次：都只做一遍，不多开一轮没有编号的。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)
        with patch.object(owed, "SWEEP", 0):
            pf = await self.reboot(pf, wake=False)
            await self.on("A")
        self.assertFalse(await pf.resume_cut(cid))
        self.assertFalse(await pf.resume_cut(cid))
        await self.finish(pf, a, b)
        await self.wake(pf)
        await self.quiet()
        self.assertEqual(len(self.log(pf, "answer", cid)), 3)   # A 断的那一轮、A、B
        self.assertFalse(self.chat(pf, cid).busy)

    async def test_wake_twice_before_it_starts(self):
        pf = self.platform()
        cid, a, b = await self.two(pf)
        pf = await self.reboot(pf, wake=False)
        got = []
        with patch.object(session.Chat, "submit", lambda c, p, *x, **k: got.append(p)):
            self.assertTrue(await pf.resume_cut(cid))
            self.assertFalse(await pf.resume_cut(cid))
            pf.owed.resume(cid, self.chat(pf, cid))
        self.assertEqual([p.job for p in got], [a, b])

    async def test_users_own_turn_once(self):
        """断的是用户自己说的那一轮：接着做一次，再来不重复；排着的任务另开一轮。"""
        pf = self.platform()
        cid, a = self.give(pf, self.script(["done", "先做完了"]))
        await self.until(lambda: self.answers(pf))
        await pf.send(cid, self.job("U"))
        await self.on("U")
        _, b = self.give(pf, self.job("B"), cid)
        pf = await self.reboot(pf, wake=False)
        self.assertTrue(await pf.resume_cut(cid))
        self.assertFalse(await pf.resume_cut(cid))
        await self.on("B")
        self.touch("go-B")
        await self.back(pf, (a, "done", "先做完了", []), self.ok(b, "B"))
        self.assertEqual(len([r for r in self.log(pf, "answer", cid) if r["text"].startswith("收到：" + runtime.RESUME)]), 1)

    async def test_user_talks_before_wake(self):
        """断的是用户自己那一轮，他起来后先开口了：不再替他接着做。"""
        pf = self.platform()
        cid, a = self.give(pf, self.script(["done", "先做完了"]))
        await self.until(lambda: self.answers(pf))
        await pf.send(cid, self.job("U"))
        await self.on("U")
        pf = await self.reboot(pf, wake=False)
        await pf.send(cid, "换个说法")
        await self.until(lambda: [r for r in self.log(pf, "answer", cid) if r["text"] == "收到：换个说法"])
        self.assertFalse(await pf.resume_cut(cid))

    async def test_words_queued_behind(self):
        """被打断的那件后面用户自己排着的话：单独一轮，不混进那件的结果。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)
        await pf.send(cid, "/queue 顺便看看日志")
        pf = await self.reboot(pf)
        await self.on("A")
        await self.finish(pf, a, b)
        self.assertEqual(len([r for r in self.log(pf, "answer", cid) if "顺便看看日志" in r["text"]]), 1)

    async def test_skipped_step(self):
        """「结束这一步」后接着做的还是那件任务，结果交回它，不影响排着的。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)
        c = self.chat(pf, cid)
        c.turn.flight["x"] = ("跑测试", time.monotonic())
        self.assertTrue(await c.skip())
        await self.on("B")
        self.touch("go-B")
        await self.until(lambda: len(self.answers(pf)) == 2)
        got = self.answers(pf)
        self.assertEqual((got[0][:2], got[1]), ((a, "done"), self.ok(b, "B")))
        self.assertTrue(got[0][2].startswith("收到：刚才「跑测试」这一步"))


class SweepTests(JobsCase):
    """正常唤醒在前、补扫在后：核对每次实际交给 Agent 的是哪件。"""

    async def test_wake_done_then_sweep_then_again(self):
        """正常唤醒 → 做完交回 → 补扫 → 第二次重启 → 再补扫：A 只接着做一次，后面什么都不再跑。"""
        pf = self.platform()
        cid, a = self.give(pf, self.job("A"))
        await self.on("A")
        got = self.spy()
        with patch.object(owed, "SWEEP", 4):
            pf = await self.reboot(pf)
            await self.on("A")
            self.touch("go-A")
            await self.back(pf, self.ok(a, "A"))
            await self.quiet(4)
            await self.still(pf, cid, got, [a])
            self.assertIn("刚才在做的是这件", got[0][2])
        with patch.object(owed, "SWEEP", .2):
            pf = await self.reboot(pf)
            await self.quiet()
            self.assertEqual(len(got), 1)
        self.assertEqual(len(self.log(pf, "answer", cid)), 2)   # 断的那一轮、做完的那一轮
        self.assertEqual(self.answers(pf), [self.ok(a, "A")])

    async def test_sweep_while_working(self):
        """接着做的 A 还没做完就补扫，B 排着：各做一遍。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)
        got = self.spy()
        with patch.object(owed, "SWEEP", .5):
            pf = await self.reboot(pf)
            await self.on("A")
            await self.quiet(1)
            await self.finish(pf, a, b)
            await self.still(pf, cid, got, [a, b])

    async def test_claimed_then_gone(self):
        """刚认领、还没开工又突然没了：再起来还是接着做 A，不另开一轮没有编号的。"""
        pf = self.platform()
        cid, a = self.give(pf, self.job("A"))
        await self.on("A")
        pf = await self.reboot(pf, wake=False)
        with patch.object(session.Chat, "submit", lambda *x, **k: 0):
            await self.wake(pf)
        got = self.spy()
        with patch.object(owed, "SWEEP", .5):
            pf = await self.reboot(pf, crash=True, listed=False)
            await self.on("A")
            self.touch("go-A")
            await self.back(pf, self.ok(a, "A"))
            await self.still(pf, cid, got, [a])

    async def test_users_turn_done_then_sweep(self):
        """断的是用户自己那一轮：唤醒后做完，补扫不再来一次。"""
        pf = self.platform()
        cid, a = self.give(pf, self.script(["done", "先做完了"]))
        await self.until(lambda: self.answers(pf))
        await pf.send(cid, self.job("U"))
        await self.on("U")
        got = self.spy()
        with patch.object(owed, "SWEEP", 2):
            pf = await self.reboot(pf)
            await self.until(lambda: len(got) == 1 and not self.chat(pf, cid).busy)
            await self.quiet(2)
            await self.still(pf, cid, got, [None])


class HandOverTests(JobsCase):
    """认领了、却没能排进会话：不能一直挂着，也不能排两次。"""

    async def nearly(self, pf, where):
        """A 断了，接着做的时候会话那边出一次错。where：排进去之前 / 之后。"""
        cid, a = self.give(pf, self.job("A"))
        await self.on("A")
        pf = await self.reboot(pf, wake=False)
        c, bad = pf._bridge(cid).chat(cid, "p2p"), [1]
        if where == "save":                   # 记「最近活动」那一下写盘失败
            real = c.b.save

            def save(chat, **kw):
                if bad and "last_active" in kw:
                    bad.pop()
                    raise OSError("写不进去")
                return real(chat, **kw)
            p = patch.object(c.b, "save", save)
        elif where == "after":
            real = c._note_queue

            def note():
                if bad:
                    bad.pop()
                    raise OSError("写不进去")
                return real()
            p = patch.object(c, "_note_queue", note)
        else:                                 # 根本没排进去
            real = c.queue.put_nowait

            def put(x):
                if bad:
                    bad.pop()
                    raise OSError("排不进去")
                return real(x)
            p = patch.object(c.queue, "put_nowait", put)
        p.start()
        self.addCleanup(p.stop)
        return pf, cid, a

    async def test_save_fails(self):
        for where in ("save", "after"):
            with self.subTest(where):
                pf, cid, a = await self.nearly(self.platform(), where)
                was, got = len(self.answers(pf)), self.spy()
                await self.wake(pf)
                await self.on("A")
                self.touch("go-A")
                await self.until(lambda: len(self.answers(pf)) > was)
                with patch.object(owed, "SWEEP", 0):
                    await pf.owed._sweep()
                await self.still(pf, cid, got, [a])
                self.assertEqual(self.answers(pf)[was:], [self.ok(a, "A")])
                os.remove(self.f("go-A"))
                await pf.shutdown()

    async def test_not_queued(self):
        """没排进去的当场交回出错，别的照做。"""
        pf, cid, a = await self.nearly(self.platform(), "put")
        await self.wake(pf)
        await self.back(pf, (a, "error", owed.FAILED, []))
        self.assertEqual(pf.owed.live, {})
        _, b = self.give(pf, self.job("B"), cid)
        await self.on("B")
        self.touch("go-B")
        await self.back(pf, (a, "error", owed.FAILED, []), self.ok(b, "B"))
        self.assertFalse(self.ran("A"))

    async def test_switch_one_not_queued(self):
        """换了模型，几件里有一件没排进去：它交回出错，其余照样接着做。"""
        pf = self.platform()
        cid, a, b = await self.parked(pf, "A", "B")
        self.touch("fresh")
        c, bad = self.chat(pf, cid), [1]
        real = c.queue.put_nowait

        def put(x):
            if bad:
                bad.pop()
                raise OSError("排不进去")
            return real(x)
        with patch.object(c.queue, "put_nowait", put):
            await pf.set_chat(cid, "model", "opus")
        await self.on("B")
        self.touch("go-B")
        await self.back(pf, (a, "error", owed.FAILED, []), self.ok(b, "B"))
        self.assertEqual((pf.owed.live, pf.meta(cid).get("limit")), ({}, None))
        self.assertFalse(self.ran("A"))


class NotSentTests(JobsCase):
    """轮到它了、话还没交给 Agent（开工前在拍快照、启动会话）。"""

    async def stuck(self, pf):
        """A 卡在开工前。返回放行用的。"""
        gate = asyncio.Event()

        async def begin(ch, cid):
            await gate.wait()
        for p in (patch.object(session.Chat, "SNAP_BG", False), patch.object(self.P.WebChannel, "turn_begin", begin)):
            p.start()
            self.addCleanup(p.stop)
        cid, a = self.give(pf, self.job("A"))
        await self.until(lambda: pf.meta(cid).get("busy"))
        return cid, a, gate

    async def test_stop(self):
        pf = self.platform()
        cid, a, gate = await self.stuck(pf)
        self.assertTrue(await pf.stop_chat(cid))
        gate.set()
        await self.back(pf, (a, "stopped", "", []))
        self.assertFalse(self.ran("A"))

    async def test_stop_then_restart(self):
        pf = self.platform()
        cid, a, gate = await self.stuck(pf)
        await pf.stop_chat(cid)
        pf = await self.reboot(pf)
        gate.set()
        await self.back(pf, (a, "stopped", "", []))
        self.assertFalse(self.ran("A"))

    async def test_restart_keeps_every_word(self):
        """重启：原话一个字不少地再交一次，不是只说「接着做」。"""
        pf = self.platform()
        cid, a, gate = await self.stuck(pf)
        was = pf.meta(cid)["jobs_in"][a]["prompt"]
        got, real = [], session.Chat._turn_inner

        async def inner(c, prompt, reply_to):
            got.append(str(prompt))
            await real(c, prompt, reply_to)
        with patch.object(session.Chat, "_turn_inner", inner):
            await self.down(pf)
            gate.set()
            pf = await self.up()
            await self.on("A")
        self.assertEqual(got, [was])
        self.touch("go-A")
        await self.back(pf, self.ok(a, "A"))

    async def test_taken_from_the_queue(self):
        """刚从队列里取出来、会话还在重新接的时候：停得住，重启也不丢原话。"""
        pf = self.platform()
        cid, a = self.give(pf, self.script(["done", "好了"]))
        await self.back(pf, (a, "done", "好了", []))
        gate, real = asyncio.Event(), session.Chat._disconnect

        async def slow(c):
            await gate.wait()
            await real(c)
        with patch.object(session.Chat, "_disconnect", slow):
            self.chat(pf, cid).reconnect = True
            _, b = self.give(pf, self.job("B"), cid)
            await self.until(lambda: self.chat(pf, cid).current)
            self.assertFalse(self.chat(pf, cid).busy)
            self.assertTrue(await pf.stop_chat(cid))
            gate.set()
            await self.until(lambda: len(self.answers(pf)) == 2)
            self.assertEqual(self.answers(pf)[1][:2], (b, "stopped"))
            gate.clear()
            self.chat(pf, cid).reconnect = True
            await pf.send(cid, self.job("U"))
            await self.until(lambda: self.chat(pf, cid).current)
            await self.down(pf)
            gate.set()
        pf = await self.up()
        await self.on("U")
        self.assertFalse(self.ran("B"))

    async def test_users_words_too(self):
        """用户自己说的也一样：卡在开工前就重启，原话带给它（#644）。"""
        pf = self.platform()
        cid, a, gate = await self.stuck(pf)
        await pf.stop_chat(cid)
        gate.set()
        await self.back(pf, (a, "stopped", "", []))
        gate.clear()
        await pf.send(cid, self.job("U"))
        await self.until(lambda: pf.meta(cid).get("busy"))
        await self.down(pf)
        gate.set()
        await self.up()
        await self.on("U")


class StopTests(JobsCase):
    """用户点了停止，紧接着平台就重启：三种都停得住。"""

    async def test_running_and_queued(self):
        pf = self.platform()
        cid, a, b = await self.two(pf)
        await pf.stop_chat(cid)               # 不等它停下来
        pf = await self.reboot(pf)
        await self.until(lambda: len(self.answers(pf)) == 2)
        await self.quiet()
        self.assertEqual(sorted(x[:2] for x in self.answers(pf)), sorted([(a, "stopped"), (b, "stopped")]))
        self.assertFalse(self.ran("A") or self.ran("B"))

    async def test_then_platform_gone(self):
        """点了停止，还没停下来平台就突然没了：停止当场就记下了，照样不再做。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)
        await pf.stop_chat(cid)
        pf = await self.reboot(pf, crash=True)
        await self.until(lambda: len(self.answers(pf)) == 2)
        await self.quiet()
        self.assertEqual(sorted(x[:2] for x in self.answers(pf)), sorted([(a, "stopped"), (b, "stopped")]))
        self.assertFalse(self.ran("A") or self.ran("B"))

    async def test_waiting_for_quota(self):
        pf = self.platform()
        cid, a, b = await self.parked(pf, "A", "B")
        await pf.stop_chat(cid)
        pf = await self.reboot(pf)
        self.touch("fresh")
        pf._wake_one(cid)
        await self.until(lambda: len(self.answers(pf)) == 2)
        await self.quiet()
        self.assertEqual(sorted(x[:2] for x in self.answers(pf)), sorted([(a, "stopped"), (b, "stopped")]))
        self.assertFalse(self.ran("A") or self.ran("B"))

    async def test_stopped_after_restart_before_wake(self):
        """重启后还没轮到唤醒，用户先点了停止：不再做。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)
        pf = await self.reboot(pf, wake=False)
        self.assertTrue(await pf.stop_chat(cid))
        await self.wake(pf)
        await self.until(lambda: len(self.answers(pf)) == 2)
        await self.quiet()
        self.assertEqual(sorted(x[:2] for x in self.answers(pf)), sorted([(a, "stopped"), (b, "stopped")]))
        self.assertFalse(self.ran("A") or self.ran("B"))

    async def test_users_own_turn(self):
        """用户停的是自己说的那一轮：重启后也不接着做。"""
        pf = self.platform()
        cid, a = self.give(pf, self.script(["done", "先做完了"]))
        await self.until(lambda: self.answers(pf))
        await pf.send(cid, self.job("U"))
        await self.on("U")
        await pf.stop_chat(cid)
        pf = await self.reboot(pf)
        await self.quiet()
        self.assertFalse(self.ran("U"))
        self.assertFalse(self.chat(pf, cid).busy if cid in pf._bridge(cid).chats else False)

    async def test_error_is_not_a_cut(self):
        """真的出错了、正在往外说的时候重启：就是出错，不当成被打断再做一遍。"""
        pf = self.platform()
        cid, a = self.give(pf, self.script(["touch", self.f("on-A")], ["fail", "磁盘满了"]))
        real, hold = pf.channel.send_text, asyncio.Event()

        async def slow(chat, text, *x, **k):
            if chat == cid:
                await hold.wait()
            return await real(chat, text, *x, **k)
        pf.channel.send_text = slow
        await self.on("A")
        await self.until(lambda: self.chat(pf, cid).outcome)
        pf = await self.reboot(pf)
        await self.until(lambda: self.answers(pf))
        await self.quiet()
        self.assertEqual([x[:2] for x in self.answers(pf)], [(a, "error")])
        self.assertIn("磁盘满了", self.answers(pf)[0][2])
        self.assertFalse(self.ran("A"))

    async def test_shut_down_by_user(self):
        """用户自己关停的：当场算停下了，下次开起来不替他接着做。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)
        registry.write_state(self.h, quit=True)
        pf = await self.reboot(pf, listed=False)
        await self.until(lambda: len(self.answers(pf)) == 2)
        self.assertEqual(sorted(x[:2] for x in self.answers(pf)), sorted([(a, "stopped"), (b, "stopped")]))
        self.assertFalse(self.ran("A"))

    async def test_interrupt_fails(self):
        """底座没停下来、只好换掉会话：后面排着的照样做。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)
        c = self.chat(pf, cid)

        async def broken():
            raise OSError("断了")
        c.client.interrupt = broken
        await c.stop_one(lambda p: p.job == a)
        await self.on("B")
        self.touch("go-B")
        await self.until(lambda: len(self.answers(pf)) == 2)
        got = self.answers(pf)
        self.assertEqual((got[0][:2], got[1]), ((a, "stopped"), self.ok(b, "B")))

    async def test_just_taken(self):
        """前一条做完了、这条刚从队列里取走还没开始：整个停掉也停得住；用户自己说的一样。"""
        pf = self.platform()
        cid, a = self.give(pf, self.script(["done", "好了"]))
        await self.back(pf, (a, "done", "好了", []))
        await self.until(lambda: self.chat(pf, cid).worker and not self.chat(pf, cid).current)
        got = self.spy()
        _, b = self.give(pf, self.job("B"), cid)
        await self.taken(self.chat(pf, cid))
        self.assertTrue(await pf.stop_chat(cid))
        await self.back(pf, (a, "done", "好了", []), (b, "stopped", "", []))
        self.chat(pf, cid).submit(self.job("U"))
        await self.taken(self.chat(pf, cid))
        self.assertTrue(await pf.stop_chat(cid))
        await self.still(pf, cid, got, [])
        self.assertFalse(self.ran("B") or self.ran("U"))

    async def test_just_taken_then_restart(self):
        """刚取走就重启：派来的、用户说的都不丢，原话再交一次。"""
        pf = self.platform()
        cid, a = self.give(pf, self.script(["done", "好了"]))
        await self.back(pf, (a, "done", "好了", []))
        got = self.spy()
        self.chat(pf, cid).submit(self.job("U"))
        await self.taken(self.chat(pf, cid))
        await self.chat(pf, cid).stop(quitting=True)
        pf = await self.reboot(pf)
        await self.on("U")
        self.touch("go-U")
        await self.until(lambda: not self.chat(pf, cid).busy)
        _, b = self.give(pf, self.job("B"), cid)
        await self.taken(self.chat(pf, cid))
        await self.chat(pf, cid).stop(quitting=True)
        with patch.object(owed, "SWEEP", .3):   # 那时不算在干活，不在被打断的名单里，靠补扫
            pf = await self.reboot(pf)
            await self.on("B")
        self.touch("go-B")
        await self.back(pf, (a, "done", "好了", []), self.ok(b, "B"))
        await self.still(pf, cid, got, [None, b])

    async def users_words(self, how):
        """用户说的 U 还没开工就重启，起来后停掉，再重启：不再做。"""
        gate = asyncio.Event()

        async def begin(ch, cid):
            await gate.wait()
        pf = self.platform()
        cid, a = self.give(pf, self.script(["done", "先做完了"]))
        await self.back(pf, (a, "done", "先做完了", []))
        with patch.object(session.Chat, "SNAP_BG", False), patch.object(self.P.WebChannel, "turn_begin", begin):
            await pf.send(cid, self.job("U"))
            await self.until(lambda: pf.meta(cid).get("busy"))
            await self.down(pf)
            gate.set()
        self.assertTrue(registry.read_state(self.h)["chats"][cid]["unsent"]["now"])
        got = self.spy()
        pf = await self.up(wake=False)
        if how != "before":                   # 唤醒了、排上了，还没轮到
            self.assertTrue(await pf.resume_cut(cid))
            self.assertEqual(self.chat(pf, cid).queue.qsize(), 1)
        if how == "command":
            await pf.send(cid, "/stop")
            self.assertIn("正在停下。", [r["text"] for r in self.log(pf, "note", cid)])
        else:
            self.assertTrue(await pf.stop_chat(cid))
        self.assertFalse(pf.meta(cid).get("unsent") or pf.meta(cid).get("hit"))
        self.assertFalse(await pf.resume_cut(cid))
        with patch.object(owed, "SWEEP", .2):
            pf = await self.reboot(pf)
            await self.quiet()
        self.assertEqual(got, [])
        self.assertFalse(self.ran("U"))

    async def test_users_words_stopped(self):
        await self.users_words("queued")

    async def test_users_words_stopped_before_wake(self):
        await self.users_words("before")

    async def test_users_words_stopped_by_command(self):
        await self.users_words("command")

    async def test_interrupt_fails_late(self):
        """停 A 的请求还没返回，A 自己先做完、B 已经开始了，请求这才报错：不连累 B。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)
        c, gate = self.chat(pf, cid), asyncio.Event()

        async def broken():
            await gate.wait()
            raise OSError("断了")
        c.client.interrupt = broken
        t = asyncio.ensure_future(c.stop_one(lambda p: p.job == a))
        await asyncio.sleep(0)
        self.touch("go-A")
        await self.on("B")
        gate.set()
        await t
        await self.quiet(.5)
        self.touch("go-B")
        await self.until(lambda: len(self.answers(pf)) == 2)
        self.assertEqual((self.answers(pf)[0][:2], self.answers(pf)[1]), ((a, "stopped"), self.ok(b, "B")))


class QuotaTests(JobsCase):
    async def test_each_goes_on(self):
        """两件都停在额度上：刷新后各开一轮，各自交回。"""
        pf = self.platform()
        cid, a, b = await self.parked(pf, "A", "B")
        self.assertTrue(pf.meta(cid)["limit"]["until"])
        self.touch("fresh")
        self.assertTrue(pf._wake_one(cid))
        await self.on("A")
        await self.finish(pf, a, b)

    async def test_restart_while_waiting(self):
        """等额度刷新时重启两次：照旧等着，刷新后各自接着做。"""
        pf = self.platform()
        cid, a, b = await self.parked(pf, "A", "B")
        for _ in range(2):
            pf = await self.reboot(pf)
            self.assertEqual([p.job for p in self.chat(pf, cid).parked], [a, b])
            self.assertFalse(jobs.state(pf, a, cid)["done"])
        self.touch("fresh")
        self.assertTrue(pf._wake_one(cid))
        await self.on("A")
        await self.finish(pf, a, b)

    async def test_queued_one_is_not_missed(self):
        """A 停在额度上，B 刚排进去就重启：刷新后两件都做。"""
        pf = self.platform()
        cid, a = await self.parked(pf, "A")
        with patch.object(session.Chat, "submit", lambda *x, **k: 0):
            _, b = self.give(pf, self.job("B"), cid)
        pf = await self.reboot(pf)
        self.touch("fresh")
        self.assertTrue(pf._wake_one(cid))
        await self.on("A")
        await self.finish(pf, a, b)

    async def test_other_job_done_meanwhile(self):
        """A 停在额度上，后面的 B 做完了：B 的结果不算 A 的，A 照旧等刷新。"""
        pf = self.platform()
        cid, a = await self.parked(pf, "A")
        _, b = self.give(pf, self.job("B"), cid)
        await self.on("B")
        self.touch("go-B")
        await self.back(pf, self.ok(b, "B"))
        self.assertEqual((pf.meta(cid)["limit"]["own"], len(self.chat(pf, cid).parked)), (False, 1))
        self.touch("fresh")
        self.assertTrue(pf._wake_one(cid))
        await self.on("A")
        self.touch("go-A")
        await self.back(pf, self.ok(b, "B"), self.ok(a, "A"))

    async def test_user_talks_meanwhile(self):
        """等的时候用户自己聊了一轮、发了文件：不算替 A 做完，A 刷新后自己接着做，重启后也一样。"""
        pf = self.platform()
        cid, a = await self.parked(pf, "A")
        await pf.send(cid, self.job("U"))
        await self.on("U")
        self.touch("go-U")
        await self.until(lambda: [r for r in self.log(pf, "answer", cid) if r["text"] == "U 的结果"])
        await self.quiet(.5)
        self.assertEqual(self.answers(pf), [])
        self.assertFalse(pf.meta(cid)["limit"]["own"])
        pf = await self.reboot(pf)
        self.touch("fresh")
        self.assertTrue(pf._wake_one(cid))
        await self.on("A")
        self.touch("go-A")
        await self.back(pf, self.ok(a, "A"))

    async def test_own_turn_and_job_both_wait(self):
        """用户自己那一轮也停在额度上：刷新后它和任务各接着做各的。"""
        pf = self.platform()
        cid, a = await self.parked(pf, "A")
        await pf.send(cid, self.limited("U"))
        await self.until(lambda: pf.meta(cid)["limit"]["own"] and not self.chat(pf, cid).busy)
        self.touch("fresh")
        got, real = [], session.Chat.submit
        with patch.object(session.Chat, "submit", lambda c, p, *x, **k: (got.append(p.job), real(c, p, *x, **k))[1]):
            self.assertTrue(pf._wake_one(cid))
        self.assertEqual(got, [None, a])
        await self.on("A")
        self.touch("go-A")
        await self.back(pf, self.ok(a, "A"))

    # ----- 等的时候换了模型：马上接着做，不等刷新 -----

    async def test_switch_on_the_page(self):
        """网页上换模型：几件都在等的，按原来的顺序一件一轮，各自交回。换思考深度、选的还是同一个，不算。"""
        pf = self.platform()
        cid, a, b = await self.parked(pf, "A", "B")
        self.touch("fresh")
        await pf.set_chat(cid, "effort", "low")
        await pf.set_chat(cid, "model", None)
        await self.quiet(.5)
        self.assertEqual(len(self.chat(pf, cid).parked), 2)
        await pf.set_chat(cid, "model", "opus")
        self.assertFalse(pf.meta(cid).get("limit"))
        await self.on("A")
        await self.finish(pf, a, b)
        self.assertEqual([r["text"] for r in self.log(pf, "note", cid) if "接着做" in r["text"]], ["换了模型，接着做刚才没做完的事"])

    async def test_switch_by_command(self):
        """发 /model 也一样；重启过也一样。"""
        pf = self.platform()
        cid, a, b = await self.parked(pf, "A", "B")
        pf = await self.reboot(pf)
        self.touch("fresh")
        await pf.send(cid, "/effort low")
        await pf.send(cid, "/model 不是模型名")
        await self.quiet(.5)
        self.assertEqual(len(self.chat(pf, cid).parked), 2)
        await pf.send(cid, "/model opus")
        await self.on("A")
        await self.finish(pf, a, b)

    async def test_switch_but_still_used_up(self):
        """换了还是撞上限额：回到等待，只试这一次；刷新后照样接着做。"""
        pf = self.platform()
        cid, a = await self.parked(pf, "A")
        was = len(self.log(pf, "answer", cid))
        await pf.set_chat(cid, "model", "opus")
        await self.until(lambda: pf.meta(cid).get("limit") and len(self.chat(pf, cid).parked) == 1 and not self.chat(pf, cid).busy)
        await self.quiet()
        self.assertEqual(len(self.log(pf, "answer", cid)), was + 1)
        self.assertEqual(self.answers(pf), [])
        self.touch("fresh")
        self.assertTrue(pf._wake_one(cid))
        await self.on("A")
        self.touch("go-A")
        await self.back(pf, self.ok(a, "A"))

    async def test_switch_while_busy(self):
        """正在做别的时候换的：做完手头这一轮就接着做。"""
        pf = self.platform()
        cid, a = await self.parked(pf, "A")
        await pf.send(cid, self.job("U"))
        await self.on("U")
        self.touch("fresh")
        await pf.set_chat(cid, "model", "opus")
        await self.quiet(.5)
        self.assertFalse(self.ran("A"))
        self.touch("go-U")
        await self.on("A")
        self.touch("go-A")
        await self.back(pf, self.ok(a, "A"))

    async def test_switch_goes_on_with_own_turn(self):
        """用户自己说的那一轮停在额度上：换了模型也接着做，只做一次。"""
        pf = self.platform()
        await pf.send("w-g", self.limited("U"))
        await self.until(lambda: pf.meta("w-g").get("limit") and not self.chat(pf, "w-g").busy)
        self.touch("fresh")
        got, real = [], session.Chat.submit
        with patch.object(session.Chat, "submit", lambda c, p, *x, **k: (got.append(str(p)), real(c, p, *x, **k))[1]):
            await pf.send("w-g", "/model opus")
            await pf.set_chat("w-g", "model", "sonnet")
        self.assertEqual(len(got), 1)
        self.assertIn("换了模型", got[0])

    async def test_others_switch_does_not_count(self):
        """群里别的人、共享电脑上的账号换模型：照旧等刷新。"""
        pf = self.platform()
        chats = pf.chats()
        chats["w-g"]["people"] = [{"id": "guest1", "name": "小王", "state": "in"}]
        pf.store.write(chats)
        await pf.send("w-g", self.limited("U"), call=True)
        await self.until(lambda: pf.meta("w-g").get("limit") and not self.chat(pf, "w-g").busy)
        with patch.object(session.Chat, "submit") as went:
            await pf.send("w-g", "/model opus", who="guest1", call=True)
            await pf.set_chat("w-g", "model", "haiku", acct="guest1")
            went.assert_not_called()
            self.assertTrue(pf.meta("w-g")["limit"]["own"])
            await pf.send("w-g", "/model sonnet", call=True)
            went.assert_called_once()

    async def test_no_longer_waits(self):
        """等太久、对话标为已完成、Agent 删掉：等着的都有明确结果。"""
        for why, mess in ((owed.LATE, lambda m: m["limit"].update(at=1)), (owed.SHUT, lambda m: m.update(archived=True)), (owed.GONE, None)):
            with self.subTest(why):
                pf = self.platform()
                cid, a = await self.parked(pf, "A")
                if mess:
                    chats = pf.chats()
                    mess(chats[cid])
                    pf.store.write(chats)
                    pf.wake_limited()
                else:
                    get = agents.get
                    with patch.object(agents, "get", lambda aid: None if aid == self.dev else get(aid)):
                        pf._wake_one(cid)
                await self.until(lambda: [x for x in self.answers(pf) if x[0] == a])
                self.assertEqual([x for x in self.answers(pf) if x[0] == a], [(a, "error", why, [])])
                self.assertFalse(pf.meta(cid).get("limit"))
                self.assertNotIn(a, pf.owed.live)
                await pf.shutdown()

    async def test_stop_after_restart_then_switch(self):
        """用户自己那一轮停在额度上，重启后点了停止，再换模型：不做。"""
        pf = self.platform()
        await pf.send("w-g", self.limited("U"))
        await self.until(lambda: pf.meta("w-g").get("limit") and not self.chat(pf, "w-g").busy)
        pf = await self.reboot(pf)
        got = self.spy(True)
        self.touch("fresh")
        self.assertTrue(await pf.stop_chat("w-g"))
        self.assertFalse(pf.meta("w-g").get("limit"))
        await pf.set_chat("w-g", "model", "opus")
        await self.quiet()
        self.assertEqual(got, [])
        self.assertFalse(self.ran("U"))

    async def test_switch_stop_switch(self):
        """换了模型排上了，还没轮到就停掉，再换一次：都不做。"""
        pf = self.platform()
        cid, a, b = await self.parked(pf, "A", "B")
        got = self.spy()
        self.touch("fresh")
        await pf.set_chat(cid, "model", "opus")
        self.assertTrue(await pf.stop_chat(cid))
        await pf.set_chat(cid, "model", "sonnet")
        await self.until(lambda: len(self.answers(pf)) == 2)
        self.assertEqual([x[:2] for x in self.answers(pf)], [(a, "stopped"), (b, "stopped")])
        await self.still(pf, cid, got, [])
        self.assertFalse(self.ran("A") or self.ran("B"))

    async def test_switch_done_then_all_the_rest(self):
        """换了模型做完了：再换一次、到点刷新、重启、补扫，都不再做。"""
        pf = self.platform()
        cid, a = await self.parked(pf, "A")
        got = self.spy()
        self.touch("fresh")
        await pf.set_chat(cid, "model", "opus")
        await self.on("A")
        self.touch("go-A")
        await self.back(pf, self.ok(a, "A"))
        await pf.set_chat(cid, "model", "sonnet")
        pf._wake_one(cid)
        await self.still(pf, cid, got, [a])
        with patch.object(owed, "SWEEP", .2):
            pf = await self.reboot(pf)
            await self.quiet()
        self.assertEqual([j for _, j, _ in got], [a])
        self.assertEqual(self.answers(pf), [self.ok(a, "A")])

    async def test_switch_before_wake(self):
        """重启后还没唤醒就换了模型：断的那件、停在额度上的那件各做一遍，唤醒、补扫不再多开。"""
        pf = self.platform()
        cid, a = await self.parked(pf, "A")
        _, b = self.give(pf, self.job("B"), cid)
        await self.on("B")
        pf = await self.reboot(pf, wake=False)
        got = self.spy()
        self.touch("fresh")
        await pf.set_chat(cid, "model", "opus")
        await self.wake(pf)
        with patch.object(owed, "SWEEP", 0):
            await pf.owed._sweep()
        self.touch("go-A"), self.touch("go-B")
        await self.until(lambda: len(self.answers(pf)) == 2)
        await self.still(pf, cid, got, [a, b])
        self.assertEqual(sorted(self.answers(pf)), sorted([self.ok(a, "A"), self.ok(b, "B")]))

    async def test_stop_one_keeps_own_turn(self):
        """任务和用户自己那一轮都在等，只停掉任务：用户那一轮照样等刷新。"""
        pf = self.platform()
        cid, a = await self.parked(pf, "A")
        await pf.send(cid, self.limited("U"))
        await self.until(lambda: pf.meta(cid)["limit"]["own"] and not self.chat(pf, cid).busy)
        self.assertTrue(await self.chat(pf, cid).stop_one(lambda p: p.job == a))
        self.assertTrue((pf.meta(cid).get("limit") or {}).get("own"))

    async def test_gave_up_is_not_waiting(self):
        """等得太久已经交回的，不再算停着：之后用户聊的照常留给托管。"""
        pf = self.platform()
        cid, a = await self.parked(pf, "A")
        _, b = self.give(pf, self.limited("B"), cid)
        c = self.chat(pf, cid)
        await self.until(lambda: len(c.parked) == 2 and not c.busy)
        pf.owed.edit(cid, "jobs_in", b, lambda e: e.update(stage=owed.SENT))   # 只有 A 不等了
        pf.owed.give_up(cid, owed.LATE)
        self.assertEqual([p.job for p in c.parked], [b])
        pf.owed.edit(cid, "jobs_in", b, lambda e: e.update(stage=owed.QUOTA))
        pf.owed.give_up(cid, owed.LATE)
        self.assertEqual(c.parked, [])


class KeptTests(JobsCase):
    ON = "all"                                # 平时的样子：会话交给托管进程

    async def test_kept_again_after_giving_up(self):
        """等额度的那件等得太久、已经交回了：之后用户聊的每一轮照常留给托管，重启不断。"""
        pf = self.platform()
        cid, a = await self.parked(pf, "A")
        pf.owed.give_up(cid, owed.LATE)
        await self.back(pf, (a, "error", owed.LATE, []))
        for name in "UV":
            await pf.send(cid, self.job(name))
            await self.on(name)
            self.assertTrue(self.chat(pf, cid).kept_on)
            self.touch("go-" + name)
            await self.until(lambda: not self.chat(pf, cid).busy)


class LaterTests(JobsCase):
    """还没轮到的都有着落：换了模型、补进来的、重启前排着的，开工之前再怎么重启都不丢，也不做两遍。"""

    async def own_waits(self, pf):
        """任务对话里用户自己那一轮停在额度上。返回 (任务对话, 做完的那件)。"""
        cid, a = self.give(pf, self.script(["done", "先做完了"]))
        await self.back(pf, (a, "done", "先做完了", []))
        await pf.send(cid, self.limited("U"))
        await self.until(lambda: pf.meta(cid).get("limit") and not self.chat(pf, cid).busy)
        return cid, a

    def none_left(self, pf, cid):
        self.assertFalse([k for k in ("hit", "unsent", "own", "limit") if pf.meta(cid).get(k)])

    async def test_switch_then_restart_before_it_starts(self):
        """换了模型，用户那一轮排上了、还没开工就重启，连着两次：还在，只做一遍。"""
        pf = self.platform()
        cid, _ = await self.own_waits(pf)
        got = self.spy()
        for n in range(2):
            if not n:
                await pf.set_chat(cid, "model", "opus")
            else:
                self.assertTrue(await pf.resume_cut(cid))
            self.assertEqual(self.chat(pf, cid).queue.qsize(), 1)
            await self.chat(pf, cid).stop(quitting=True)
            pf = await self.reboot(pf, listed=False, wake=False)
        self.assertEqual(got, [])
        with patch.object(owed, "SWEEP", .5):
            pf = await self.reboot(pf, listed=False)
            await self.until(lambda: got)
            await self.quiet(1)
        await self.still(pf, cid, got, [None])
        self.assertIn("换了模型", got[0][2])
        self.none_left(pf, cid)

    async def test_switch_behind_a_job_then_restart(self):
        """前面还有一件派活在做，用户那一轮排在它后面，这时重启（正常停、突然没了）：先接着做那件，再做用户的。"""
        for crash in (False, True):
            with self.subTest(crash=crash):
                pf = self.platform()
                was = len(self.answers(pf))
                cid, a = self.give(pf, self.script(["done", "先做完了"]))
                await self.until(lambda: len(self.answers(pf)) == was + 1)
                await pf.send(cid, self.limited("U"))
                await self.until(lambda: pf.meta(cid).get("limit") and not self.chat(pf, cid).busy)
                _, b = self.give(pf, self.job("B"), cid)
                await self.on("B")
                self.assertTrue(pf.meta(cid)["limit"]["own"])
                await pf.set_chat(cid, "model", "opus")
                self.assertEqual(self.chat(pf, cid).queue.qsize(), 1)
                got = self.spy()
                with patch.object(owed, "SWEEP", 2):
                    pf = await self.reboot(pf, crash=crash)
                    await self.on("B")
                    self.touch("go-B")
                    await self.until(lambda: len(got) == 2)
                    await self.quiet(2)
                    await self.still(pf, cid, got, [b, None])
                self.assertIn("换了模型", got[1][2])
                self.assertEqual(self.answers(pf)[was + 1:], [self.ok(b, "B")])
                self.none_left(pf, cid)
                os.remove(self.f("go-B"))
                await pf.shutdown()

    async def test_switch_then_stop_then_restart(self):
        """换了模型排上了，停掉，再重启：不做。"""
        pf = self.platform()
        cid, _ = await self.own_waits(pf)
        got = self.spy()
        await pf.set_chat(cid, "model", "opus")
        self.assertTrue(await pf.stop_chat(cid))
        self.none_left(pf, cid)
        with patch.object(owed, "SWEEP", .2):
            pf = await self.reboot(pf)
            await self.quiet()
        self.assertEqual(got, [])

    async def test_switch_before_wake_keeps_queued_words(self):
        """A 等额度、B 在做、用户还排着一句，重启后还没恢复就换了模型：三样都做，各一遍；中间再重启一次也一样。"""
        for again in (False, True):
            with self.subTest(again=again):
                pf = self.platform()
                was = len(self.answers(pf))
                cid, a = self.give(pf, self.limited("A"))
                await self.until(lambda: self.chat(pf, cid).parked and not self.chat(pf, cid).busy)
                _, b = self.give(pf, self.job("B"), cid)
                await self.on("B")
                await pf.send(cid, "/queue 独立排队的消息")
                pf = await self.reboot(pf, wake=False)
                got = self.spy()
                self.touch("fresh")
                await pf.set_chat(cid, "model", "opus")
                await self.on("A")
                if again:                     # A 已经开工了，用户那句还没恢复，又重启
                    self.assertEqual(pf.meta(cid)["unsent"]["later"], ["独立排队的消息"])
                    pf = await self.reboot(pf)
                    await self.on("A")
                else:
                    await self.wake(pf)
                with patch.object(owed, "SWEEP", 0):
                    await pf.owed._sweep()
                self.touch("go-A"), self.touch("go-B")
                await self.until(lambda: len(self.answers(pf)) == was + 2)
                await self.until(lambda: [1 for _, _, x in got if "独立排队的消息" in x])
                await self.quiet()
                self.assertEqual(len([1 for _, _, x in got if "独立排队的消息" in x]), 1)
                self.assertEqual(sorted(str(j) for _, j, _ in got), sorted(map(str, [a, b, None] + ([a] if again else []))))
                self.assertEqual(sorted(self.answers(pf)[was:]), sorted([self.ok(a, "A"), self.ok(b, "B")]))
                self.none_left(pf, cid)
                for x in ("fresh", "go-A", "go-B"):
                    os.remove(self.f(x))
                await pf.set_chat(cid, "model", None)
                await pf.shutdown()

    async def test_new_words_do_not_drop_old_ones(self):
        """重启前排着两句（一句是命令），起来后用户先说了新的：新的先做，排着的照样各做一次。"""
        pf = self.platform()
        cid, a = self.give(pf, self.job("A"))
        await self.on("A")
        await pf.send(cid, "/queue 排着的一")
        await pf.send(cid, "/queue 排着的二")
        pf = await self.reboot(pf, wake=False)
        got = self.spy()
        self.chat(pf, cid).submit("新说的") if cid in pf._bridge(cid).chats else pf._bridge(cid).chat(cid, "p2p").submit("新说的")
        await self.until(lambda: got and not self.chat(pf, cid).busy)
        self.assertEqual(pf.meta(cid)["unsent"]["later"], ["排着的一", "排着的二"])
        await self.wake(pf)
        await self.on("A")
        self.touch("go-A")
        await self.back(pf, self.ok(a, "A"))
        await self.until(lambda: len(got) == 3)
        await self.still(pf, cid, got, [None, a, None])
        self.assertIn("排着的一", got[2][2])
        self.assertIn("排着的二", got[2][2])

    async def test_hand_back_does_not_drop_the_cut_turn(self):
        """主对话里用户那一轮断了，起来后先轮到别的任务交回来的结果：用户那一轮照样接着做。"""
        pf = self.platform()
        cid, a = self.give(pf, self.job("A"))
        await self.on("A")
        await pf.send("w-g", self.job("U"))
        await self.on("U")
        pf = await self.reboot(pf, wake=False)
        got = self.spy(True)
        pf._bridge("w-g").chat("w-g", "p2p").submit(session.Task("别的任务交回来了"))
        await self.until(lambda: got and not self.chat(pf, "w-g").busy)
        self.assertTrue(await pf.resume_cut("w-g"))
        await self.until(lambda: [1 for c, _, x in got if c == "w-g" and x.startswith(runtime.RESUME)])

    async def test_restart_again_before_wake(self):
        """主对话里用户那一轮断了，还没轮到唤醒、先跑着别的任务交回来的结果，又重启：用户那一轮还在。"""
        pf = self.platform()
        cid, a = self.give(pf, self.job("A"))
        await self.on("A")
        await pf.send("w-g", self.job("U"))
        await self.on("U")
        pf = await self.reboot(pf, wake=False)
        pf._bridge("w-g").chat("w-g", "p2p").submit(session.Task(self.job("R")))
        await self.on("R")
        registry.write_state(self.h, restart_cut=None)   # 名单已经被上个进程取走了
        got = self.spy(True)
        with patch.object(owed, "SWEEP", 2):
            pf = await self.reboot(pf)
            await self.quiet(3)
        self.assertEqual(len([1 for c, _, x in got if c == "w-g" and x.startswith(runtime.RESUME)]), 2)   # 它和 R 各接着做一次

    async def test_restart_twice_merges_words(self):
        """接着做的还没开工、用户又排了一句，再重启：前后两句都在。"""
        pf = self.platform()
        cid, a = self.give(pf, self.job("A"))
        await self.on("A")
        await pf.send(cid, "/queue 第一句")
        pf = await self.reboot(pf)
        await self.on("A")
        await pf.send(cid, "/queue 第二句")
        await self.down(pf)
        self.assertEqual(registry.read_state(self.h)["chats"][cid]["unsent"]["later"], ["第一句", "第二句"])


class OldStateTests(JobsCase):
    """升级：旧代码真实跑出来的状态（old_state/，怎么造的见 make.py）给新代码读。"""

    def load(self, name):
        """装好旧状态，返回 (成员或任务对话, 编号按先后)。"""
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "old_state", name + ".json")) as f:
            s = f.read()
        for a, b in (("$DEV", self.dev), ("$BOSS", self.boss), ("$WORK", self.work), ("$HOME", self.home)):
            s = s.replace(a, b)
        d = json.loads(s)
        pf = self.platform()                  # 只用来写对话记录
        for cid, rows in d["logs"].items():
            for r in rows:
                pf.channel.logs.append(cid, r)
        registry.write_state(self.h, chats=d["chats"], restart_cut={"at": registry.now(), "chats": d["cut"]})
        cid = next((c for c in d["chats"] if c != "w-g"), "w-g")
        es = d["chats"][cid].get("jobs_in") or {}
        return cid, *sorted(es, key=lambda w: es[w]["start"])

    def notes(self, pf, cid):
        return [r["text"] for r in self.log(pf, "note", cid) if r["text"] == owed.RESAY]

    async def run_old(self, name):
        cid, *ids = self.load(name)
        got = self.spy()
        with patch.object(owed, "SWEEP", 1):
            pf = await self.up()
            await self.quiet(3)
            for _ in range(2):                # 再重启也不会冒出来
                pf = await self.reboot(pf)
                await self.quiet()
        return pf, cid, ids, got

    async def test_stopped_while_connecting(self):
        """显示已停止的那件，原话不会当成用户说的又做一遍。"""
        pf, cid, (a,), got = await self.run_old("connecting")
        self.assertEqual(got, [])
        self.assertEqual(pf.meta(cid)["jobs_in"][a]["state"], "stopped")
        self.assertFalse(pf.meta(cid).get("unsent"))
        self.assertEqual(self.notes(pf, cid), [])   # 派它的对话已经知道了

    async def test_stopped_while_running(self):
        """在做的、排着的都显示已停止：不另开一轮没有编号的；用户自己排着的那句照做。"""
        pf, cid, ids, got = await self.run_old("running")
        self.assertEqual([(c, j) for c, j, _ in got], [(cid, None)])
        self.assertIn("顺便看看日志", got[0][2])
        self.assertNotIn(runtime.RESUME, got[0][2])

    async def test_one_ends_with_the_other(self):
        """B 的话以 A 的话结尾：各做各的。"""
        pf, cid, (a, b), got = await self.run_old("suffix")
        self.assertEqual([j for _, j, _ in got][:2], [b, a])
        said = {j: x for _, j, x in got}
        self.assertIn("先导出数据再", said[b])
        self.assertNotIn("先导出数据再", said[a])

    async def test_same_words_twice(self):
        """两件的话一模一样、分不清是哪件：都记成没做完。"""
        pf, cid, (a, b), got = await self.run_old("same")
        self.assertEqual(got, [])
        self.assertEqual(sorted(self.answers(pf)), sorted([(a, "lost", owed.LOST, []), (b, "lost", owed.LOST, [])]))

    async def test_stopped_while_waiting_for_quota(self):
        """停在额度上的那件已经显示停止了：到点刷新、换模型也不再做。"""
        cid, a = self.load("quota")
        got = self.spy()
        pf = await self.up()
        self.touch("fresh")
        pf._wake_one(cid)
        await pf.set_chat(cid, "model", "opus")
        await self.quiet()
        self.assertEqual(got, [])
        self.assertFalse(pf.meta(cid).get("limit"))

    async def test_user_waiting_after_the_job_is_done(self):
        """派来的早做完了，停在额度上的是用户自己说的：接着等，到点接着做一次。"""
        cid, a = self.load("user_quota")
        got = self.spy()
        with patch.object(owed, "SWEEP", .5):
            pf = await self.up()
            await self.quiet()
            self.assertEqual(got, [])
            self.assertTrue(pf.meta(cid)["limit"]["own"])
            pf = await self.reboot(pf)        # 还在等的时候又重启
            self.assertTrue(pf.meta(cid)["limit"]["own"])
            self.touch("fresh")
            self.assertTrue(pf._wake_one(cid))
            await self.until(lambda: got)
            await self.quiet()
            await self.still(pf, cid, got, [None])
        self.assertIn("额度", got[0][2])
        self.assertEqual(pf.meta(cid)["jobs_in"][a]["state"], "done")
        self.assertEqual(self.notes(pf, cid), [])

    async def test_user_and_job_both_waiting(self):
        """派来的和用户自己说的都停在额度上、派来的已经显示停止：不自动接，请用户重新发，只说一次。"""
        pf, cid, (a,), got = await self.run_old("both_quota")
        self.touch("fresh")
        pf._wake_one(cid)
        await self.quiet()
        self.assertEqual(got, [])
        self.assertEqual(pf.meta(cid)["jobs_in"][a]["state"], "stopped")
        self.assertEqual(self.notes(pf, cid), [owed.RESAY])

    async def test_who_spoke(self):
        """派来的停在额度上时，用户早就聊完的、只发过命令的不算；那时候说的、派来之前说了还没答完的都算。"""
        self.platform()
        said = lambda at, text="看看这个", **kw: {"type": "user", "text": text, "at": at, **kw}
        done = lambda at, state="done": {"type": "answer", "state": state, "at": at}
        job = said(10, dispatch=True, from_chat="w-g")
        for want, logs in ((False, [job, done(12, "error")]),
                           (False, [said(1), done(2), job, done(12, "error")]),
                           (False, [job, done(12, "error"), said(13, "/model opus")]),
                           (True, [job, done(12, "error"), said(13), done(14, "error")]),
                           (True, [job, said(11, "/queue 顺便看看日志"), done(12, "error")]),
                           (True, [said(1), done(2), said(8), job, done(11, "error"), done(12, "error")]),
                           (True, [said(1), done(2, "error"), job, done(12, "error")])):
            with self.subTest(logs=logs):
                self.assertEqual(owed._spoke(logs, 10), want)

    async def test_plain_chat_switch_then_restart(self):
        """普通对话停在额度上，升级后换了模型（或者额度刷新了），排上了、还没开工又重启：只接着做一遍。"""
        for switch in (True, False):
            for listed in (True, False):
                with self.subTest(switch=switch, listed=listed):
                    cid, = self.load("plain_quota")
                    got = self.spy(True)
                    self.touch("fresh")
                    with patch.object(owed, "SWEEP", .5):
                        pf = await self.up()
                        if switch:
                            await pf.set_chat(cid, "model", "opus")
                        else:
                            self.assertTrue(pf._wake_one(cid))
                        self.assertEqual(self.chat(pf, cid).queue.qsize(), 1)
                        await self.chat(pf, cid).stop(quitting=True)
                        pf = await self.reboot(pf, listed=listed)
                        await self.until(lambda: got)
                        await self.quiet(2)
                    self.assertEqual([(c, j) for c, j, _ in got], [(cid, None)])
                    self.assertIn("换了模型" if switch else "额度", got[0][2])
                    self.assertNotIn(runtime.RESUME, got[0][2])
                    self.assertFalse([k for k in ("hit", "unsent", "own", "limit") if pf.meta(cid).get(k)])
                    await pf.shutdown()

    async def test_plain_chat_cut(self):
        """普通对话真的断在老版本里的那一轮，和以前一样接着做。"""
        self.load("plain_quota")
        st = registry.read_state(self.h)["chats"]
        st["w-g"]["limit"] = None
        registry.write_state(self.h, chats=st, restart_cut={"at": registry.now(), "chats": ["w-g"]})
        self.touch("fresh")
        got = self.spy(True)
        with patch.object(owed, "SWEEP", .5):
            await self.up()
            await self.until(lambda: got)
            await self.quiet()
        self.assertEqual(len(got), 1)
        self.assertIn(runtime.RESUME, got[0][2])

    async def test_users_own_words(self):
        """任务对话里用户自己说的、还没交过去的：照做一次。"""
        pf, cid, _, got = await self.run_old("user")
        self.assertEqual([(c, j) for c, j, _ in got], [(cid, None)])
        self.assertTrue(got[0][2].endswith("再核对一遍"))

    async def test_users_turn_cut(self):
        """任务对话里用户直接说的那一轮断在半路：不自动接，请他重新发，只说一次。"""
        pf, cid, _, got = await self.run_old("user_running")
        self.assertEqual(got, [])
        self.assertEqual(self.notes(pf, cid), [owed.RESAY])

    async def test_member(self):
        """群成员子对话里没处理完的：不自动做，在子对话里说一次；外面的群里不露出来。"""
        pf, sub, _, got = await self.run_old("member")
        self.assertEqual(got, [])
        self.assertEqual(self.notes(pf, sub), [owed.RESAY])
        self.assertFalse(pf.meta(sub).get("unsent"))
        self.assertNotIn("只说给你听的", json.dumps(pf.channel.logs.read("w-g"), ensure_ascii=False))
        self.assertEqual(self.notes(pf, "w-g"), [])

    async def test_real_start(self):
        """真的走一遍 cli._serve：派活的原话不再做，用户排着的那句照做，连着起两次也只做一次。"""
        cid, *ids = self.load("running")
        got = self.spy()
        entry, made, real = {"kind": "platform", "channel": "web", "port": 0}, [], self.P.Platform.attach

        def attach(pf, ch):
            made.append(pf)
            self.now = pf
            return real(pf, ch)

        async def start(ch):
            pass
        stops = []
        with patch.object(self.P.Platform, "attach", attach), patch.object(self.P.WebChannel, "start", start), patch.object(owed, "SWEEP", .5), \
                patch.object(asyncio.get_running_loop(), "add_signal_handler", lambda sig, fn, *a: stops.append(fn) if sig == signal.SIGTERM else None):
            for n in range(2):
                t = asyncio.ensure_future(cli._serve(self.h, entry, None, "bg"))
                await self.until(lambda: len(stops) > n or t.done())
                await self.quiet(3)
                stops[-1]()
                await t
        self.assertEqual(len(made), 2)
        self.assertEqual([(c, j) for c, j, _ in got], [(cid, None)])
        self.assertIn("顺便看看日志", got[0][2])
        self.assertNotIn(runtime.RESUME, got[0][2])
        self.assertEqual({e["state"] for e in registry.read_state(self.h)["chats"][cid]["jobs_in"].values()}, {"stopped"})


class KeptLaterTests(JobsCase):
    ON = "all"

    async def test_queued_behind_a_kept_turn(self):
        """用户在聊的一轮由托管进程接着做，后面排着换了模型要接着做的那一轮：重启后轮到它，只做一遍。"""
        for crash in (False, True):
            with self.subTest(crash=crash):
                pf = self.platform()
                await pf.send("w-g", self.limited("U"))
                await self.until(lambda: pf.meta("w-g").get("limit") and not self.chat(pf, "w-g").busy)
                lim = pf.meta("w-g")["limit"]
                await pf.send("w-g", self.job("V"))
                await self.on("V")
                await self.until(lambda: self.chat(pf, "w-g").kept_on)
                chats = pf.chats()
                chats["w-g"]["limit"] = lim   # 正在做的时候换的
                pf.store.write(chats)
                await pf.set_chat("w-g", "model", "opus")
                self.assertEqual(self.chat(pf, "w-g").queue.qsize(), 1)
                got = self.spy(True)
                with patch.object(owed, "SWEEP", 1):
                    if crash:
                        pf, taken = await self.restart(pf, crash=True)
                        pf.owed.start()
                    else:
                        pf = await self.reboot(pf)
                    self.assertIn("w-g", pf._bridge("w-g").chats)
                    self.assertTrue(pf.meta("w-g").get("own"))
                    await self.quiet(1.5)
                    self.touch("go-V")
                    await self.until(lambda: len(got) >= 2 and not self.chat(pf, "w-g").busy)
                    await self.quiet()
                self.assertEqual(len([1 for _, _, x in got if "换了模型" in x]), 1)
                self.assertFalse(pf.meta("w-g").get("own"))
                os.remove(self.f("go-V"))
                await pf.set_chat("w-g", "model", None)
                await pf.shutdown()


class RecordTests(JobsCase):
    async def test_unfinished_and_untaken_kept(self):
        """没做完的、结果还没取走的，再多也留着；交回了的只留最近几件。"""
        pf = self.platform()
        with patch.object(owed, "KEEP", 3), patch.object(jobs, "_finish", lambda *x, **k: None):
            cid, a, b = await self.two(pf)
            self.touch("go-A")
            await self.on("B")
            ids = [a, b] + [self.give(pf, self.script(["done", str(i)]), cid)[1] for i in range(6)]
            self.assertEqual(list(pf.meta(cid)["jobs_in"]), ids)
            self.assertEqual(jobs.state(pf, a, cid)["text"], "A 的结果")
            self.touch("go-B")
            await self.until(lambda: not owed.opened(pf.meta(cid)))
            for w in ids[:6]:
                pf.owed.got(cid, w)
            _, c = self.give(pf, self.script(["done", "C"]), cid)
            self.assertEqual(list(pf.meta(cid)["jobs_in"]), [*ids[6:], c])

    async def test_far_result_taken(self):
        """别的电脑来取：取到了才算交回。"""
        pf = self.platform()
        cid, a = self.give(pf, self.script(["done", "好了"]))
        with patch.object(jobs, "_finish", lambda *x, **k: None):
            await self.until(lambda: not owed.opened(pf.meta(cid)))
            self.assertNotIn("got", pf.meta(cid)["jobs_in"][a])
            self.assertEqual(jobs.state(pf, a, cid, True)["text"], "好了")
            self.assertTrue(pf.meta(cid)["jobs_in"][a]["got"])
            self.assertEqual(jobs.state(pf, a, cid, True)["text"], "好了")   # 回包丢了再来取，还在

    def old(self, cid):
        def edit(st):
            st[cid]["jobs_in"] = {w: {"start": j["start"]} for w, j in st[cid]["jobs_in"].items()}
            st[cid].pop("now", None), st[cid].pop("hit", None)
        return edit

    async def test_old_records(self):
        """升级前留下的记录（只有开始时间）：先交代的接着做，后面的照记录里的原话去做。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)
        pf = await self.reboot(pf, crash=True, edit=self.old(cid))
        await self.on("A")
        await self.finish(pf, a, b)

    async def test_old_record_nobody_waits(self):
        """派它的对话早就不等了的老记录：补扫时结掉，不翻出来重做。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)

        def edit(st):
            self.old(cid)(st)
            st["w-g"].pop("jobs")
        with patch.object(owed, "SWEEP", 0):
            pf = await self.reboot(pf, crash=True, listed=False, edit=edit)
            await self.until(lambda: not owed.opened(pf.meta(cid)))
        await self.quiet()
        self.assertEqual({j["state"] for j in pf.meta(cid)["jobs_in"].values()}, {"lost"})
        self.assertFalse(self.ran("A") or self.ran("B"))

    async def test_old_record_then_quota_then_restart(self):
        """升级前的记录接着做时又停在额度上，再重启、再刷新：不出错，接得上。"""
        pf = self.platform()
        cid, a = self.give(pf, self.job("A", ["limit", self.f("first")]))
        self.touch("first")
        c = self.chat(pf, cid)
        await self.on("A")
        os.remove(self.f("first"))
        pf = await self.reboot(pf, crash=True, edit=self.old(cid))
        await self.until(lambda: self.chat(pf, cid).parked and not self.chat(pf, cid).busy)
        pf = await self.reboot(pf)
        self.assertEqual([p.job for p in self.chat(pf, cid).parked], [a])
        self.touch("first")
        self.assertTrue(pf._wake_one(cid))
        await self.on("A")
        self.touch("go-A")
        await self.back(pf, self.ok(a, "A"))

    def old_unsent(self, cid, now):
        """老版本刚把一件取出来、还没发过去就停了：记录只有开始时间，原话在 unsent 里。"""
        def edit(st):
            self.old(cid)(st)
            st[cid]["unsent"] = {"now": now, "later": []}
        return edit

    async def test_old_record_with_unsent(self):
        """升级前的任务又在 jobs_in 又在 unsent：只做一遍，用的是 unsent 里的原话。"""
        for again in (False, True):           # 老版本里接着做时又停了一次的，前面多套了一层
            with self.subTest(again):
                pf = self.platform()
                was = len(self.answers(pf))
                cid, a, b = await self.two(pf)
                words = pf.meta(cid)["jobs_in"][a]["prompt"]
                got = self.spy()
                with patch.object(owed, "SWEEP", 2):
                    pf = await self.reboot(pf, crash=True, edit=self.old_unsent(cid, f"{runtime.FRESH}\n\n{words}" if again else words))
                    await self.on("A")
                    self.touch("go-A")
                    await self.on("B")
                    self.touch("go-B")
                    await self.until(lambda: len(self.answers(pf)) == was + 2)
                    await self.quiet(2)
                    await self.still(pf, cid, got, [a, b])
                self.assertEqual(got[0][2], words)
                self.assertEqual(self.answers(pf)[was:], [self.ok(a, "A"), self.ok(b, "B")])
                os.remove(self.f("go-A")), os.remove(self.f("go-B"))
                await pf.shutdown()

    async def test_old_unsent_matches_nothing(self):
        """unsent 里是派来的活，却对不上是哪件：记成没做完，不拿它另开一轮。"""
        pf = self.platform()
        cid, a = self.give(pf, self.job("A"))
        await self.on("A")
        words = pf.meta(cid)["jobs_in"][a]["prompt"]

        def edit(st):
            self.old_unsent(cid, words)(st)
            st[cid]["jobs_in"][a]["start"] += 100
        got = self.spy()
        with patch.object(owed, "SWEEP", .5):
            pf = await self.reboot(pf, crash=True, edit=edit)
            await self.back(pf, (a, "lost", owed.LOST, []))
            await self.quiet()
        self.assertEqual(got, [])

    async def test_old_unsent_is_the_users(self):
        """unsent 里是用户自己说的、后面排着老任务：各做一遍。"""
        pf = self.platform()
        cid, x = self.give(pf, self.script(["done", "先做完了"]))
        await self.until(lambda: self.answers(pf))
        u = self.job("U")
        await pf.send(cid, u)
        await self.on("U")
        _, b = self.give(pf, self.job("B"), cid)
        got = self.spy()
        pf = await self.reboot(pf, crash=True, edit=self.old_unsent(cid, u))
        await self.on("U")
        self.touch("go-U")
        await self.on("B")
        self.touch("go-B")
        await self.back(pf, (x, "done", "先做完了", []), self.ok(b, "B"))
        await self.still(pf, cid, got, [None, b])

    async def test_old_record_without_words(self):
        """升级前的记录对不上原话：记成没做完，不拿别的任务的话来做。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)

        def edit(st):
            self.old(cid)(st)
            st[cid]["jobs_in"][a]["start"] = st[cid]["jobs_in"][b]["start"] - .0001
        pf = await self.reboot(pf, crash=True, edit=edit)
        await self.on("B")
        self.touch("go-B")
        await self.until(lambda: len(self.answers(pf)) == 2)
        self.assertEqual(sorted(self.answers(pf)), sorted([(a, "lost", owed.LOST, []), self.ok(b, "B")]))

    async def test_old_record_nothing_matches(self):
        """一件都对不上：都记成没做完，再唤醒也不另开一轮没有编号的。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)

        def edit(st):
            self.old(cid)(st)
            for j in st[cid]["jobs_in"].values():
                j["start"] += 100
        pf = await self.reboot(pf, crash=True, edit=edit)
        self.assertFalse(await pf.resume_cut(cid))
        await self.until(lambda: len(self.answers(pf)) == 2)
        await self.quiet()
        self.assertEqual(sorted(self.answers(pf)), sorted([(a, "lost", owed.LOST, []), (b, "lost", owed.LOST, [])]))
        self.assertFalse(self.ran("A") or self.ran("B") or self.chat(pf, cid).current)

    async def test_one_bad_record(self):
        """一条坏记录只结掉它自己，别的照样接着做。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)
        pf = await self.reboot(pf, edit=lambda st: st[cid]["jobs_in"][a].pop("prompt"))
        await self.on("B")
        self.touch("go-B")
        await self.until(lambda: len(self.answers(pf)) == 2)
        self.assertEqual(sorted(self.answers(pf)), sorted([(a, "lost", owed.LOST, []), self.ok(b, "B")]))

    async def test_one_bad_bind(self):
        pf = self.platform()
        cid, a, b = await self.two(pf)
        real = jobs.resumed

        def bad(pf, cid, task, wid):
            if wid == a:
                raise ValueError("坏了")
            return real(pf, cid, task, wid)
        with patch.object(jobs, "resumed", bad):
            pf = await self.reboot(pf)
        await self.on("B")
        self.touch("go-B")
        await self.until(lambda: len(self.answers(pf)) == 2)
        self.assertEqual(sorted(x[:2] for x in self.answers(pf)), sorted([(a, "lost"), (b, "done")]))

    async def test_sweep_builds_nothing(self):
        """都做完了的任务对话：补扫不建会话。"""
        pf = self.platform()
        chats = pf.chats()
        for i in range(50):
            chats[f"w-{i}"] = {"type": "p2p", "agent": self.dev, "jobs_in": {f"k-{i}": {"v": 1, "start": 1, "state": "done", "got": True}}}
        pf.store.write(chats)
        with patch.object(owed, "SWEEP", 0), patch.object(pf, "_bridge") as made:
            await pf.owed._sweep()
        made.assert_not_called()


class GroupTests(ResumeCase):
    async def at(self, pf, text, **kw):
        return (await pf.mentions.send("w-g", text, [self.dev], **kw))["rids"][0]

    def said(self, pf):
        return {r["id"]: (r.get("state"), r.get("text")) for r in self.log(pf, "mention")}

    def sub(self, pf):
        return pf.mentions.sub("w-g", self.dev)

    async def two(self, pf, **kw):
        a = await self.at(pf, self.job("A"), **kw)
        await self.on("A")
        b = await self.at(pf, "/queue " + self.job("B"), **kw)
        await self.until(lambda: len(pf.meta(self.sub(pf)).get("ats") or {}) == 2)
        return self.sub(pf), a, b

    async def finish(self, pf, a, b):
        self.touch("go-A")
        await self.on("B")
        self.touch("go-B")
        await self.until(lambda: self.said(pf)[b][0] == "done")
        self.assertEqual(self.said(pf), {a: ("done", "A 的结果"), b: ("done", "B 的结果")})
        self.assertEqual(pf.meta(self.sub(pf))["ats"], {})

    async def test_each_answers_its_own(self):
        """A 是干活中、留着之前的步骤；B 还在排队，不带 A 的步骤；各答各的。"""
        pf = self.platform()
        sub, a, b = await self.two(pf)
        self.chat(pf, sub).turn.steps.append("读文件")
        pf = await self.reboot(pf)
        rows = {r["id"]: r for r in self.log(pf, "mention")}
        self.assertEqual((rows[a]["state"], rows[a]["steps"]), ("queued", ["读文件"]))
        self.assertEqual((rows[b]["state"], rows[b].get("steps")), ("queued", None))
        await self.on("A")
        await self.finish(pf, a, b)

    async def test_stop_then_restart(self):
        """停掉排着的、在做的，不等收尾马上重启：都不再做。"""
        pf = self.platform()
        sub, a, b = await self.two(pf)
        self.assertTrue(await pf.mentions.stop(b))
        self.assertTrue(await pf.mentions.stop(a))
        pf = await self.reboot(pf)
        await self.quiet()
        self.assertEqual({k: v[0] for k, v in self.said(pf).items()}, {a: "stopped", b: "stopped"})
        self.assertFalse(self.ran("A") or self.ran("B"))

    async def test_stop_only_the_queued_one(self):
        pf = self.platform()
        sub, a, b = await self.two(pf)
        self.assertTrue(await pf.mentions.stop(b))
        pf = await self.reboot(pf)
        await self.on("A")
        self.touch("go-A")
        await self.until(lambda: self.said(pf)[a][0] == "done")
        await self.quiet()
        self.assertEqual(self.said(pf), {a: ("done", "A 的结果"), b: ("stopped", "")})
        self.assertFalse(self.ran("B"))

    async def test_stop_one_that_waits_for_quota(self):
        """A 停在额度上、B 在做，停掉 A：不打断 B；马上重启，A 也不再做。"""
        pf = self.platform()
        a = await self.at(pf, self.limited("A"))
        sub = self.sub(pf)
        await self.until(lambda: sub in pf.chats() and pf.chats()[sub].get("limit"))
        b = await self.at(pf, "/queue " + self.job("B"))
        await self.on("B")
        self.assertTrue(await pf.mentions.stop(a))
        pf = await self.reboot(pf)
        self.touch("fresh")
        await self.on("B")
        self.touch("go-B")
        await self.until(lambda: self.said(pf)[b][0] == "done")
        self.assertEqual(self.said(pf), {a: ("stopped", ""), b: ("done", "B 的结果")})
        self.assertFalse(pf.meta(sub).get("limit"))

    async def test_switch_members_model(self):
        """成员停在额度上，在群里给它换模型（设置里换、@ 它发 /model）：马上接着答那一条。别的人换的不算。"""
        for how in ("set", "command"):
            with self.subTest(how):
                pf = self.platform()
                a = await self.at(pf, self.limited("A"))
                sub = self.sub(pf)
                await self.until(lambda: sub in pf.chats() and pf.chats()[sub].get("limit") and not self.chat(pf, sub).busy)
                self.touch("fresh")
                await pf.mentions.send("w-g", "/model haiku", [self.dev], person={"id": "guest1", "name": "小王"})
                await self.quiet(.5)
                self.assertFalse(self.ran("A"))
                if how == "set":
                    await pf.set_chat("w-g", "model", "opus", self.dev)
                else:
                    await self.at(pf, "/model opus")
                await self.on("A")
                self.touch("go-A")
                await self.until(lambda: self.said(pf)[a] == ("done", "A 的结果"))
                self.assertFalse(next(r for r in self.log(pf, "mention") if r["id"] == a)["limit"])
                await pf.set_chat("w-g", "model", None, self.dev)
                os.remove(self.f("fresh")), os.remove(self.f("go-A"))
                await pf.shutdown()

    async def test_own_words_do_not_take_over(self):
        """断的是用户在成员对话里直接说的那一轮：不去改群里早就停下的那条。"""
        pf = self.platform()
        a = await self.at(pf, self.job("A"))
        await self.on("A")
        await pf.mentions.stop(a)
        await self.until(lambda: self.said(pf)[a][0] == "stopped")
        await pf.send(self.sub(pf), self.job("U"))
        await self.on("U")
        pf = await self.reboot(pf)
        self.assertEqual(self.said(pf)[a][0], "stopped")
        await self.until(lambda: [r for r in self.log(pf, "answer", self.sub(pf)) if runtime.RESUME in r["text"]])

    async def test_self_started_turn(self):
        """成员自己开的一轮（report）被打断：接着做完，结果记回那一条，附上的文件也在。"""
        pf = self.platform()
        await self.at(pf, self.script(["done", "好"]))
        await self.until(lambda: [x for x in self.said(pf).values() if x[0] == "done"])
        pf.mentions.report("w-g", self.dev, self.job("R"), {"files": [{"name": "x.txt"}], "files_chat": "w-x"})
        await self.on("R")
        rid = self.log(pf, "mention")[-1]["id"]
        pf = await self.reboot(pf)
        self.touch("go-R")
        await self.until(lambda: self.said(pf)[rid][0] == "done")
        r = self.log(pf, "mention")[-1]
        self.assertEqual((r["id"], r["report"], r["files"][0]["name"]), (rid, True, "x.txt"))

    async def test_awake_turn_is_claimed_at_once(self):
        """会话自己开的一轮：登记的当时就认领了编号。"""
        pf = self.platform()
        await self.at(pf, self.script(["done", "好"]))
        await self.until(lambda: [x for x in self.said(pf).values() if x[0] == "done"])
        t = pf.mentions.awake(self.sub(pf))
        self.assertIn(t.job, pf.owed.live)
        t.finish("ok", "后台跑完了")
        await self.until(lambda: self.said(pf)[t.job] == ("done", "后台跑完了"))

    async def test_speaker_kept(self):
        """多人群聊里别人 @ 的：重启后在做的、排着的，真跑起来还是按他的权限。"""
        pf = self.platform()
        chats = pf.chats()
        chats["w-g"]["people"] = [{"id": "guest1", "name": "小王", "state": "in"}]
        pf.store.write(chats)
        fence = people.fence_for(pf, "w-g", "guest1")
        self.assertTrue(fence)
        sub, a, b = await self.two(pf, person={"id": "guest1", "name": "小王"})
        self.assertEqual(self.chat(pf, sub).as_fence, fence)
        pf = await self.reboot(pf)
        for name in "AB":
            await self.on(name)
            c = self.chat(pf, sub)
            self.assertEqual((c.as_fence, c.fenced()), (fence, True))
            self.touch("go-" + name)
        await self.until(lambda: self.said(pf)[b][0] == "done")

    async def nothing_runs(self, pf, a, b):
        await self.quiet()
        sub = self.sub(pf)
        self.assertFalse(self.ran("A") or self.ran("B"))
        self.assertEqual({k: v[0] for k, v in self.said(pf).items()}, {a: "lost", b: "lost"})
        c = pf._bridge(sub).chats.get(sub)
        self.assertFalse(c and (c.busy or c.queue.qsize() or c.parked))
        self.assertEqual([r["text"] for r in self.log(pf, "answer", sub) if "收到" in r["text"]], [])

    async def test_old_records_are_not_run(self):
        """升级前留下的、没按编号记的：只记成没做完，也不另开一轮没有编号的；唤醒、补扫、额度刷新都一样。"""
        for how in ("wake", "sweep", "quota"):
            with self.subTest(how):
                pf = self.platform()
                sub, a, b = await self.two(pf)

                def edit(st):
                    for k in ("ats", "now", "hit"):
                        st[sub].pop(k, None)
                    if how == "quota":
                        st[sub]["limit"] = {"until": 1, "at": time.time()}
                with patch.object(owed, "SWEEP", .1 if how == "sweep" else 150):
                    pf = await self.reboot(pf, crash=True, wake=how == "wake", edit=edit)
                    if how == "quota":
                        self.assertFalse(pf._wake_one(sub))
                    if how == "sweep":
                        await self.quiet(.5)
                        await self.wake(pf)
                    await self.nothing_runs(pf, a, b)
                await pf.shutdown()
                chats = pf.chats()
                chats.pop(sub)
                pf.store.write(chats)
                pf.channel.logs.remove("w-g"), pf.channel.logs.remove(sub)

    async def test_just_taken(self):
        """前一条做完了、B 刚从队列里取走还没开始就停掉：群里写已停止，也真的没做。"""
        pf = self.platform()
        await self.at(pf, self.script(["done", "好"]))
        await self.until(lambda: [x for x in self.said(pf).values() if x[0] == "done"])
        sub = self.sub(pf)
        await self.until(lambda: not self.chat(pf, sub).current)
        got = self.spy()
        b = await self.at(pf, self.job("B"))
        for _ in range(2000):                 # 刚排进去
            if b in pf.owed.live:
                break
            await asyncio.sleep(0)
        await self.taken(self.chat(pf, sub))
        self.assertTrue(await pf.mentions.stop(b))
        await self.until(lambda: self.said(pf)[b][0] == "stopped")
        await self.still(pf, sub, got, [])
        self.assertFalse(self.ran("B"))

    async def test_wake_done_then_sweep(self):
        """一条 @ 被打断：唤醒后做完、写回群里，再补扫，再重启，都不多开。"""
        pf = self.platform()
        a = await self.at(pf, self.job("A"))
        await self.on("A")
        sub, got = self.sub(pf), self.spy()
        with patch.object(owed, "SWEEP", 4):
            pf = await self.reboot(pf)
            await self.on("A")
            self.touch("go-A")
            await self.until(lambda: self.said(pf)[a] == ("done", "A 的结果"))
            await self.quiet(4)
            await self.still(pf, sub, got, [a])
        with patch.object(owed, "SWEEP", .2):
            pf = await self.reboot(pf)
            await self.quiet()
        self.assertEqual(len(got), 1)

    async def test_old_unsent_is_not_run(self):
        """升级前的成员对话里留着 unsent：同样不自动做，唤醒、补扫都一样。"""
        for what in ("now", "later"):
            with self.subTest(what):
                pf = self.platform()
                sub, a, b = await self.two(pf)
                words = pf.meta(sub)["ats"][a]["prompt"]

                def edit(st):
                    for k in ("ats", "now", "hit"):
                        st[sub].pop(k, None)
                    st[sub]["unsent"] = {"now": words if what == "now" else None, "later": [words] if what == "later" else []}
                got = self.spy()
                with patch.object(owed, "SWEEP", .5):
                    pf = await self.reboot(pf, crash=True, edit=edit)
                    await self.nothing_runs(pf, a, b)
                self.assertEqual(got, [])
                await pf.shutdown()
                chats = pf.chats()
                chats.pop(sub)
                pf.store.write(chats)
                pf.channel.logs.remove("w-g"), pf.channel.logs.remove(sub)

    async def test_old_unsent_and_a_new_one_first(self):
        """升级后还没唤醒，群里先 @ 了新的一条：新的照做，老的那句仍然不做。"""
        pf = self.platform()
        sub, a, b = await self.two(pf)
        words = pf.meta(sub)["ats"][a]["prompt"]

        def edit(st):
            for k in ("ats", "now", "hit"):
                st[sub].pop(k, None)
            st[sub]["unsent"] = {"now": words, "later": [words]}
        got = self.spy()
        pf = await self.reboot(pf, crash=True, wake=False, edit=edit)
        with patch.object(session.Chat, "_work", lambda c: asyncio.sleep(0)):   # 还没轮到它
            n = await self.at(pf, self.script(["done", "新的"]))
            await self.until(lambda: n in pf.owed.live)
            await self.wake(pf)
        self.chat(pf, sub).submit("再来一句")
        await self.until(lambda: len(got) == 2 and not self.chat(pf, sub).busy)
        await self.quiet()
        self.assertEqual([j for _, j, _ in got], [n, None])
        self.assertIn("再来一句", got[1][2])
        self.assertFalse(self.ran("A") or self.ran("B"))

    async def test_record_without_speaker_is_not_run(self):
        """记录里缺了按谁的权限跑：同样只记成没做完。"""
        pf = self.platform()
        sub, a, b = await self.two(pf)

        def edit(st):
            for e in st[sub]["ats"].values():
                del e["fence"]
        got = self.spy()
        with patch.object(owed, "SWEEP", .5):
            pf = await self.reboot(pf, edit=edit)
            await self.nothing_runs(pf, a, b)
        self.assertEqual(got, [])

    async def test_ended_in_the_group(self):
        """群里已经有结果的（退回过老版本、那边做完了）：不再做一遍。"""
        pf = self.platform()
        sub, a, b = await self.two(pf)
        await self.down(pf)
        pf.channel.logs.append("w-g", {"type": "mention", "id": a, "state": "done", "text": "老版本做的"})
        pf = await self.up()
        await self.on("B")
        self.touch("go-B")
        await self.until(lambda: self.said(pf)[b][0] == "done")
        self.assertEqual(self.said(pf), {a: ("done", "老版本做的"), b: ("done", "B 的结果")})
        self.assertFalse(self.ran("A"))

    async def test_result_not_yet_in_the_group(self):
        """结果定下了、还没写到群里平台就没了：起来后写上，不重做。"""
        pf = self.platform()
        sub, a, b = await self.two(pf)
        with patch.object(pf.mentions, "_settle", lambda *x: None), patch.object(pf.owed, "drop", lambda *x: None):
            self.touch("go-A")
            await self.on("B")
        pf = await self.reboot(pf)
        self.assertEqual(self.said(pf)[a], ("done", "A 的结果"))
        await self.on("B")
        self.touch("go-B")
        await self.until(lambda: self.said(pf)[b][0] == "done")
        self.assertFalse(self.ran("A"))

    async def test_late_words_get_their_own_turn(self):
        """补充来晚了、单独成一轮的：重启后也按它自己的编号接着做。"""
        pf = self.platform()
        a = await self.at(pf, self.job("A"))
        await self.on("A")
        sub = self.sub(pf)
        c = self.chat(pf, sub)

        async def inject(p, reply_to=None):
            c.queue.put_nowait((p, None, None))           # 这一轮已经收尾，排到后面
            return True
        with patch.object(c, "inject", inject):
            self.assertEqual(await self.at(pf, self.job("L")), a)
        self.touch("go-A")
        await self.on("L")
        await self.until(lambda: len(pf.meta(sub)["ats"]) == 1)
        rid = list(pf.meta(sub)["ats"])[0]
        self.assertNotEqual(rid, a)
        pf = await self.reboot(pf)
        await self.on("L")
        self.touch("go-L")
        await self.until(lambda: self.said(pf)[rid][0] == "done")
        self.assertEqual(self.said(pf), {a: ("done", "A 的结果"), rid: ("done", "L 的结果")})


if __name__ == "__main__":
    unittest.main()
