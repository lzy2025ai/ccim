"""重启后按编号接着做（#1169）：同一个任务对话里 A 在做、B 排着时平台重启，各自交回自己的回答和文件；群里 @ 的两条同理。
真的平台和会话，Claude 换成 fake_claude.py，不联网。「重启」是把一个平台停掉、在同一个主目录里再起一个。"""
import asyncio, os, time, unittest
from unittest.mock import patch

from ccim import agents, jobs, registry, runtime
from ccim.peers import Peers
from tests.test_keep_turns import KeepCase


class ResumeCase(KeepCase):
    ON = ""                                   # 不交给托管进程：重启会打断，靠唤醒接着做

    def setUp(self):
        super().setUp()
        for p in (patch.object(agents, "_sync", lambda a: None), patch.object(jobs, "POLL", .05), patch.object(runtime, "inside", lambda p: False)):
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

    async def reboot(self, pf, crash=False, cut=None):
        """停掉 pf，照 cli 的顺序起一个新的：记下哪些对话被打断，起来后接着盯、一个个唤醒。"""
        cut = [c for c, m in pf.chats().items() if m.get("busy")] if cut is None else cut
        if crash:
            for b in pf.bridges.values():
                for c in b.chats.values():
                    c.b.save = lambda *a, **k: None
            pf.store.write = lambda chats: None
        await pf.shutdown()
        for t in list(pf.background):         # 进程没了，它里面在等的都没了
            t.cancel()
        await asyncio.sleep(0)
        chats = registry.read_state(self.h)["chats"]
        for m in chats.values():
            m.update(busy=False)
        registry.write_state(self.h, chats=chats)
        new = self.platform()
        await new.adopt()
        jobs.recover(new)
        for c in cut:
            await new.resume_cut(c)
        return new

    def log(self, pf, kind, cid="w-g"):
        return [r for r in pf.channel.logs.read(cid) if r.get("type") == kind]

    def answers(self, pf):
        """每件交回主对话的：任务编号 → (状态, 回答, 文件名)。"""
        return {r["work"]: (r["state"], r["text"], [f["name"] for f in r.get("files") or []]) for r in self.log(pf, "report")}

    def made(self, name):
        with open(self.f(name), "w") as f:
            f.write("x")
        return self.f(name)

    def job(self, name, *more):
        """一件活：记下轮到它了，等放行，发一个文件，答完。"""
        return self.script(["touch", self.f("on-" + name)], ["wait", self.f("go-" + name)],
                           ["tool", "send_file", {"path": self.made(name + ".txt")}], *more, ["done", name + " 的结果"])

    async def on(self, name):
        await self.until(lambda: os.path.exists(self.f("on-" + name)))
        os.remove(self.f("on-" + name))


class JobsTests(ResumeCase):
    async def two(self, pf):
        """A 在做、B 排着。返回 (任务对话, A 的编号, B 的编号)。"""
        cid, _ = jobs.dispatch(pf, "w-g", self.job("A"), title="A", agent=self.dev)
        await self.on("A")
        jobs.dispatch(pf, "w-g", self.job("B"), title="A", agent=self.dev, again=cid)
        a, b = [r["id"] for r in self.log(pf, "work")]
        return cid, a, b

    async def test_each_hands_back_its_own(self):
        pf = self.platform()
        cid, a, b = await self.two(pf)
        new = await self.reboot(pf)
        await self.on("A")                    # 先接着做被打断的 A
        self.assertFalse(os.path.exists(self.f("on-B")))
        self.touch("go-A")
        await self.on("B")                    # 排着的 B 真的去做了
        self.touch("go-B")
        await self.until(lambda: len(self.answers(new)) == 2)
        self.assertEqual(self.answers(new), {a: ("done", "A 的结果", ["A.txt"]), b: ("done", "B 的结果", ["B.txt"])})
        self.assertEqual({r["id"]: r["state"] for r in self.log(new, "work")}, {a: "done", b: "done"})
        self.assertNotIn("jobs", new.meta("w-g"))

    async def finish(self, pf, a, b):
        """放行 A、B，看各自交回的是不是自己的。"""
        self.touch("go-A")
        await self.on("B")
        self.touch("go-B")
        await self.until(lambda: len(self.answers(pf)) == 2)
        self.assertEqual(self.answers(pf), {a: ("done", "A 的结果", ["A.txt"]), b: ("done", "B 的结果", ["B.txt"])})

    async def test_twice_in_a_row(self):
        pf = self.platform()
        cid, a, b = await self.two(pf)
        for _ in range(2):
            pf = await self.reboot(pf)
            await self.on("A")
        jin = pf.meta(cid)["jobs_in"]
        self.assertEqual((len(jin[a]["turns"]), jin[b]["turns"]), (3, []))
        await self.finish(pf, a, b)
        self.assertNotIn("prompt", pf.meta(cid)["jobs_in"][a])           # 做完了，原话不再留着

    async def test_restart_while_b_works(self):
        """A 做完、B 做到一半时重启：A 不再做一遍，B 接着做；A 的文件不算到 B 头上。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)
        self.touch("go-A")
        await self.on("B")
        await self.until(lambda: a in self.answers(pf))
        pf = await self.reboot(pf)
        await self.on("B")
        self.assertFalse(os.path.exists(self.f("on-A")))
        self.touch("go-B")
        await self.until(lambda: len(self.answers(pf)) == 2)
        self.assertEqual(self.answers(pf), {a: ("done", "A 的结果", ["A.txt"]), b: ("done", "B 的结果", ["B.txt"])})

    async def test_platform_gone(self):
        """平台突然没了，来不及交代：照样按编号接着做。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)
        pf = await self.reboot(pf, crash=True)
        await self.on("A")
        await self.finish(pf, a, b)

    async def test_not_on_the_list(self):
        """直接停掉重启，没记下哪些对话被打断：过一会儿自己找出来接着做。"""
        pf = self.platform()
        with patch.object(jobs, "SWEEP", .3):
            cid, a, b = await self.two(pf)
            pf = await self.reboot(pf, cut=[])
            await self.on("A")
            await self.finish(pf, a, b)

    async def test_gone_and_not_on_the_list(self):
        """做到一半平台突然没了：那件记成没做完，不反复接着做；排着的照样去做。"""
        pf = self.platform()
        with patch.object(jobs, "SWEEP", .3):
            cid, a, b = await self.two(pf)
            pf = await self.reboot(pf, crash=True, cut=[])
            await self.on("B")
            self.assertFalse(os.path.exists(self.f("on-A")))
            self.touch("go-B")
            await self.until(lambda: len(self.answers(pf)) == 2)
            self.assertEqual(self.answers(pf), {a: ("lost", jobs.LOST, []), b: ("done", "B 的结果", ["B.txt"])})

    async def test_shut_down_by_user(self):
        """用户自己关停的：当场算停下了，下次开起来不替他接着做。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)
        registry.write_state(self.h, quit=True)
        pf = await self.reboot(pf, cut=[])
        await self.until(lambda: len(self.answers(pf)) == 2)
        self.assertEqual({k: v[0] for k, v in self.answers(pf).items()}, {a: "stopped", b: "stopped"})
        self.assertFalse(os.path.exists(self.f("on-A")))

    async def test_stopped_stays_stopped(self):
        """用户点了停止的几件：重启后不再做，也不冒领别人的回答。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)
        await pf.stop_chat(cid)
        await self.until(lambda: len(self.answers(pf)) == 2)
        self.assertEqual({k: v[0] for k, v in self.answers(pf).items()}, {a: "stopped", b: "stopped"})
        pf = await self.reboot(pf)
        self.assertEqual(pf._left(cid), [])

    async def test_user_talks_between(self):
        """被打断的是用户自己在任务对话里说的那一轮：它接着做，排着的任务另开一轮，结果不混。"""
        pf = self.platform()
        cid, _ = jobs.dispatch(pf, "w-g", self.script(["done", "先做完了"]), title="A", agent=self.dev)
        await self.until(lambda: self.answers(pf))
        await pf.send(cid, self.job("U"))
        await self.on("U")
        jobs.dispatch(pf, "w-g", self.job("B"), title="A", agent=self.dev, again=cid)
        b = self.log(pf, "work")[1]["id"]
        pf = await self.reboot(pf)
        await self.on("B")
        self.touch("go-B")
        await self.until(lambda: b in self.answers(pf))
        self.assertEqual(self.answers(pf)[b], ("done", "B 的结果", ["B.txt"]))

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
        c = pf._bridge(cid).chats[cid]
        c.turn.flight["x"] = ("跑测试", time.monotonic())
        self.assertTrue(await c.skip())
        await self.on("B")
        self.touch("go-B")
        await self.until(lambda: len(self.answers(pf)) == 2)
        got = self.answers(pf)
        self.assertTrue(got[a][1].startswith("收到：刚才「跑测试」这一步"))
        self.assertEqual((got[a][0], got[b]), ("done", ("done", "B 的结果", ["B.txt"])))
        self.assertEqual(len(pf.meta(cid)["jobs_in"][a]["turns"]), 2)

    # ----- 额度用完 -----

    def limited(self, name):
        return self.job(name).replace('[["touch"', '[["limit", "%s"], ["touch"' % self.f("fresh"))

    async def both_wait(self, pf):
        cid, _ = jobs.dispatch(pf, "w-g", self.limited("A"), title="A", agent=self.dev)
        jobs.dispatch(pf, "w-g", self.limited("B"), title="A", agent=self.dev, again=cid)
        c = pf._bridge(cid).chats[cid]
        await self.until(lambda: len(c.parked) == 2 and not c.busy)
        return cid, *[r["id"] for r in self.log(pf, "work")]

    async def test_limit_each_goes_on(self):
        """两件都停在额度上：刷新后各开一轮，各自交回。"""
        pf = self.platform()
        cid, a, b = await self.both_wait(pf)
        self.assertTrue(pf.meta(cid)["limit"]["until"])
        self.touch("fresh")
        self.assertTrue(pf._wake_one(cid))
        await self.on("A")
        await self.finish(pf, a, b)

    async def test_limit_then_restart(self):
        """等额度刷新时重启：照旧等着，刷新后各自接着做。"""
        pf = self.platform()
        cid, a, b = await self.both_wait(pf)
        pf = await self.reboot(pf)
        self.assertEqual(len(pf._bridge(cid).chats[cid].parked), 2)
        self.assertFalse(jobs.state(pf, a, cid)["done"])
        self.touch("fresh")
        self.assertTrue(pf._wake_one(cid))
        await self.on("A")
        await self.finish(pf, a, b)

    async def test_limit_then_other_job_done(self):
        """A 停在额度上，后面的 B 做完了：B 的结果不算 A 的，A 自己接着做。"""
        pf = self.platform()
        cid, _ = jobs.dispatch(pf, "w-g", self.limited("A"), title="A", agent=self.dev)
        c = pf._bridge(cid).chats[cid]
        await self.until(lambda: len(c.parked) == 1 and not c.busy)
        self.touch("fresh")
        jobs.dispatch(pf, "w-g", self.job("B"), title="A", agent=self.dev, again=cid)
        a, b = [r["id"] for r in self.log(pf, "work")]
        await self.on("B")
        self.touch("go-B")
        await self.on("A")
        self.touch("go-A")
        await self.until(lambda: len(self.answers(pf)) == 2)
        self.assertEqual(self.answers(pf), {a: ("done", "A 的结果", ["A.txt"]), b: ("done", "B 的结果", ["B.txt"])})

    async def test_limit_user_goes_on(self):
        """人在等的时候自己接着聊、做完了：算替那件做完，和以前一样。"""
        pf = self.platform()
        cid, _ = jobs.dispatch(pf, "w-g", self.limited("A"), title="A", agent=self.dev)
        c = pf._bridge(cid).chats[cid]
        await self.until(lambda: len(c.parked) == 1 and not c.busy)
        await pf.send(cid, self.script(["done", "我接着做完了"]))
        await self.until(lambda: self.answers(pf))
        self.assertEqual(list(self.answers(pf).values()), [("done", "我接着做完了", [])])
        self.assertEqual(c.parked, [])

    # ----- 记录 -----

    async def test_unfinished_kept(self):
        """做完的只留最近几件，没做完的再多也留着。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)
        with patch.object(jobs, "KEEP_IN", 3):
            more = [jobs.dispatch(pf, "w-g", self.script(["done", str(i)]), title="A", agent=self.dev, again=cid) for i in range(6)]
            ids = [r["id"] for r in self.log(pf, "work")]
            self.assertEqual(list(pf.meta(cid)["jobs_in"]), ids)
            self.touch("go-A")
            await self.on("B")
            self.touch("go-B")
            await self.until(lambda: len(self.answers(pf)) == 2 + len(more))
            jobs.dispatch(pf, "w-g", self.job("C"), title="A", agent=self.dev, again=cid)
            self.assertEqual(len(pf.meta(cid)["jobs_in"]), 3)
        self.assertEqual([self.answers(pf)[w][1] for w in ids], ["A 的结果", "B 的结果", *map(str, range(6))])

    async def test_old_records(self):
        """升级前留下的记录（只有开始时间）：先交代的接着做，后面的照记录里的原话去做。"""
        pf = self.platform()
        cid, a, b = await self.two(pf)
        cut = [c for c, m in pf.chats().items() if m.get("busy")]
        pf.store.write = lambda chats: None
        st = registry.read_state(self.h)["chats"]
        st[cid]["jobs_in"] = {w: {"start": j["start"]} for w, j in st[cid]["jobs_in"].items()}
        registry.write_state(self.h, chats=st)
        pf = await self.reboot(pf, cut=cut)
        await self.on("A")
        await self.finish(pf, a, b)


class GroupTests(ResumeCase):
    async def at(self, pf, text):
        return (await pf.mentions.send("w-g", text, [self.dev]))["rids"][0]

    def said(self, pf):
        return {r["id"]: (r.get("state"), r.get("text")) for r in self.log(pf, "mention")}

    async def test_each_answers_its_own(self):
        pf = self.platform()
        a = await self.at(pf, self.job("A"))
        await self.on("A")
        b = await self.at(pf, "/queue " + self.job("B"))
        await self.until(lambda: pf.chats()[pf.mentions.sub("w-g", self.dev)].get("busy"))
        await asyncio.sleep(.1)
        new = await self.reboot(pf)
        await self.on("A")
        self.touch("go-A")
        await self.on("B")
        self.touch("go-B")
        await self.until(lambda: self.said(new)[b][0] == "done")
        self.assertEqual(self.said(new), {a: ("done", "A 的结果"), b: ("done", "B 的结果")})

    async def queued(self, pf):
        a = await self.at(pf, self.job("A"))
        await self.on("A")
        b = await self.at(pf, "/queue " + self.job("B"))
        sub = pf.mentions.sub("w-g", self.dev)
        await self.until(lambda: len(pf.meta(sub).get("ats") or {}) == 2)
        return sub, a, b

    async def finish(self, pf, a, b):
        self.touch("go-A")
        await self.on("B")
        self.touch("go-B")
        await self.until(lambda: self.said(pf)[b][0] == "done")
        self.assertEqual(self.said(pf), {a: ("done", "A 的结果"), b: ("done", "B 的结果")})
        self.assertEqual(pf.meta(pf.mentions.sub("w-g", self.dev))["ats"], {})

    async def test_what_the_group_shows(self):
        """重启后：A 是干活中、留着之前的步骤；B 还在排队，不带 A 的步骤。"""
        pf = self.platform()
        sub, a, b = await self.queued(pf)
        pf._bridge(sub).chats[sub].turn.steps.append("读文件")
        pf = await self.reboot(pf)
        rows = {r["id"]: r for r in self.log(pf, "mention")}
        self.assertEqual((rows[a]["state"], rows[a]["steps"]), ("queued", ["读文件"]))
        self.assertEqual((rows[b]["state"], rows[b].get("steps")), ("queued", None))
        await self.on("A")
        await self.finish(pf, a, b)

    async def test_own_words_do_not_take_over(self):
        """断的是用户在成员对话里直接说的那一轮：不去改群里早就停下的那条。"""
        pf = self.platform()
        a = await self.at(pf, self.job("A"))
        await self.on("A")
        await pf.mentions.stop(a)
        await self.until(lambda: self.said(pf)[a][0] == "stopped")
        sub = pf.mentions.sub("w-g", self.dev)
        await pf.send(sub, self.job("U"))
        await self.on("U")
        pf = await self.reboot(pf)
        self.assertEqual(self.said(pf)[a][0], "stopped")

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

    async def test_speaker_kept(self):
        """多人群聊：接着做、排着的都还按当时 @ 它的人的权限跑。"""
        from ccim import session
        pf = self.platform()
        sub, a, b = await self.queued(pf)
        for rid, fence in ((a, ""), (b, None)):
            e = pf.meta(sub)["ats"][rid]
            pf.store.write({**pf.chats(), sub: {**pf.chats()[sub], "ats": {**pf.chats()[sub]["ats"], rid: {**e, "fence": fence}}}})
        got = []
        with patch.object(session.Chat, "submit", lambda c, p, *x, **k: got.append(p)):
            await self.reboot(pf)
        self.assertEqual([(p.job, p.fence) for p in got], [(a, ""), (b, None)])

    async def test_old_records(self):
        """升级前留下的：没有按编号记，从群里的记录找，先 @ 的接着做，后面的照原话去做。"""
        pf = self.platform()
        sub, a, b = await self.queued(pf)
        cut = [sub]
        pf.store.write = lambda chats: None
        st = registry.read_state(self.h)["chats"]
        del st[sub]["ats"]
        registry.write_state(self.h, chats=st)
        with patch.object(pf.channel.logs, "append", lambda cid, rec: dict(rec, at=0)):
            pf = await self.reboot(pf, cut=cut)
        await self.on("A")
        self.touch("go-A")
        await self.on("B")
        self.touch("go-B")
        await self.until(lambda: self.said(pf)[b][0] == "done")
        self.assertEqual(self.said(pf), {a: ("done", "A 的结果"), b: ("done", "B 的结果")})

    async def test_stop_one_that_waits(self):
        """A 停在额度上、B 在做，停掉 A：不打断 B。"""
        pf = self.platform()
        sub = pf.mentions.sub("w-g", self.dev)
        a = await self.at(pf, self.script(["limit", self.f("fresh")], ["done", "A 的结果"]))
        await self.until(lambda: sub in pf.chats() and pf.chats()[sub].get("limit"))
        b = await self.at(pf, "/queue " + self.job("B"))
        await self.on("B")
        await pf.mentions.stop(a)
        self.touch("go-B")
        await self.until(lambda: self.said(pf)[b][0] == "done")
        self.assertEqual(self.said(pf), {a: ("stopped", ""), b: ("done", "B 的结果")})

    async def test_late_words_get_their_own_turn(self):
        """补充来晚了、单独成一轮的：重启后也按它自己的编号接着做。"""
        from ccim import session
        pf = self.platform()
        a = await self.at(pf, self.job("A"))
        await self.on("A")
        sub = pf.mentions.sub("w-g", self.dev)
        c = pf._bridge(sub).chats[sub]
        late = self.job("L")

        async def inject(p, reply_to=None):
            c.queue.put_nowait((p, None, None))           # 这一轮已经收尾，排到后面
            return True
        with patch.object(c, "inject", inject):
            self.assertEqual(await self.at(pf, late), a)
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
