"""群里 @ 成员发斜杠命令（#794）：按成员自己的对话执行，结果记成这条 @ 的回答；不跑真实对话。"""
import tempfile
import unittest
from types import SimpleNamespace

from ccim.mentions import Mentions
from ccim.peers import OWNER
from ccim.platform import Logs, Platform


class FakeChat:
    agent = "codex"

    def __init__(self):
        self.stopped = 0

    async def stop(self):
        self.stopped += 1
        return True


class CommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.logs = Logs(self.dir.name)
        self.meta = {"w-a": {}}
        self.pf = object.__new__(Platform)
        self.pf.channel = SimpleNamespace(logs=self.logs, progress_of={}, _emit=lambda cid, rec: None)
        self.pf.chats = lambda: self.meta
        self.pf.store = SimpleNamespace(write=lambda chats: None, deleted=set())
        self.chat = FakeChat()
        sent = self.sent = []
        self.bridge = SimpleNamespace(owner=lambda: OWNER, chat=lambda sub, kind: self.chat,
                                      channel=SimpleNamespace(send_text=lambda *a: sent.append(a)))
        self.pf._bridge = lambda sub: self.bridge
        self.m = Mentions(self.pf)

    def tearDown(self):
        self.dir.cleanup()

    def mentions(self):
        return [r for r in self.logs.read("w-a") if r.get("type") == "mention"]

    async def test_known_command_runs_on_member_and_answers_in_group(self):
        rid = await self.m._command("w-a", "codex", "u-1", "/stop", "/tmp", "群", None)
        self.assertEqual(rid, "u-1:codex")
        self.assertEqual(self.chat.stopped, 1)
        r = self.mentions()[-1]
        self.assertEqual((r["msg"], r["agent"], r["state"], r["text"]), ("u-1", "codex", "done", "正在停下。"))
        self.assertEqual(self.sent, [])               # 不发到成员自己的对话里

    async def test_unknown_command_goes_to_member(self):
        self.assertIsNone(await self.m._command("w-a", "codex", "u-1", "/foo 看看", "/tmp", "群", None))
        self.assertEqual(self.mentions(), [])

    async def test_guest_cannot_restart(self):
        await self.m._command("w-a", "codex", "u-1", "/restart", "/tmp", "群", {"id": "guest-1", "name": "访客"})
        self.assertEqual(self.mentions()[-1]["text"], "只有主人能重启。")


if __name__ == "__main__":
    unittest.main()
