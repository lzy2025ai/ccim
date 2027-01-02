"""造 tests/old_state/*.json：用按编号记录之前的旧代码真实跑一遍再停掉，把留下的状态和对话记录存下来（#1169）。
旧代码：`git archive cb1802f ccim | tar x -C 目录`，再 `PYTHONPATH=目录:仓库 python tests/old_state/make.py`。里面的编号、目录换成占位的。"""
import asyncio, json, os, sys, unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.append(os.path.dirname(os.path.dirname(HERE)))
from ccim import agents, jobs, registry, runtime, session
from ccim.peers import Peers
from tests.test_keep_turns import KeepCase

QUOTA = '脚本：[["limit","fresh"],["done","好了"]]'
WAIT = '脚本：[["touch","on"],["wait","go"],["done","好了"]]'


class Make(KeepCase):
    ON = ""

    def setUp(self):
        super().setUp()
        assert not hasattr(session, "owed"), "要用旧代码跑"
        for p in (patch.object(agents, "_sync", lambda a: None), patch.object(jobs, "POLL", .05), patch.object(runtime, "inside", lambda p: False)):
            p.start()
            self.addCleanup(p.stop)
        self.dev, self.boss = (agents.create(name=n, dir=self.work)["id"] for n in ("开发", "群主"))
        registry.write_state(self.h, chats={"w-g": {"type": "p2p", "agent": self.boss, "members": [self.dev], "title": "群", "created": registry.now()}})
        self.pf = None

    def begin(self):
        self.pf = self.platform()
        self.pf.peers = Peers(self.pf)
        return self.pf

    def give(self, text, cid=None):
        return jobs.dispatch(self.pf, "w-g", text, title="任务", agent=self.dev, again=cid)[0]

    def chat_of(self, cid):
        return self.pf._bridge(cid).chats[cid]

    def stuck(self):
        """之后连不上 Agent：话一直没交过去。"""
        async def never(c, *a):
            await asyncio.sleep(3600)
        p = patch.object(session.Chat, "_connect", never)
        p.start()
        self.addCleanup(p.stop)

    async def down(self, name, crash=False):
        cut = runtime._wait_idle(self.h, 0)
        if crash:                             # 记下了没发出去的话，结果还没来得及写就没了
            for b in self.pf.bridges.values():
                for c in b.chats.values():
                    c._note_unsent()
        else:
            await self.pf.shutdown()
        st = registry.read_state(self.h)["chats"]
        logs = {c: self.pf.channel.logs.read(c) for c in st}
        if crash:
            await self.pf.shutdown()
        s = json.dumps({"cut": cut, "chats": st, "logs": logs}, ensure_ascii=False, indent=1)
        for a, b in ((self.dev, "$DEV"), (self.boss, "$BOSS"), (self.work, "$WORK"), (self.home, "$HOME")):
            s = s.replace(a, b)
        with open(os.path.join(HERE, name + ".json"), "w") as f:
            f.write(s + "\n")

    async def test_connecting(self):
        """一件刚取出来、还在连接 Agent，正常退出。"""
        self.begin()
        self.stuck()
        cid = self.give("整理资料")
        await self.until(lambda: self.chat_of(cid).turn)
        await self.down("connecting")

    async def test_running(self):
        """一件在做、一件排着，后面还有用户自己排着的一句，正常退出。"""
        pf = self.begin()
        cid = self.give(WAIT)
        await self.until(lambda: os.path.exists(self.f("on")))
        self.give("整理资料", cid)
        await pf.send(cid, "/queue 顺便看看日志")
        await self.down("running")

    async def two(self, name, a, b):
        self.begin()
        cid = self.give(a)
        await self.until(lambda: self.chat_of(cid).parked and not self.chat_of(cid).turn)
        self.stuck()
        self.chat_of(cid).reconnect = True
        self.give(b, cid)
        await self.until(lambda: self.chat_of(cid).turn)
        await self.down(name, crash=True)

    async def test_suffix(self):
        """A 停在额度上，B 还在连接；B 的话正好以 A 的话结尾。突然退出。"""
        await self.two("suffix", QUOTA, "先导出数据再" + QUOTA)

    async def test_same(self):
        """同上，两件的话一模一样。"""
        await self.two("same", QUOTA, QUOTA)

    async def test_quota(self):
        """一件停在额度上，正常退出。"""
        self.begin()
        cid = self.give(QUOTA)
        await self.until(lambda: self.chat_of(cid).parked and not self.chat_of(cid).turn)
        await self.down("quota")

    async def test_user(self):
        """任务对话里用户自己说的一句还在连接，正常退出。"""
        pf = self.begin()
        cid = self.give("整理资料")
        await self.until(lambda: not pf.meta("w-g").get("jobs"))
        await self.until(lambda: not pf.meta(cid).get("busy") and not pf.meta("w-g").get("busy"))
        self.stuck()
        self.chat_of(cid).reconnect = True
        await pf.send(cid, "再核对一遍")
        await self.until(lambda: self.chat_of(cid).turn)
        await self.down("user")

    async def test_user_running(self):
        """任务对话里用户自己说的一句在做，正常退出。"""
        pf = self.begin()
        cid = self.give("整理资料")
        await self.until(lambda: not pf.meta("w-g").get("jobs"))
        await self.until(lambda: not pf.meta(cid).get("busy") and not pf.meta("w-g").get("busy"))
        await pf.send(cid, WAIT)
        await self.until(lambda: os.path.exists(self.f("on")))
        await self.down("user_running")

    async def hit(self, cid, text):
        """用户在 cid 里直接说一句，停在额度上。"""
        await self.pf.send(cid, text)
        await self.until(lambda: self.pf.meta(cid).get("limit") and not self.pf.meta(cid).get("busy"))

    async def test_user_quota(self):
        """派来的一件做完了，用户在任务对话里直接说的一句停在额度上，正常退出。"""
        pf = self.begin()
        cid = self.give("整理资料")
        await self.until(lambda: not pf.meta("w-g").get("jobs"))
        await self.until(lambda: not pf.meta(cid).get("busy") and not pf.meta("w-g").get("busy"))
        await self.hit(cid, QUOTA)
        await self.down("user_quota")

    async def test_both_quota(self):
        """派来的一件停在额度上，用户在任务对话里直接说的一句也停在额度上，正常退出。"""
        self.begin()
        cid = self.give(QUOTA)
        await self.until(lambda: self.chat_of(cid).parked and not self.chat_of(cid).turn)
        was = self.pf.meta(cid)["limit"]["at"]
        await self.pf.send(cid, QUOTA)
        await self.until(lambda: ((self.pf.meta(cid).get("limit") or {}).get("at") or 0) > was and not self.pf.meta(cid).get("busy"))
        await self.down("both_quota")

    async def test_plain_quota(self):
        """普通对话里用户说的一句停在额度上，正常退出。"""
        self.begin()
        await self.hit("w-g", QUOTA)
        await self.down("plain_quota")

    async def test_member(self):
        """群成员的子对话：@ 它的一条在做，用户在子对话里直接说的一句排着，正常退出。"""
        pf = self.begin()
        await pf.mentions.send("w-g", WAIT, [self.dev])
        await self.until(lambda: os.path.exists(self.f("on")))
        await pf.send(pf.mentions.sub("w-g", self.dev), "/queue 只说给你听的")
        await self.down("member")


if __name__ == "__main__":
    unittest.main()
