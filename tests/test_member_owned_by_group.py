"""群成员的会话只属于群聊（#873）：自己开的一轮、轮次之外的通知都回到群里（本机、跨电脑），私聊是分叉出来的独立对话。"""
import asyncio
import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ccim import agents, registry, share
from ccim.mentions import Mentions
from ccim.platform import Logs, Platform


class FakeGroup(unittest.IsolatedAsyncioTestCase):
    """不跑真实对话：只有 Mentions 用到的那几样。"""
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.logs = Logs(self.dir.name)
        self.sub = Mentions.sub("w-g", "mem")
        self.meta = {"w-g": {"agent": "boss", "members": ["mem"], "title": "群"},
                     self.sub: {"agent": "mem", "mention_of": "w-g"}}
        self.pf = object.__new__(Platform)
        self.pf.channel = SimpleNamespace(logs=self.logs, progress_of={}, _emit=lambda cid, rec: None)
        self.pf.chats = lambda: self.meta
        self.pf.meta = lambda cid: self.meta.get(cid) or {}
        self.pf.store = SimpleNamespace(write=lambda chats: None)
        self.pf.background = set()
        self.pf.bridges = {}
        self.pf.peers = SimpleNamespace(cache={}, me={"id": "pro"})
        self.pf.mentions = self.m = Mentions(self.pf)
        p = patch.object(agents, "get", lambda a: {"name": {"mem": "成员", "boss": "群主"}.get(a, a)})
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        self.dir.cleanup()

    def group_rows(self, kind="mention"):
        return [r for r in self.logs.read("w-g") if r.get("type") == kind]


class AwakeTests(FakeGroup):
    async def test_local_awake_turn_lands_in_group(self):
        task = self.m.awake(self.sub)
        self.assertEqual(task.group, "w-g")
        rec, = self.group_rows()
        self.assertEqual((rec["state"], rec["agent"], rec["chat"], rec["report"], rec["auto"]),
                         ("queued", "mem", self.sub, True, True))
        self.assertIn(rec["id"], self.m.running)
        self.assertTrue(rec["id"].startswith("u-"))          # 群里点停止（stop_all）也停它
        self.logs.append(self.sub, {"type": "answer", "text": "后台任务跑完了：截图在这"})
        task.finish("ok", "后台任务跑完了：截图在这")
        await asyncio.gather(*self.pf.background)
        rec, = self.group_rows()
        self.assertEqual((rec["state"], rec["text"]), ("done", "后台任务跑完了：截图在这"))
        self.assertNotIn(rec["id"], self.m.running)

    async def test_not_a_member_session(self):
        self.meta["w-x"] = {"agent": "mem"}
        self.assertIsNone(self.m.awake("w-x"))
        self.meta[self.sub]["side_at"] = True                # 侧边对话里被 @ 的：规则不变
        self.assertIsNone(self.m.awake(self.sub))
        self.meta[self.sub].pop("side_at")
        del self.meta["w-g"]                                 # 群删掉了，也不在别的电脑上
        self.assertIsNone(self.m.awake(self.sub))

    async def test_far_awake_tells_group_machine(self):
        far = "m-w-air-mem"
        self.meta[far] = {"agent": "mem", "mention_of": "w-air", "remote_project": True, "mention_machine": "air"}
        told = []
        self.pf.peer_watch = lambda cid, task: told.append(("watch", cid, task)) or "tok"

        async def tell(path, mid, payload):
            told.append((path, mid, payload))
            return True
        self.m._tell_far = tell
        task = self.m.awake(far)
        await asyncio.gather(*self.pf.background)
        self.assertEqual(told[0], ("watch", far, task))
        self.assertEqual(told[1], ("/api/peer/awake", "air", {"chat": "w-air", "sub": far, "agent": "mem", "token": "tok"}))
        self.assertEqual(self.group_rows(), [])

    async def test_group_machine_polls_far_turn(self):
        got = []

        async def run_remote(cid, rid, sub, prompt, mid, aid, title, text, **kw):
            got.append((cid, sub, mid, aid, kw["token"], kw["extra"]["auto"]))
        self.m._run_remote = run_remote
        await self.m.awake_far("w-g", self.sub, "mem", "pro", "tok")
        await asyncio.gather(*self.pf.background)
        rec, = self.group_rows()
        self.assertEqual((rec["machine"], rec["state"], rec["auto"]), ("pro", "queued", True))
        self.assertEqual(got, [("w-g", self.sub, "pro", "mem", "tok", True)])
        from ccim.platform import Problem
        with self.assertRaises(Problem):
            await self.m.awake_far("w-g", self.sub, "stranger", "pro", "tok")

    async def test_far_note_recorded_in_group(self):
        self.m.note_far("w-g", self.sub, "mem", "已上线", "pro")
        rec, = self.group_rows("note")
        self.assertEqual((rec["text"], rec["sub"], rec["machine"]), ("已上线", self.sub, "pro"))
        from ccim.platform import Problem
        with self.assertRaises(Problem):
            self.m.note_far("w-g", self.sub, "stranger", "x", "pro")


class RealPlatform(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = os.path.realpath(self.tmp.name)
        for p in (patch.object(registry, "HOME", os.path.join(home, ".ccim")),
                  patch.object(registry, "REG", os.path.join(home, ".ccim", "registry.json")),
                  patch.dict(os.environ, {"HOME": home})):
            p.start()
            self.addCleanup(p.stop)
        from ccim import platform
        from ccim.peers import Peers
        self.P = platform
        h = os.path.join(home, ".ccim", "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18986}
        pf = self.pf = platform.Platform(h, entry)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        pf.channel.events.tag = lambda ev: share.tag(pf, ev)
        pf.loop = asyncio.new_event_loop()
        threading.Thread(target=pf.loop.run_forever, daemon=True).start()
        self.addCleanup(pf.loop.call_soon_threadsafe, pf.loop.stop)
        pf.peers = Peers(pf)
        self.owner = agents.create(name="群主")["id"]
        self.member = agents.create(name="成员")["id"]
        self.group = pf.call(pf.new_chat, agent=self.owner, title="新品群")
        self.sub = pf.call(pf.new_chat, agent=self.member, title="新品群")
        chats = pf.chats()
        chats[self.group]["members"] = [self.member]
        chats[self.sub]["mention_of"] = self.group
        pf.store.write(chats)
        self.sent = []

        async def send(cid, text, *a, **k):
            self.sent.append((cid, text))
        pf.send = send

    def test_private_chat_forks_out(self):
        self.pf.channel.logs.append(self.sub, {"type": "user", "text": "写个文案", "from_chat": self.group})
        self.pf.channel.logs.append(self.sub, {"type": "answer", "text": "初稿"})
        r = self.P.send(self.pf, self.sub, "第二段再短一点", [])
        new = r["chat"]
        self.assertNotEqual(new, self.sub)
        m = self.pf.meta(new)
        self.assertEqual((m["agent"], m["split_from"]), (self.member, self.group))
        self.assertNotIn("mention_of", m)
        deadline = time.time() + 5
        while not self.sent and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.sent, [(new, "第二段再短一点")])
        self.assertIn("初稿", [x.get("text") for x in self.pf.channel.logs.read(new)])   # 群里那几轮带过去
        self.assertEqual(self.pf.chat_view(new)["split_from"]["title"], "新品群")

    def test_private_chat_reused_next_time(self):
        logs = self.pf.channel.logs
        logs.append(self.sub, {"type": "user", "text": "写个文案", "from_chat": self.group})
        logs.append(self.sub, {"type": "answer", "text": "初稿"})
        first = self.P.send(self.pf, self.sub, "第二段再短一点", [])["chat"]
        self.assertEqual(self.pf.chat_detail(self.sub)["private"], first)    # 网页再点「单独聊」直接打开它
        logs.append(self.sub, {"type": "user", "text": "再写个标题", "from_chat": self.group})   # 之后在群里又做了一件
        logs.append(self.sub, {"type": "answer", "text": "标题三选一"})
        before = set(self.pf.chats())
        again = self.P.send(self.pf, self.sub, "标题用第二个", [])["chat"]
        self.assertEqual(again, first)
        self.assertEqual(set(self.pf.chats()), before)                       # 没有再分叉
        texts = [x.get("text") for x in logs.read(first)]
        self.assertEqual(texts.count("初稿"), 1)                            # 之前带过的不重复
        self.assertIn("标题三选一", texts)                                   # 后来群里做的补进来
        self.assertEqual(self.pf.meta(first)["split_news"]["group"], "新品群")
        self.assertIn("你：标题三选一", self.pf.meta(first)["split_news"]["body"])
        self.assertNotIn("初稿", self.pf.meta(first)["split_news"]["body"])

    def test_private_chat_found_for_old_forks(self):
        old = self.pf.call(self.pf.new_chat, agent=self.member)
        chats = self.pf.chats()
        chats[old]["split_from"] = self.group                                # 升级前分叉出来的，子会话上没记
        self.pf.store.write(chats)
        self.assertEqual(self.pf.private_of(self.sub), old)
        self.assertEqual(self.P.send(self.pf, self.sub, "接着说", [])["chat"], old)

    def test_split_news_told_once(self):
        priv = self.pf.call(self.pf.new_chat, agent=self.member)
        chats = self.pf.chats()
        chats[priv]["split_news"] = {"group": "新品群", "body": "你：标题三选一"}
        self.pf.store.write(chats)
        note = self.pf._split_news(priv, self.pf.meta(priv))
        self.assertIn("群聊「新品群」", note)
        self.assertIn("你：标题三选一", note)
        self.assertNotIn("split_news", self.pf.meta(priv))

    def test_far_group_private_chat_keeps_where_from(self):
        chats = self.pf.chats()
        chats[self.sub].update(mention_of="w-on-air", remote_project=True, mention_machine="air", title="Air 上的群")
        self.pf.store.write(chats)
        new = self.P.send(self.pf, self.sub, "私聊一下", [])["chat"]
        self.assertEqual(self.pf.chat_view(new)["split_from"], {"id": "w-on-air", "title": "Air 上的群", "machine": "air"})

    def test_old_direct_chats_fork_out_once(self):
        self.pf.channel.logs.append(self.sub, {"type": "user", "text": "单独说的"})
        before = set(self.pf.chats())
        self.pf.call(self.pf._split_direct_subs)
        new = set(self.pf.chats()) - before
        self.assertEqual(len(new), 1)
        self.assertEqual(self.pf.meta(new.pop())["split_from"], self.group)
        self.pf.call(self.pf._split_direct_subs)            # 只做一次
        self.assertEqual(len(set(self.pf.chats()) - before), 1)

    def test_far_note_sent_to_group_machine(self):
        chats = self.pf.chats()
        chats[self.sub].update(mention_of="w-on-air", remote_project=True, mention_machine="air")
        self.pf.store.write(chats)
        told = []

        async def tell(path, mid, payload):
            told.append((path, mid, payload))
        self.pf.mentions._tell_far = tell
        self.pf.run(self.pf.channel.send_text(self.sub, "已上线 #873"))
        deadline = time.time() + 5
        while not told and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(told, [("/api/peer/note", "air", {"chat": "w-on-air", "sub": self.sub, "agent": self.member,
                                                          "text": "已上线 #873"})])


if __name__ == "__main__":
    unittest.main()
