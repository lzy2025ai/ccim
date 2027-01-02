"""多人群聊（#1186）：在群里、成员会话、侧边对话、定时任务里开的每一轮都按说话人的权限跑；命令和停止、批准按说话人区分。
真的平台、接口和会话，Claude 换成 fake_claude.py。看的是那段话实际交给了按哪种权限建的会话、命令有没有真的执行。"""
import asyncio
import os
import sys
import time
import unittest
from unittest.mock import patch

from ccim import agents, people, registry, runtime, schedules, session, share
from ccim.peers import OWNER

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_share

FAKE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_claude.py")
OPEN, SHUT = "不圈", "圈起来"


class Case(unittest.TestCase):
    req_ = test_share.ShareTests.req

    def setUp(self):
        test_share.ShareTests.setUp(self)
        cli = os.path.join(self.home, "claude")
        with open(cli, "w") as f:
            f.write(f"#!/bin/sh\nexec {sys.executable} -I {FAKE}\n")
        os.chmod(cli, 0o755)
        self.seen = seen = []                 # [(话, 建会话时的权限)]
        self.restarts = restarts = []

        class Client(session.ClaudeSDKClient):
            async def query(self, prompt, *a, **kw):
                o = self.options
                seen.append((prompt, SHUT if o.sandbox and '"deny"' in (o.settings or "") else OPEN))
                await super().query(prompt, *a, **kw)
        for p in (patch.object(session, "ClaudeSDKClient", Client), patch.object(session, "CLI", cli),
                  patch.object(people, "owner_name", lambda: "主人"), patch.dict(os.environ, {"CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK": "1"}),
                  patch.object(runtime, "schedule_restart", lambda *a, **kw: restarts.append(a)),
                  patch("ccim.board.refresh_brief", lambda *a, **kw: None)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.off)
        self.helper = agents.create(name="校对")["id"]
        self.shared = (self.owner_agent, self.helper)
        self.req("GET", "/api/state?local=1")                          # 访客来过这台电脑
        self.req("GET", "/api/state?local=1", guest="a2")

    def off(self):
        async def go():
            for b in list(self.pf.bridges.values()):
                await b.shutdown()
                for c in b.chats.values():
                    c.worker and c.worker.cancel()
            await asyncio.sleep(0.1)
        asyncio.run_coroutine_threadsafe(go(), self.pf.loop).result(20)

    def req(self, method, path, body=None, guest="a1"):
        return self.req_(method, path, body, guest=guest, agents_=getattr(self, "shared", ()))

    def post(self, path, guest="a1", **body):
        st, r = self.req("POST", path, body, guest=guest)
        self.assertEqual(st, 200, r)
        return r

    def refused(self, path, guest="a1", **body):
        n = len(self.seen)
        st, r = self.req("POST", path, body, guest=guest)
        self.assertIn(st, (400, 403), r)
        time.sleep(0.3)
        self.assertEqual(len(self.seen), n)   # 没有开出一轮
        return r["error"]

    def group(self, creator=None):
        """creator 建的群，另外两个人都在里面，成员是「校对」。"""
        cid = self.post("/api/chat/new", guest=creator, agent=self.owner_agent)["id"]
        self.put(cid, title="群")             # 不拿第一句当标题：派活时标题会写进话里，里面有脚本就串了
        self.post("/api/chat/members", guest=creator, id=cid, add=[self.helper])
        other = ["a1", "a2"] if creator is None else [OWNER]
        self.post("/api/chat/people", guest=creator, id=cid, add=other)
        if creator:
            self.post("/api/chat/join", guest=None, id=cid, accept=True)
        return cid

    def put(self, cid, **meta):
        async def go():
            chats = self.pf.chats()
            chats.setdefault(cid, {"type": "p2p", "created": registry.now(), "last_active": registry.now()}).update(meta)
            self.pf.store.write(chats)
        self.pf.run(go())
        return cid

    def side(self, cid, guest=None):
        return self.post("/api/chat/side", guest=guest, id=cid)["id"]

    def chat(self, cid):
        return self.pf._bridge(cid).chat(cid, "p2p")

    def until(self, f, secs=15):
        end = time.time() + secs
        while time.time() < end:
            r = f()
            if r:
                return r
            time.sleep(0.03)
        self.fail("等不到")

    def turn(self, n):
        """第 n 轮交给 Agent 时的权限（从 1 数）。"""
        self.until(lambda: len(self.seen) >= n)
        return self.seen[n - 1][1]

    def idle(self):
        self.until(lambda: not any(c.turn or not c.queue.empty() for b in list(self.pf.bridges.values()) for c in b.chats.values()))

    def one(self, fn, *a, **kw):
        """做一件事，返回它开出的那一轮的权限。"""
        n = len(self.seen)
        out = fn(*a, **kw)
        got = self.turn(n + 1)
        self.idle()
        self.assertEqual(len(self.seen), n + 1)
        return got, out

    def last(self, cid):
        return [r.get("text") for r in self.pf.channel.logs.read(cid)][-1]

    def script(self, *steps):
        import json
        return "脚本：" + json.dumps(list(steps), ensure_ascii=False)

    def stuck(self, cid, guest, path="/api/chat/send", **kw):
        """让 guest 叫它做一件做不完的事。返回那个会话。"""
        n = len(self.seen)
        self.post(path, guest=guest, id=cid, text=self.script(["bash", "echo"], ["wait", os.path.join(self.home, "never")]), **kw)
        self.turn(n + 1)
        return self.until(lambda: next((c for b in list(self.pf.bridges.values()) for c in b.chats.values()
                                        if c.turn and len(c.turn.steps) == 1), None))


class EntryTests(Case):
    """每个能开一轮的入口。"""

    WHO = ((None, OPEN), ("a1", SHUT))

    def test_owner_group(self):
        cid = self.group()
        side = self.side(cid)
        for who, want in self.WHO:
            with self.subTest(who=who, at="群主"):
                self.assertEqual(self.one(self.post, "/api/chat/send", guest=who, id=cid, text="看看", call=True)[0], want)
            with self.subTest(who=who, at="@ 群主"):
                self.assertEqual(self.one(self.post, "/api/chat/mention", guest=who, id=cid, text="看看", to=[self.owner_agent])[0], want)
            with self.subTest(who=who, at="@ 成员"):
                self.assertEqual(self.one(self.post, "/api/chat/mention", guest=who, id=cid, text="看看", to=[self.helper])[0], want)
            with self.subTest(who=who, at="侧边对话"):
                self.assertEqual(self.one(self.post, "/api/chat/send", guest=who, id=side, text="看看")[0], want)
                self.assertIn(f"【{'家人' if who else '主人'}】看看", self.seen[-1][0])
            with self.subTest(who=who, at="侧边对话里 @"):
                self.assertEqual(self.one(self.post, "/api/chat/mention", guest=who, id=side, text="看看", to=[self.helper])[0], want)
            with self.subTest(who=who, at="侧边对话里的成员"):
                sub = next(c for c, m in self.pf.chats().items() if m.get("mention_of") == side)
                self.assertEqual(self.one(self.post, "/api/chat/send", guest=who, id=sub, text="看看")[0], want)
            with self.subTest(who=who, at="引用、转发"):
                self.assertEqual(self.one(self.post, "/api/chat/send", guest=who, id=cid, text="> 引用\n\n看看", call=True,
                                          fwd={"where": "别处", "who": "某人"})[0], want)

    def test_all_members_at_once(self):
        cid = self.group()
        self.post("/api/chat/mention", id=cid, text="都看看", to=[self.owner_agent, self.helper])
        self.turn(2)
        self.idle()
        self.assertEqual([x[1] for x in self.seen], [SHUT, SHUT])

    def test_member_chat_is_not_split_by_others(self):
        """成员的会话：别人不能单独聊，请他回群里 @；主人照旧。"""
        cid = self.group()
        self.one(self.post, "/api/chat/mention", guest=None, id=cid, text="看看", to=[self.helper])
        sub = self.pf.mentions.sub(cid, self.helper)
        n = len(self.pf.chats())
        for path, body in (("/api/chat/send", {"text": "看看"}), ("/api/chat/mention", {"text": "看看", "to": [self.owner_agent]})):
            self.assertIn("@", self.refused(path, id=sub, **body))
        for path, body in (("/api/chat/members", {"add": [self.owner_agent]}), ("/api/chat/fork", {"index": 1}), ("/api/chat/side", {}),
                           ("/api/chat/rewind", {"index": 0})):
            self.refused(path, id=sub, **body)
        self.assertEqual(len(self.pf.chats()), n)
        got, r = self.one(self.post, "/api/chat/send", guest=None, id=sub, text="看看")
        self.assertEqual(got, OPEN)
        self.assertNotEqual(r["chat"], sub)

    def test_guest_group(self):
        """访客建的群、主人被拉进来：建群的人不被误拦，还是他自己的权限；主人说的不圈。"""
        cid = self.group("a1")
        side = self.side(cid, "a1")
        for who, want in (("a1", SHUT), (None, OPEN)):
            for at, path, body in (("群主", "/api/chat/send", {"id": cid, "call": True}), ("侧边", "/api/chat/send", {"id": side}),
                                   ("@ 成员", "/api/chat/mention", {"id": cid, "to": [self.helper]}),
                                   ("侧边里 @", "/api/chat/mention", {"id": side, "to": [self.helper]})):
                with self.subTest(who=who, at=at):
                    self.assertEqual(self.one(self.post, path, guest=who, text="看看", **body)[0], want)
        sub = self.pf.mentions.sub(cid, self.helper)
        got, r = self.one(self.post, "/api/chat/send", id=sub, text="单独聊")   # 建群的人能单独聊，聊出来的还是他的
        self.assertEqual(got, SHUT)
        self.assertEqual(share.chat_owner(self.pf, r["chat"]), "a1")
        self.assertEqual(self.req("GET", f"/api/chat?id={r['chat']}")[0], 200)

    def test_not_a_group(self):
        """没拉过人的对话和以前一样。"""
        mine = self.post("/api/chat/new", guest=None, agent=self.owner_agent)["id"]
        his = self.post("/api/chat/new", agent=self.owner_agent)["id"]
        self.assertEqual(self.one(self.post, "/api/chat/send", guest=None, id=mine, text="看看")[0], OPEN)
        self.assertEqual(self.one(self.post, "/api/chat/send", id=his, text="看看")[0], SHUT)
        self.refused("/api/chat/send", id=mine, text="看看")
        self.assertEqual(self.one(lambda: self.pf.run(self.pf.send(mine, "平台自己发的")))[0], OPEN)

    def test_schedule(self):
        cid = self.group()
        his = self.post("/api/chat/new", agent=self.owner_agent)["id"]
        fields = lambda kind, tid: {"name": "日报", "prompt": "看看", "cron": "0 9 * * *", "target": {"kind": kind, "id": tid}, "agents": []}
        for kind in ("chat", "group"):
            for path in ("/api/schedule/save", "/api/schedule/try"):
                self.refused(path, fields=fields(kind, cid))           # 别人的群里不能建定时任务
        for kind, tid in (("chat", his), ("agent", self.owner_agent)):
            with self.subTest(kind):
                got, r = self.one(self.post, "/api/schedule/try", fields=fields(kind, tid))
                self.assertEqual(got, SHUT)
                self.assertEqual(share.chat_owner(self.pf, r["chat"]), "a1")
        f = fields("group", cid)
        f["target"]["agents"] = [self.helper]
        self.assertEqual(self.one(self.post, "/api/schedule/try", guest=None, fields=f)[0], OPEN)

    def test_old_schedule_in_group(self):
        """升级前访客在别人的群里建的：到点按建它的人的权限跑；主人建的照旧。"""
        cid = self.group()
        for acct, want in (("a1", SHUT), (None, OPEN)):
            for target in ({"kind": "chat", "id": cid}, {"kind": "group", "id": cid, "agents": [self.helper]}):
                with self.subTest(acct=acct, kind=target["kind"]), patch.object(schedules, "PROJECT_WAIT", 1):
                    s = {"name": "日报", "prompt": "看看", "target": target, "account": acct, "session": "same"}
                    self.assertEqual(self.one(lambda: self.pf.bg(self.pf.schedules._run("x1", "x1:r1", s)))[0], want)

    def test_reply_in_feed(self):
        """动态下面回复、@ 了成员：按回复的人。"""
        cid = self.group()
        self.pf.channel.logs.append(self.pf.schedules._log("x1"), {"type": "run", "id": "x1:r1", "chat": cid, "state": "done"})
        for who, want in ((OWNER, OPEN), ("a1", SHUT)):
            for to in ([self.helper], []):
                with self.subTest(who=who, to=to):
                    self.assertEqual(self.one(self.pf.call, self.pf.schedules.reply, "x1", "x1:r1", "再看看", who, None, to)[0], want)

    def test_other_ways_in(self):
        cid = self.group()
        his = self.post("/api/chat/new", agent=self.owner_agent)["id"]
        self.refused("/api/chat/send", id=cid, text="看看", from_chat=his)            # 这是给 Agent 用的
        mine = self.post("/api/chat/new", guest=None, agent=self.owner_agent)["id"]
        self.assertEqual(self.one(self.post, "/api/chat/send", guest=None, id=cid, text="看看", from_chat=mine)[0], OPEN)
        self.refused("/api/chat/multi", id=cid, text="看看", targets=[{"agent": self.helper}])
        self.refused("/api/peer/task", chat="m-x-y", agent=self.helper, prompt="看看", kind="mention")
        self.refused("/api/agent/save", fields={"name": "新的", "from_chat": cid})
        self.refused("/api/chat/continue", id=cid, text="看看")

    def test_far_member(self):
        """在别的电脑上的 Agent：权限带不过去，侧边对话里也一样不行。"""
        cid = self.group()
        side = self.side(cid)
        with patch.object(self.pf.peers, "agent_home", lambda a: "m-far" if a == "far" else None):
            for at in (cid, side):
                async def go(at=at):
                    await self.pf.mentions.send(at, "看看", ["far"], person={"id": "a1", "name": "家人"})
                with self.assertRaisesRegex(Exception, "只能 @ 这台电脑上的 Agent"):
                    self.pf.run(go())

    def test_nobody_named(self):
        """漏带了是谁说的：群里按最严的，不当成主人的；平台自己派的活照旧。"""
        cid = self.group()
        side = self.side(cid)
        for at in (cid, side):
            with self.subTest(at):
                self.assertEqual(self.one(lambda: self.pf.bg(self.pf.send(at, "看看", call=True)))[0], SHUT)
                self.assertEqual(self.one(lambda: self.pf.call(lambda: self.chat(at).submit("看看")))[0], SHUT)
                self.assertEqual(self.one(lambda: self.pf.call(lambda: self.chat(at).submit(session.Task("派的活"))))[0], OPEN)
        self.assertEqual(self.one(lambda: self.pf.run(self.pf.mentions.send(cid, "看看", [self.helper])))[0], SHUT)
        self.assertEqual(self.one(lambda: self.pf.run(self.pf.mentions.send(cid, "看看", [self.helper], by=self.owner_agent)))[0], OPEN)

    def test_request_without_speaker(self):
        """访客的请求里开出来的一轮，中间哪一步忘了带是谁：照样算他的，哪怕是派的活。之后主人的不受影响。"""
        cid = self.group()

        def go():
            people.ACTOR.set("a1")
            self.chat(cid).submit(session.Task("忘了带"))
        self.assertEqual(self.one(lambda: self.pf.call(go))[0], SHUT)
        self.assertEqual(self.one(lambda: self.pf.call(lambda: self.chat(cid).submit(session.Task("派的活"))))[0], OPEN)


class CommandTests(Case):
    BOSS = ["/new", "/clear", "/model opus", "/effort low", "/fast", "/cn2en", "/resume", "/usage"]
    ANY = ["/help", "/status", "/stop", "/skip"]

    def state(self, cid):
        m = self.pf.chats()[cid]
        return {k: m.get(k) for k in ("model", "effort", "fast", "session_id", "translate", "fork_from")}

    def run_(self, path, guest, cid, text, **kw):
        n = len(self.pf.channel.logs.read(cid))
        self.post(path, guest=guest, id=cid, text=text, **kw)

        def answer():
            rows = [r for r in self.pf.channel.logs.read(cid)[n:] if r.get("type") in ("note", "answer") or r.get("type") == "mention" and r.get("state") == "done"]
            return rows and rows[-1].get("text")
        return self.until(answer)

    def places(self, cid, side):
        return (("群主", cid, cid, "/api/chat/send", {"call": True}), ("@ 群主", cid, cid, "/api/chat/mention", {"to": [self.owner_agent]}),
                ("@ 成员", cid, self.pf.mentions.sub(cid, self.helper), "/api/chat/mention", {"to": [self.helper]}),
                ("侧边", side, side, "/api/chat/send", {}))

    def test_others_cannot_change(self):
        cid = self.group()
        side = self.side(cid)
        self.one(self.post, "/api/chat/send", guest=None, id=cid, text="看看", call=True)
        self.one(self.post, "/api/chat/mention", guest=None, id=cid, text="看看", to=[self.helper])
        self.one(self.post, "/api/chat/send", guest=None, id=side, text="看看")
        n = len(self.seen)
        for at, where, which, path, kw in self.places(cid, side):
            was = self.state(which)
            self.assertTrue(was["session_id"])
            for cmd in self.BOSS + ["/restart"]:
                with self.subTest(at=at, cmd=cmd):
                    self.assertRegex(self.run_(path, "a1", where, cmd, **kw), "只有")
                    self.assertEqual(self.state(which), was)
            for cmd in self.ANY:
                with self.subTest(at=at, cmd=cmd):
                    self.assertNotIn("只有", self.run_(path, "a1", where, cmd, **kw))
        self.assertEqual(self.restarts, [])
        self.assertEqual(len(self.seen), n)

    def test_owner_and_creator(self):
        """主人什么都能用；访客在自己建的群里照旧能改，重启这台电脑上的 ccim 不行。"""
        for creator in (None, "a1"):
            cid = self.group(creator)
            side = self.side(cid, creator)
            for who in {creator, None}:
                for at, where, which, path, kw in self.places(cid, side):
                    with self.subTest(creator=creator, who=who, at=at):
                        self.assertIn("opus", self.run_(path, who, where, "/model opus", **kw).lower())
                        self.assertEqual(self.pf.chats()[which]["model"], "opus")
                        self.run_(path, who, where, "/model 默认", **kw)
                        self.assertIn("开始新对话", self.run_(path, who, where, "/new", **kw))
                        del self.restarts[:]
                        said = self.run_(path, who, where, "/restart", **kw)
                        if who:
                            self.assertIn("只有主人", said)
                        else:
                            self.until(lambda: self.restarts)
                        self.assertEqual(len(self.restarts), 0 if who else 1)

    def test_guest_own_chat(self):
        """访客自己的单聊：设置随他改，重启不行，也接不到主人 Agent 在别处的对话。"""
        cid = self.post("/api/chat/new", agent=self.owner_agent)["id"]
        self.assertIn("opus", self.run_("/api/chat/send", "a1", cid, "/model opus").lower())
        self.assertIn("只有主人", self.run_("/api/chat/send", "a1", cid, "/restart"))
        self.assertEqual(self.restarts, [])
        with patch("ccim.commands.list_sessions", side_effect=AssertionError("不该去列")):
            self.assertRegex(self.run_("/api/chat/send", "a1", cid, "/resume"), "只有")

    def test_same_as_buttons(self):
        """命令拦的，网页上对应的接口也拦。"""
        cid = self.group()
        side = self.side(cid)
        for at in (cid, side):
            for path, body in (("/api/chat/set", {"key": "model", "value": "opus"}), ("/api/chat/set", {"key": "effort", "value": "low"}),
                               ("/api/chat/set", {"key": "perm", "value": "free"}), ("/api/chat/rewind", {"index": 0}),
                               ("/api/chat/fork", {"index": 0}), ("/api/chat/members", {"add": []}), ("/api/chat/note", {"text": "x"}),
                               ("/api/chat/mark", {"changes": {"title": "x"}}), ("/api/chat/delete", {})):
                with self.subTest(at=at, path=path):
                    self.refused(path, id=at, **body)


class HaltTests(Case):
    """停止、结束这一步、批准：被拉进来的人只管得到自己叫的那一轮。"""

    def test_stop_and_skip(self):
        for where, at, kw in (("群主", self.group(), {"call": True}), ("侧边", self.side(self.group()), {})):   # 各用一个群：两边会互相带上说过的，脚本会串
            with self.subTest(where):
                c = self.stuck(at, None, **kw)
                c.turn.flight["x"] = ("跑测试", time.monotonic())
                for path in ("/api/chat/stop", "/api/chat/skip"):
                    self.assertIn("自己", self.refused(path, id=at))
                for cmd in ("/stop", "/skip"):
                    self.post("/api/chat/send", id=at, text=cmd, **kw)
                    self.until(lambda: "自己" in (self.last(at) or ""))
                self.assertFalse(c.stopping)
                self.post("/api/chat/stop", guest=None, id=at)
                self.idle()

                c = self.stuck(at, "a1", **kw)
                self.assertIn("自己", self.refused("/api/chat/stop", guest="a2", id=at))
                for who in (None, "a2", "a1"):        # 后面还排着别人的
                    self.post("/api/chat/send", guest=who, id=at, text=f"/queue 排着的 {who}", **kw)
                self.until(lambda: c.queue.qsize() == 3)
                n = len(self.seen)
                self.post("/api/chat/stop", id=at)     # 停自己的：自己排着的也不做了，别人的照做
                self.turn(n + 2)
                self.idle()
                self.assertEqual([x[1] for x in self.seen[n:]], [OPEN, SHUT])
                self.assertNotIn("排着的 a1", "".join(x[0] for x in self.seen[n:]))

                c = self.stuck(at, "a1", **kw)
                c.turn.flight["x"] = ("跑测试", time.monotonic())
                got, r = self.one(self.post, "/api/chat/skip", id=at)
                self.assertEqual((got, r["skipped"]), (SHUT, True))
                c = self.stuck(at, "a1", **kw)
                self.assertTrue(self.post("/api/chat/stop", guest=None, id=at)["stopped"])   # 主人停谁的都行
                self.idle()

    def test_members(self):
        """群成员手头的：停的是哪一条就看那一条是谁 @ 的。"""
        cid = self.group()
        for who, ok in ((None, False), ("a1", True)):
            with self.subTest(who):
                c = self.stuck(cid, who, path="/api/chat/mention", to=[self.helper])
                rid = next(r["id"] for r in reversed(self.pf.channel.logs.read(cid)) if r.get("type") == "mention")
                self.assertIn("自己", self.refused("/api/chat/mention/stop", guest="a2", rid=rid))
                if not ok:
                    for path, body in (("/api/chat/mention/stop", {"rid": rid}), ("/api/chat/stop", {"id": cid})):
                        self.assertIn("自己", self.refused(path, **body))
                    self.assertFalse(c.stopping)
                self.post("/api/chat/mention/stop", guest=who, rid=rid)
                self.idle()
        c = self.stuck(cid, "a1", path="/api/chat/mention", to=[self.helper])
        self.assertTrue(self.post("/api/chat/stop", id=cid)["stopped"])
        self.idle()
        c = self.stuck(cid, None, path="/api/chat/mention", to=[self.helper])
        rid = next(r["id"] for r in reversed(self.pf.channel.logs.read(cid)) if r.get("type") == "mention")
        self.post("/api/chat/people", guest=None, id=cid, remove=["a2"])
        self.refused("/api/chat/mention/stop", guest="a2", rid=rid)     # 不在群里的更不行
        self.post("/api/chat/stop", guest=None, id=cid)
        self.idle()

    def test_guest_creator(self):
        """访客建的群：群里谁叫的他都能停；主人被拉进来也一样能停。"""
        cid = self.group("a1")
        for starter, stopper in ((None, "a1"), ("a1", None), ("a1", "a1")):
            with self.subTest(starter=starter, stopper=stopper):
                self.stuck(cid, starter, call=True)
                self.assertTrue(self.post("/api/chat/stop", guest=stopper, id=cid)["stopped"])
                self.idle()

    def test_approve(self):
        """要人批准的一步：叫它做的人、建群的人、主人能批，别人不行。"""
        cid = self.group()
        ap = self.pf._bridge(cid).approvals
        for starter, good in ((None, None), ("a1", "a1"), ("a1", None)):
            with self.subTest(starter=starter, good=good):
                n = len(self.seen)
                self.post("/api/chat/send", guest=starter, id=cid, text=self.script(["perm", "rm x"], ["done", "好了"]), call=True)
                pid = self.until(lambda: next(iter(ap.pending), None))
                mid = self.until(lambda: ap.pending[pid].message_id)
                value = {"ccim": "approve", "id": pid, "choice": "allow"}
                for bad in ["a2"] + ([] if starter else ["a1"]):
                    self.refused("/api/chat/action", guest=bad, id=cid, mid=mid, value=value)
                    self.post("/api/chat/send", guest=bad, id=cid, text="/queue 同意", call=True)
                    self.pf.run(self.pf._bridge(cid).on_message(session_inc(cid, bad)))
                    self.assertFalse(ap.pending[pid].future.done())
                self.post("/api/chat/action", guest=good, id=cid, mid=mid, value=value)
                self.until(lambda: not ap.pending)
                self.idle()

    def test_owner_settings_stay_with_owner(self):
        """主人开的「全部放行」、这一轮都允许：不管到别人叫的那一轮。"""
        cid = self.group()
        self.post("/api/chat/set", guest=None, id=cid, key="perm_once", value=False)
        self.post("/api/chat/set", guest=None, id=cid, key="perm", value="free")
        for who, want in ((None, "allow"), ("a1", None)):
            with self.subTest(who):
                c = self.stuck(cid, who, call=True)
                r = self.pf.run(c._pre_tool({"tool_name": "Write", "tool_input": {"file_path": "/x"}}, "t", None))
                self.assertEqual((r.get("hookSpecificOutput") or {}).get("permissionDecision"), want)
                self.post("/api/chat/stop", guest=None, id=cid)
                self.idle()


class ReviewTests(Case):
    """派活、旧记录、补充、接着别处聊、移出群、批准：都按那一轮说话的人核对。"""

    def leave(self, cid, who):
        self.post("/api/chat/people", guest=None, id=cid, remove=[who])

    def notes(self, cid):
        return [r.get("text") or "" for r in self.pf.channel.logs.read(cid) if r.get("type") == "note"]

    def test_work_for_itself(self):
        """Agent 给自己另开对话做：归这个群的主人，按叫它那一轮的人的权限。"""
        for creator, who, want in (("a1", "a1", SHUT), ("a1", None, OPEN), (None, None, OPEN)):
            for to in (self.helper, self.owner_agent):
                with self.subTest(creator=creator, who=who, to=to):
                    cid, n, had = self.group(creator), len(self.seen), set(self.pf.chats())
                    name = agents.get(to)["name"]
                    self.post("/api/chat/mention", guest=who, id=cid, to=[to],
                              text=self.script(["tool", "ask_agent", {"to": [name], "text": "另开一个做"}], ["done", "好了"]))
                    self.turn(n + 2)
                    self.idle()
                    new = next(c for c in self.pf.chats() if c not in had and self.pf.chats()[c].get("dispatched_from"))
                    self.assertEqual(share.chat_owner(self.pf, new), creator)
                    self.assertEqual([x[1] for x in self.seen[n:n + 2]], [want, want])
                    self.assertTrue(people.still(self.pf, new, self.chat(new).by()))

    def test_member_opens_work(self):
        """成员用 start_work 另开的也一样。"""
        for creator, who, want in (("a1", "a1", SHUT), ("a1", None, OPEN)):
            with self.subTest(who=who):
                cid, had = self.group(creator), set(self.pf.chats())
                n = len(self.seen)
                self.post("/api/chat/mention", guest=who, id=cid, to=[self.helper],
                          text=self.script(["tool", "start_work", {"text": "改一下", "title": "改"}], ["done", "好了"]))
                self.turn(n + 2)
                self.idle()
                new = next(c for c in self.pf.chats() if c not in had and self.pf.chats()[c].get("dispatched_from"))
                self.assertEqual(share.chat_owner(self.pf, new), creator)
                got = next(x[1] for x in self.seen[n:] if "动手做这件事" in x[0])
                self.assertEqual(got, want)

    def resume(self, cid):
        return self.pf.run(self.pf.resume_cut(cid))

    def test_old_side_record(self):
        """侧边、成员的旧记录没写是谁说的：人走了也不接着做；平台自己派的活照旧。"""
        for kind in ("side", "member"):
            with self.subTest(kind):
                cid = self.group()
                at = self.side(cid) if kind == "side" else self.put(f"m-{cid}-x", agent=self.helper, mention_of=cid)
                for who in ("a1", "a2"):
                    self.leave(cid, who)
                n = len(self.seen)
                for by in (None, {}, {"fence": None, "who": None}):
                    self.put(at, turn_by=by)
                    self.assertFalse(self.resume(at), by)
                    self.put(at, limit={"until": 1, "at": 1, "by": by})
                    self.assertFalse(self.pf.call(self.pf._wake_one, at))
                self.assertEqual(len(self.seen), n)
                self.assertTrue(any("再说一次" in x for x in self.notes(at)))
                self.put(at, turn_by={"fence": None, "who": None, "own": True})
                self.assertEqual(self.one(self.resume, at), (OPEN, True))

    def test_was_group_is_remembered(self):
        """群聊的记录里看不出谁说过话：拉过人这件事本身记着。"""
        cid = self.group()
        for who in ("a1", "a2"):
            self.leave(cid, who)
        self.put(cid, turn_by=None)
        self.assertFalse(self.resume(cid))

    def test_own_turn_is_marked(self):
        cid = self.group()
        self.one(lambda: self.pf.call(lambda: self.chat(cid).submit(session.Task("派的活"))))
        self.assertTrue(self.chat(cid).by().get("own"))
        self.one(self.post, "/api/chat/send", guest=None, id=cid, text="看看", call=True)
        self.assertFalse(self.chat(cid).by().get("own"))

    def test_others_words_not_joined(self):
        """别人补充的不并进这一轮，权限一样也另开一轮；自己补充的照旧并进来。"""
        cid = self.group()
        c = self.stuck(cid, "a1", path="/api/chat/mention", to=[self.helper])
        r = self.post("/api/chat/mention", guest="a2", id=cid, text="二号补充", to=[self.helper])
        self.until(lambda: c.queue.qsize() == 1)
        self.assertEqual(c.turn.unseen, [])
        self.post("/api/chat/mention", guest="a1", id=cid, text="一号补充", to=[self.helper])
        self.until(lambda: len(c.turn.unseen) == 1)
        self.assertTrue(self.post("/api/chat/mention/stop", guest="a2", rid=r["rids"][0])["stopped"])
        self.assertEqual((c.queue.qsize(), c.stopping), (0, False))
        self.post("/api/chat/stop", guest=None, id=cid)
        self.idle()

    def test_codex_followup(self):
        """Codex 的补充走自己的一套：同样看是谁说的，没写的当场补上。"""
        from types import SimpleNamespace
        from ccim.codex import CodexChat
        cid = self.group()
        fence, sent = people.FENCE + cid, []

        async def call(method, params):
            sent.append(params["input"])

        async def go():
            c = CodexChat(self.pf._bridge(cid), cid, "p2p")
            c.turn = session.Turn()
            c.turn.ready = time.monotonic()
            c.as_fence, c.as_who = fence, "a1"
            c.srv = SimpleNamespace(turn_id="t", thread="x", call=call)
            out = [await c.inject(session.Speaker("别人的", fence, "a2")), await c.inject("没写是谁"), await c.inject(session.Speaker("自己的", fence, "a1"))]
            people.ACTOR.set("a1")
            return out + [await c.inject("自己的")]
        self.assertEqual(self.pf.run(go()), [False, False, True, True])
        self.assertEqual(len(sent), 2)

    def test_go_on_elsewhere(self):
        """接着别处的对话聊：第一句也是请求的人说的。"""
        mine = agents.create(name="访客的", account="a1")["id"]
        row = {"agent": mine, "sid": "s1", "title": "旧的", "source": "飞书", "base": "claude"}
        got = []

        async def handle(bridge, chat, text, reply_to, sender=None, say=None):
            got.append((text, sender))
            return True
        with patch.object(self.pf, "_external", lambda cid: dict(row)), patch("ccim.commands.handle", handle):
            r = self.post("/api/chat/continue", id="x:s1", text="/help")
            self.until(lambda: got)
        self.assertEqual(got, [("/help", "a1")])
        self.assertEqual(share.chat_owner(self.pf, r["id"]), "a1")

    def test_left_while_waiting(self):
        """排着的时候被移出群：轮到时不做，说一声；别人排着的照做。"""
        cid = self.group()
        c = self.stuck(cid, None, call=True)
        for who in ("a1", None):
            self.post("/api/chat/send", guest=who, id=cid, text=f"/queue 排着的 {who}", call=True)
        self.stuck(cid, "a2", path="/api/chat/mention", to=[self.helper])
        m = self.chat(self.pf.mentions.sub(cid, self.helper))
        rid = self.post("/api/chat/mention", guest="a1", id=cid, text="/queue 排着", to=[self.helper])["rids"][0]
        self.until(lambda: c.queue.qsize() == 2 and m.queue.qsize() == 1)
        self.leave(cid, "a1")
        n = len(self.seen)
        for x in (c, m):
            self.pf.run(x._interrupt())
        self.turn(n + 1)
        self.idle()
        self.assertEqual([x[1] for x in self.seen[n:]], [OPEN])
        self.assertTrue(any("不在群里" in x for x in self.notes(cid)))
        self.until(lambda: next(r for r in self.pf.channel.logs.read(cid) if r.get("id") == rid).get("state") == "stopped")

    def test_left_schedule(self):
        """建定时任务的人已经不在群里：到点不跑，运行记录里写明。"""
        cid = self.group()
        self.leave(cid, "a1")
        for target in ({"kind": "chat", "id": cid}, {"kind": "group", "id": cid, "agents": [self.helper]}):
            with self.subTest(target["kind"]), patch.object(schedules, "PROJECT_WAIT", 1):
                n, s = len(self.seen), {"name": "日报", "prompt": "看看", "target": target, "account": "a1", "session": "same"}
                self.pf.run(self.pf.schedules._run("x1", "x1:r1", s))
                self.assertEqual(len(self.seen), n)
                run = [r for r in self.pf.channel.logs.read(self.pf.schedules._log("x1")) if r.get("id") == "x1:r1"][-1]
                self.assertEqual(run["state"], "error")
                self.assertIn("不在群里", run["text"])

    def test_approve_by_record(self):
        """批准看那张卡片自己是哪个对话、哪一轮、谁叫的，不看点的时候报的是哪个对话。"""
        cid = self.group()
        own = self.post("/api/chat/new", guest=None, agent=self.owner_agent)["id"]
        ap = self.pf._bridge(own).approvals
        self.assertIs(ap, self.pf._bridge(cid).approvals)
        self.post("/api/chat/send", guest=None, id=own, text=self.script(["perm", "rm x"], ["done", "好了"]))
        pid = self.until(lambda: next(iter(ap.pending), None))
        mid = self.until(lambda: ap.pending[pid].message_id)
        value = {"ccim": "approve", "id": pid, "choice": "allow"}
        c = self.stuck(cid, "a1", call=True)
        for m in (mid, "别的"):
            self.req("POST", "/api/chat/action", {"id": cid, "mid": m, "value": value})
            self.assertFalse(ap.pending[pid].future.done())
        self.req("POST", "/api/chat/action", {"id": own, "mid": "别的", "value": value}, guest=None)
        self.assertFalse(ap.pending[pid].future.done())
        self.post("/api/chat/action", guest=None, id=own, mid=mid, value=value)
        self.until(lambda: not ap.pending)
        self.post("/api/chat/stop", guest=None, id=cid)
        self.idle()

    def test_approve_other_turn(self):
        """卡片是主人那一轮留下的，现在做的是他自己的一轮：也批不了那张。"""
        cid = self.group()
        ap = self.pf._bridge(cid).approvals
        self.post("/api/chat/send", guest=None, id=cid, text=self.script(["perm", "rm x"], ["done", "好了"]), call=True)
        pid = self.until(lambda: next(iter(ap.pending), None))
        mid = self.until(lambda: ap.pending[pid].message_id)
        c = self.chat(cid)
        was, c.as_who = c.as_who, "a1"
        self.refused("/api/chat/action", id=cid, mid=mid, value={"ccim": "approve", "id": pid, "choice": "allow"})
        self.pf.run(self.pf._bridge(cid).on_message(session_inc(cid, "a1")))
        self.assertFalse(ap.pending[pid].future.done())
        c.as_who = was
        self.post("/api/chat/stop", guest=None, id=cid)
        self.idle()

    def test_stop_command_same_as_button(self):
        """发 /stop 和点停止一样：别人在做时，自己排着的照样能撤掉。"""
        for cmd in (True, False):
            with self.subTest(cmd=cmd):
                cid = self.group()
                c = self.stuck(cid, None, call=True)
                self.post("/api/chat/send", id=cid, text="/queue 排着的", call=True)
                self.until(lambda: c.queue.qsize() == 1)
                if cmd:
                    self.post("/api/chat/send", id=cid, text="/stop", call=True)
                else:
                    self.post("/api/chat/stop", id=cid)
                self.until(lambda: c.queue.empty())
                self.assertFalse(c.stopping)
                self.stuck(cid, None, path="/api/chat/mention", to=[self.helper])
                m = self.chat(self.pf.mentions.sub(cid, self.helper))
                self.assertTrue(m.turn)
                if cmd:
                    self.post("/api/chat/send", guest=None, id=cid, text="/stop", call=True)
                else:
                    self.post("/api/chat/stop", guest=None, id=cid)
                self.until(lambda: not m.turn and not c.turn)

    def test_waiting_for_quota(self):
        """停在额度上的那一条：人移出群后刷新，它有结果、群里那条也更新；停自己等着的，不碰别人正在做的。"""
        cid = self.group()
        sub = self.pf.mentions.sub(cid, self.helper)
        state = lambda rid: next(r for r in self.pf.channel.logs.read(cid) if r.get("id") == rid).get("state")

        def limited():
            r = self.post("/api/chat/mention", id=cid, to=[self.helper], text=self.script(["limit", os.path.join(self.home, "no")]))
            self.until(lambda: self.chat(sub).parked and not self.chat(sub).turn)
            return r["rids"][0]
        rid = limited()
        c = self.stuck(cid, None, path="/api/chat/mention", to=[self.helper])
        self.req("POST", "/api/chat/mention/stop", {"rid": rid})
        self.req("POST", "/api/chat/stop", {"id": cid})
        self.assertFalse(c.stopping)
        self.post("/api/chat/stop", guest=None, id=cid)
        self.idle()
        cid = self.group()
        sub = self.pf.mentions.sub(cid, self.helper)
        rid = limited()
        self.leave(cid, "a1")
        self.assertFalse(self.pf.call(self.pf._wake_one, sub))
        self.until(lambda: state(rid) == "stopped")
        self.assertEqual(self.chat(sub).parked, [])


def session_inc(cid, who):
    """不经过网页那层拼说明，直接回一个「同意」。"""
    from ccim.channels.base import Incoming
    return Incoming(chat_id=cid, chat_type="p2p", sender_id=who, message_id="u-x", text="同意", vouched=True, queue=False,
                    speaker={"fence": people.FENCE + cid, "who": who})


if __name__ == "__main__":
    unittest.main()
