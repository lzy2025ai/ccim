"""多人群聊里没做完、另开一轮接着做时，新的一轮沿用原来说话人的权限（#1186）。
真的平台和会话，Claude 换成 fake_claude.py。看的是那段话实际交给了按哪种权限建的会话，不是字段有没有带过去。"""
import asyncio, os, time, unittest
from unittest.mock import patch

from ccim import acp, codex, dsh, keep, limits, people, registry, runtime, session
from ccim.peers import OWNER
from tests.test_keep_turns import KeepCase

OPEN, SHUT = "不圈", "圈在工作目录"


class SpeakerCase(KeepCase):
    ON = ""
    CREATOR = None                            # 谁建的群：None 是电脑主人

    def setUp(self):
        super().setUp()
        self.seen = seen = []                 # [(话, 建会话时的权限)]

        class Client(session.ClaudeSDKClient):
            async def query(self, prompt, *a, **kw):
                o = self.options
                shut = bool(o.sandbox and o.settings and '"deny"' in o.settings)
                assert shut == bool(o.sandbox or o.settings)
                seen.append((prompt, SHUT if shut else OPEN))
                await super().query(prompt, *a, **kw)
        for p in (patch.object(session, "ClaudeSDKClient", Client), patch.object(people, "owner_name", lambda: "主人"),
                  patch.object(session, "INJECT_GRACE", 0.5), patch.dict(os.environ, {"CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK": "1"})):
            p.start()
            self.addCleanup(p.stop)
        self.meta(account=self.CREATOR, people=[{"id": x, "by": OWNER, "at": 1, "state": "in"} for x in ("a1", "a2", OWNER) if x != (self.CREATOR or OWNER)])

    def platform(self):
        pf = super().platform()
        self.addAsyncCleanup(self.off, pf)    # 中途没过的也要停掉，不留进程
        return pf

    async def off(self, pf):
        await pf.shutdown()
        for b in pf.bridges.values():
            for c in b.chats.values():
                c.worker and c.worker.cancel()

    def meta(self, **kw):
        chats = registry.read_state(self.h)["chats"]
        chats["c-1"].update(kw)
        registry.write_state(self.h, chats=chats)

    def leave(self, pf, who):
        people._write(pf, "c-1", [p for p in people.people(pf, "c-1") if p["id"] != who])

    async def say(self, pf, who, *steps, **kw):
        await pf.send("c-1", self.script(*steps), who=who, call=True, **kw)

    async def sent(self, n):
        await self.until(lambda: len(self.seen) >= n)
        return self.seen[n - 1]

    async def quiet(self, pf):
        """手头的都做完了，也没有再开新的。"""
        await self.until(lambda: not self.chat(pf).busy and self.chat(pf).queue.empty())
        await asyncio.sleep(0.3)
        self.assertFalse(self.chat(pf).busy)

    def notes(self, pf):
        return [r["text"] for r in self.rows(pf, "note")]

    async def cut(self, pf, crash=False):
        """重启：正在做的那一轮记成被打断的（和负责重启的进程一样）。crash：平台直接没了，状态停在没了的那一刻。"""
        busy = runtime._wait_idle(self.h, 0)
        was = registry.read_state(self.h)["chats"]
        new, taken = await self.restart(pf, crash=crash, between=(lambda: registry.write_state(self.h, chats=was)) if crash else None)
        # 新进程起来时（cli._serve）：上次的「在干活」清掉
        chats = registry.read_state(self.h)["chats"]
        for c in chats.values():
            c.update(busy=False, asked=None, since=None, steps=[])
            c.pop("kept", None)
        registry.write_state(self.h, chats=chats)
        self.assertEqual(busy, ["c-1"])
        return new


WHO = (("a1", SHUT), (OWNER, OPEN))


class SkipTests(SpeakerCase):
    async def stuck(self, pf, who):
        await self.say(pf, who, ["bash", "echo"], ["wait", self.f("never")], ["done", "好了"])
        await self.until(lambda: len(self.steps(pf)) == 1)
        self.chat(pf).turn.flight["x"] = ("跑测试", time.monotonic())

    async def test_next_turn_keeps_speaker(self):
        """结束这一步：接着做的那一轮，还按原来说话的人。"""
        for who, want in WHO:
            with self.subTest(who):
                pf, n = self.platform(), len(self.seen)
                await self.stuck(pf, who)
                self.assertEqual(self.seen[n][1], want)
                self.assertTrue(await pf.skip_step("c-1"))
                text, got = await self.sent(n + 2)
                self.assertIn("被用户结束了", text)
                self.assertEqual(got, want)
                await self.quiet(pf)
                await pf.shutdown()

    async def test_resumed_then_skipped(self):
        """重启后接着做的那一轮卡住了，再结束这一步：说话的人一路带着。"""
        for who, want in WHO:
            with self.subTest(who):
                pf, n = self.platform(), len(self.seen)
                await self.stuck(pf, who)
                new = await self.cut(pf)
                text = self.script(["bash", "echo"], ["wait", self.f("never")], ["done", "好了"])
                with patch.object(runtime, "RESUME", text), patch.object(runtime, "LAST_ONLY", ""):
                    self.assertTrue(await new.resume_cut("c-1"))
                await self.until(lambda: len(self.steps(new)) == 1 and self.chat(new).turn)
                self.chat(new).turn.flight["x"] = ("跑测试", time.monotonic())
                self.assertTrue(await new.skip_step("c-1"))
                text, got = await self.sent(n + 3)
                self.assertIn("被用户结束了", text)
                self.assertEqual([x[1] for x in self.seen[n:]], [want] * 3)
                await self.quiet(new)
                await new.shutdown()

    async def test_gone_means_stop(self):
        """说话的人已经不在群里了：只结束，不接着做，说一声。"""
        pf = self.platform()
        await self.stuck(pf, "a1")
        self.leave(pf, "a1")
        self.assertTrue(await pf.skip_step("c-1"))
        await self.quiet(pf)
        self.assertEqual(len(self.seen), 1)
        self.assertTrue(any("再说一次" in x for x in self.notes(pf)), self.notes(pf))
        await pf.shutdown()


class RestartTests(SpeakerCase):
    async def doing(self, pf, who):
        await self.say(pf, who, ["bash", "echo"], ["wait", self.f("never")], ["done", "好了"])
        await self.until(lambda: len(self.steps(pf)) == 1)

    async def test_resumes_as_speaker(self):
        """重启后接着做：还按原来说话的人。连着两次重启也一样。"""
        for who, want in WHO:
            with self.subTest(who):
                pf, n = self.platform(), len(self.seen)
                await self.doing(pf, who)
                pf = await self.cut(pf)
                text = runtime.RESUME + self.script(["bash", "echo"], ["wait", self.f("never")], ["done", "好了"])
                with patch.object(runtime, "RESUME", text), patch.object(runtime, "LAST_ONLY", ""):
                    self.assertTrue(await pf.resume_cut("c-1"))
                    self.assertEqual((await self.sent(n + 2))[1], want)
                    await self.until(lambda: len(self.steps(pf)) == 1)
                pf = await self.cut(pf)
                self.assertTrue(await pf.resume_cut("c-1"))
                text, got = await self.sent(n + 3)
                self.assertIn(runtime.RESUME, text)
                self.assertEqual(got, want)
                await self.quiet(pf)
                await pf.shutdown()

    async def test_written_when_turn_starts(self):
        """平台直接没了、来不及交代：开始时就记下了，照样知道是谁说的。"""
        for who, want in WHO:
            with self.subTest(who):
                pf, n = self.platform(), len(self.seen)
                await self.doing(pf, who)
                new = await self.cut(pf, crash=True)
                self.assertTrue(await new.resume_cut("c-1"))
                self.assertEqual((await self.sent(n + 2))[1], want)
                await self.quiet(new)
                await new.shutdown()

    async def test_waiting_words_keep_their_speaker(self):
        """后面还排着别人的话（/queue 排的、权限不一样没补进去的）：各开一轮，各按各的。"""
        pf = self.platform()
        await self.doing(pf, "a1")
        await pf.send("c-1", "/queue 主人排的", who=OWNER, call=True)
        await pf.send("c-1", "/queue 访客又排的", who="a1", call=True)
        await pf.send("c-1", "/queue 访客再补一句", who="a1", call=True)
        new = await self.cut(pf)
        self.assertTrue(await new.resume_cut("c-1"))
        await self.sent(4)
        await self.quiet(new)
        got = self.seen[1:]
        self.assertEqual([x[1] for x in got], [SHUT, OPEN, SHUT])
        self.assertEqual(got[0][0], f"{runtime.RESUME}\n\n{runtime.LAST_ONLY}")
        self.assertIn("主人排的", got[1][0])
        self.assertNotIn("访客又排的", got[1][0])
        self.assertIn("访客又排的", got[2][0])
        self.assertIn("访客再补一句", got[2][0])
        self.assertFalse(new.meta("c-1").get("unsent"))
        await new.shutdown()

    async def test_words_not_given_yet(self):
        """话还没交给 Agent 就重启：带着原话重新开始，按说话的人。"""
        async def never(chat, kept=None):
            await asyncio.sleep(60)
        for who, want in WHO:
            with self.subTest(who):
                n = len(self.seen)
                with patch.object(session.Chat, "_connect", never):
                    pf = self.platform()
                    await pf.send("c-1", "查一下这个报错", who=who, call=True)
                    await self.until(lambda: self.chat(pf).turn)
                    new = await self.cut(pf)
                self.assertTrue(await new.resume_cut("c-1"))
                text, got = await self.sent(n + 1)
                self.assertIn("查一下这个报错", text)
                self.assertEqual(got, want)
                await self.quiet(new)
                await new.shutdown()

    async def test_gone_is_not_resumed(self):
        """说话的人已经被移出群：他的不接着做，说一声；别人排着的照做。"""
        pf = self.platform()
        await self.doing(pf, "a1")
        await pf.send("c-1", "/queue 主人排的", who=OWNER, call=True)
        new = await self.cut(pf)
        self.leave(new, "a1")
        self.assertTrue(await new.resume_cut("c-1"))
        text, got = await self.sent(2)
        await self.quiet(new)
        self.assertEqual((len(self.seen), got), (2, OPEN))
        self.assertIn("主人排的", text)
        self.assertNotIn(runtime.RESUME, text)
        self.assertTrue(any("再说一次" in x for x in self.notes(new)))
        await new.shutdown()

    async def test_only_gone(self):
        pf = self.platform()
        await self.doing(pf, "a1")
        new = await self.cut(pf)
        self.leave(new, "a1")
        self.assertFalse(await new.resume_cut("c-1"))
        await self.quiet(new)
        self.assertEqual(len(self.seen), 1)
        self.assertEqual(sum("再说一次" in x for x in self.notes(new)), 1)
        self.assertFalse(new.meta("c-1").get("turn_by"))
        await new.shutdown()

    async def test_relation_changed(self):
        """人还在，和这个群的关系变了（记的权限和现在算出来的不一样）：不接着做。"""
        pf = self.platform()
        await self.doing(pf, "a1")
        new = await self.cut(pf)
        chats = new.chats()
        chats["c-1"]["turn_by"]["fence"] = None
        new.store.write(chats)
        self.assertFalse(await new.resume_cut("c-1"))
        self.assertEqual(len(self.seen), 1)
        await new.shutdown()

    async def test_unknown_speaker(self):
        """升级前留下的，没记是谁说的：不接着做，请人再说一次。人都走了、只剩记录里有别人说过话，也算分不清。"""
        for left in (False, True):
            with self.subTest(left):
                pf, n = self.platform(), len(self.seen)
                await self.doing(pf, OWNER)
                new = await self.cut(pf)
                chats = new.chats()
                chats["c-1"].pop("turn_by")
                chats["c-1"]["unsent"] = {"now": None, "later": ["老版本记的"]}
                new.store.write(chats)
                if left:
                    for x in ("a1", "a2"):
                        self.leave(new, x)
                m = len(self.notes(new))
                self.assertFalse(await new.resume_cut("c-1"))
                await self.quiet(new)
                self.assertEqual(len(self.seen), n + 1)
                self.assertTrue(any("再说一次" in x for x in self.notes(new)[m:]))
                self.assertFalse(new.meta("c-1").get("unsent"))
                await new.shutdown()

    async def test_platform_own_turn(self):
        """平台自己交给它的一轮（派出去的活交回来之类，不是谁说的）：照旧接着做，按对话本来的权限。"""
        pf = self.platform()
        self.chat(pf).submit(session.Task(self.script(["bash", "echo"], ["wait", self.f("never")])))
        await self.until(lambda: len(self.steps(pf)) == 1)
        new = await self.cut(pf)
        self.assertTrue(await new.resume_cut("c-1"))
        self.assertEqual((await self.sent(2))[1], OPEN)
        await self.quiet(new)
        await new.shutdown()


class AloneTests(SpeakerCase):
    """没拉过人的对话：和以前一样，包括升级前留下的。"""

    def setUp(self):
        super().setUp()
        self.meta(people=[])

    async def test_as_before(self):
        for old in (False, True):
            with self.subTest(old):
                pf, n = self.platform(), len(self.seen)
                await pf.send("c-1", self.script(["bash", "echo"], ["wait", self.f("never")]))
                await self.until(lambda: len(self.steps(pf)) == 1)
                self.chat(pf).submit("后面排的")
                new = await self.cut(pf)
                self.assertEqual(new.meta("c-1")["unsent"], {"now": None, "later": ["后面排的"]})
                if old:
                    chats = new.chats()
                    chats["c-1"].pop("turn_by")
                    new.store.write(chats)
                self.assertTrue(await new.resume_cut("c-1"))
                text, got = await self.sent(n + 2)
                self.assertEqual(text, f"{runtime.RESUME}\n\n{runtime.LATER}\n\n后面排的")
                self.assertEqual(got, OPEN)
                await self.quiet(new)
                await new.shutdown()


class LimitTests(SpeakerCase):
    async def limited(self, pf, who):
        await self.say(pf, who, ["limit", self.f("fresh")], ["done", "好了"])
        await self.until(lambda: pf.meta("c-1").get("limit") and not self.chat(pf).busy)

    def wake(self, pf):
        self.touch("fresh")
        return pf.wake_limited(0, now=pf.meta("c-1")["limit"]["until"] + limits.MARGIN + 1)

    async def test_wakes_as_speaker(self):
        """额度刷新后接着做，中间重启过也一样。"""
        for who, want in WHO:
            for again in (False, True):
                with self.subTest(who=who, again=again):
                    pf, n = self.platform(), len(self.seen)
                    await self.limited(pf, who)
                    if again:
                        pf, _ = await self.restart(pf)
                    self.assertTrue(self.wake(pf))
                    text, got = await self.sent(n + 2)
                    self.assertEqual(text, f"{limits.RESUME}\n\n{runtime.LAST_ONLY}")
                    self.assertEqual(got, want)
                    await self.quiet(pf)
                    await pf.shutdown()
                    os.unlink(self.f("fresh"))

    async def test_gone_or_unknown(self):
        for case in ("gone", "unknown"):
            with self.subTest(case):
                self.meta(people=[{"id": "a1", "by": OWNER, "at": 1, "state": "in"}])
                pf, n = self.platform(), len(self.seen)
                await self.limited(pf, "a1")
                if case == "gone":
                    self.leave(pf, "a1")
                else:
                    chats = pf.chats()
                    chats["c-1"]["limit"].pop("by")
                    pf.store.write(chats)
                m = len(self.notes(pf))
                self.assertFalse(self.wake(pf))
                await self.quiet(pf)
                self.assertEqual(len(self.seen), n + 1)
                self.assertTrue(any("再说一次" in x for x in self.notes(pf)[m:]))
                self.assertFalse(pf.meta("c-1").get("limit"))
                await pf.shutdown()
                os.unlink(self.f("fresh"))


class LateTests(SpeakerCase):
    async def test_late_followup(self):
        """补充来晚了、Agent 没接着处理，单独排成一轮：按补充的人。平台自己补的一句，按这一轮的人。"""
        for who, want in WHO:
            with self.subTest(who):
                pf, n = self.platform(), len(self.seen)
                await self.say(pf, who, ["bash", "echo"], ["wait", self.f("go")], ["done", "好了"])
                await self.until(lambda: len(self.steps(pf)) == 1)
                c = self.chat(pf)
                await self.until(lambda: not c.turn.flight)   # 工具结果到了会清掉没看到的补充，等它过去
                c.turn.unseen.append((session.WRONG_SEND_HINT, None))
                c.turn.unseen.append((session.Speaker("补一句", c.as_fence, who), None))
                self.touch("go")
                await self.sent(n + 3)
                await self.quiet(pf)
                self.assertEqual({x[1] for x in self.seen[n:]}, {want})
                await pf.shutdown()
                os.unlink(self.f("go"))

    async def test_own_turn_then_skip(self):
        """后台任务做完、会话自己开的一轮卡住了，结束这一步：还按叫它做的那个人。"""
        for who, want in WHO:
            with self.subTest(who):
                pf, n = self.platform(), len(self.seen)
                await self.say(pf, who, ["bg", "跑测试"], ["done", "在后台跑着"])
                await self.until(lambda: self.seen[n:] and not self.chat(pf).busy)
                c = self.chat(pf)
                await session.ClaudeSDKClient.__mro__[1].query(c.client, self.script(["bash", "echo"], ["wait", self.f("never")]))
                await self.until(lambda: len(self.steps(pf)) == 1 and c.turn)
                c.turn.flight["x"] = ("看结果", time.monotonic())
                self.assertTrue(await pf.skip_step("c-1"))
                text, got = await self.sent(n + 2)
                self.assertIn("被用户结束了", text)
                self.assertEqual(got, want)
                await self.quiet(pf)
                await pf.shutdown()


class MemberTests(SpeakerCase):
    async def test_own_turn_of_member(self):
        """群成员的会话自己开的一轮：登记到群里的那一轮也带着说话人。"""
        pf = self.platform()
        chats = pf.chats()
        chats["m-c-1-x"] = {"type": "p2p", "temp": {"base": "claude", "dir": self.work}, "mention_of": "c-1", "agent": None}
        pf.store.write(chats)
        c = pf._bridge("m-c-1-x").chat("m-c-1-x", "p2p")
        fence = people.fence_for(pf, "c-1", "a1")
        task = session.Task(self.script(["bg", "跑测试"], ["done", "在后台跑着"]))
        task.fence, task.who = fence, "a1"
        c.submit(task)
        await task.future
        got = session.Task("")
        pf.mentions.awake = lambda sub: got
        await self.until(lambda: not c.busy)
        await session.ClaudeSDKClient.__mro__[1].query(c.client, self.script(["bash", "echo"], ["wait", self.f("never")]))
        await self.until(lambda: c.turn and c.turn.steps)
        self.assertEqual((got.fence, got.who), (fence, "a1"))
        c.turn.flight["x"] = ("看结果", time.monotonic())
        self.assertTrue(await c.skip())
        self.assertEqual((await self.sent(2))[1], SHUT)
        await pf.shutdown()


class GuestGroupTests(SpeakerCase):
    """访客建的群，主人被拉进来：建群的人按对话本来的权限（圈在他的文件夹），主人说的不圈。两种都不能记混。"""
    CREATOR = "a1"

    async def test_each_as_before(self):
        for who, want in (("a1", SHUT), (OWNER, OPEN), ("a2", SHUT)):
            with self.subTest(who):
                pf, n = self.platform(), len(self.seen)
                await self.say(pf, who, ["bash", "echo"], ["wait", self.f("never")], ["done", "好了"])
                await self.until(lambda: len(self.steps(pf)) == 1)
                self.assertEqual(self.seen[n][1], want)
                by = pf.meta("c-1")["turn_by"]
                self.assertEqual(by, {"fence": people.fence_for(pf, "c-1", who), "who": who})
                new = await self.cut(pf)
                self.assertTrue(await new.resume_cut("c-1"))
                self.assertEqual((await self.sent(n + 2))[1], want)
                self.assertEqual(self.chat(new).as_fence, by["fence"])
                await self.quiet(new)
                await new.shutdown()


class KeptTests(SpeakerCase):
    """会话交给托管进程、重启不断的（#1151）：排着的话接回来时还按说话的人。"""
    ON = "all"

    async def test_queue_keeps_speaker(self):
        pf = self.platform()
        await self.say(pf, OWNER, ["wait", self.f("a")], ["bash", "echo"], ["done", "好了"])
        await self.until(lambda: self.chat(pf).kept_on)
        await pf.send("c-1", "/queue 主人排的", who=OWNER, call=True)
        new, taken = await self.restart(pf, between=lambda: self.touch("a"))
        self.assertEqual(taken, {"c-1"})
        text, got = await self.sent(2)
        self.assertIn("主人排的", text)
        self.assertEqual((got, self.chat(new).as_fence, self.chat(new).as_who), (OPEN, "", OWNER))
        await self.quiet(new)
        await new.shutdown()

    async def test_lost_keeper(self):
        """托管进程没接上：唤醒它接着做，还按说话的人。"""
        pf = self.platform()
        await self.say(pf, OWNER, ["wait", self.f("never")], ["done", "好了"])
        await self.until(lambda: self.chat(pf).kept_on)
        was = registry.read_state(self.h)["chats"]
        for c in keep.found(self.h):
            await keep.drop(c)
        new, _ = await self.restart(pf, crash=True, between=lambda: registry.write_state(self.h, chats=was))
        await self.until(lambda: not keep.found(self.h))
        self.assertTrue(await new.resume_cut("c-1"))
        self.assertEqual((await self.sent(2))[1], OPEN)
        self.assertEqual(self.chat(new).as_who, OWNER)
        await self.quiet(new)
        await new.shutdown()


class KeptGuestGroupTests(KeptTests):
    """访客建的群里主人说的：排着的接回来时不能变成按访客的。"""
    CREATOR = "a1"


class OtherBaseTests(SpeakerCase):
    """别的底座共用同一套排队和接着做：新的一轮算在谁头上，由同一处定。"""

    async def test_codex_acp_dsh(self):
        for cls, base in ((codex.CodexChat, "codex"), (acp.AcpChat, "kimi"), (dsh.DshChat, "dsh")):
            for who, want in WHO:
                with self.subTest(base=base, who=who):
                    got, hold = [], asyncio.Event()

                    async def turn(chat, prompt, reply_to):
                        t = chat.turn = session.Turn()
                        got.append((str(prompt), SHUT if chat._guest() else OPEN))
                        t.steps.append("一步")
                        t.flight["x"] = ("跑测试", time.monotonic())
                        while len(got) == 1 and not chat.stopping and not hold.is_set():
                            await asyncio.sleep(0.01)
                        await chat._finish(t, "好了", None, reply_to)
                    self.meta(temp={"base": base, "dir": self.work})
                    with patch.object(cls, "_turn_inner", turn):
                        pf = self.platform()
                        await pf.send("c-1", "改代码", who=who, call=True)
                        await self.until(lambda: self.chat(pf).turn and got)
                        self.assertIsInstance(self.chat(pf), cls)
                        self.assertTrue(await pf.skip_step("c-1"))
                        await self.until(lambda: len(got) == 2)
                        await self.quiet(pf)
                        got.clear()
                        await pf.send("c-1", "再改", who=who, call=True)
                        await self.until(lambda: self.chat(pf).turn and got)
                        new = await self.cut(pf)
                        self.assertTrue(await new.resume_cut("c-1"))
                        await self.until(lambda: len(got) == 2)
                        await self.quiet(new)
                        self.assertEqual([x[1] for x in got], [want, want])
                        await new.shutdown()


if __name__ == "__main__":
    unittest.main()
