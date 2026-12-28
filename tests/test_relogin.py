"""Claude Code、Codex 登录失效时对话里给中文提示和重新登录（#734）。不跑真实对话。"""
import shutil
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from ccim import acp
from ccim.codex import CodexChat
from ccim.session import Chat, Task


class FakeChannel:
    live = True
    cards = False
    resumes = True

    def __init__(self):
        self.sent = []

    async def progress(self, cid, snap):
        pass

    async def typing(self, cid, on):
        pass

    async def send_text(self, cid, text, reply_to=None, uid=None):
        self.sent.append(text)


def turn(text=""):
    return SimpleNamespace(steps=[], card_id=None, start=time.monotonic(), said=[], live="", text=text, retry=None,
                           writing={}, changed=[], created=[], uuid=None, prompt=None, stalled=lambda: None, ready=None)


class ReloginTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ccim-relogin-")
        self.p = mock.patch.object(acp, "ROOT", self.tmp)
        self.p.start()

    def tearDown(self):
        self.p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def chat(self, cls=Chat):
        b = SimpleNamespace(entry={}, app_translate=lambda cid: None, channel=FakeChannel(), saved=lambda cid: {}, save=lambda cid, **kw: None)
        c = object.__new__(cls)
        c.b, c.chat_id, c.stopping, c.skipping, c.limited, c.parked, c.plain_error = b, "w-1", False, False, False, [], False
        c.current = (Task("去做"), None)
        return c

    async def test_error(self):
        c = self.chat()
        await c._finish(turn(), None, "Failed to authenticate: OAuth session expired and could not be refreshed", None)
        self.assertEqual(c.b.channel.sent[-1], "Claude Code 的登录过期了，[重新登录](#/login/claude)后再试一次。")
        self.assertIs(acp._auth().get("claude"), False)

    async def test_compact_answer(self):
        c = self.chat()                       # /compact 的报错是当回答发回来的
        msg = "Error during compaction: Failed to authenticate: OAuth session expired and could not be refreshed"
        await c._finish(turn(msg), msg, None, None)
        self.assertIn("#/login/claude", c.b.channel.sent[-1])
        self.assertEqual(c.outcome[0], "error")

    async def test_codex(self):
        c = self.chat(CodexChat)
        await c._finish(turn(), None, "unexpected status 401 Unauthorized: Missing bearer or basic authentication in header", None)
        self.assertIn("#/login/codex", c.b.channel.sent[-1])

    async def test_ok_turn_clears_mark(self):
        acp.mark_auth("claude", False)
        c = self.chat()
        with mock.patch.object(Chat, "_deliver", new=lambda self, a, r: _noop()):
            await c._finish(turn("好了"), "好了", None, None)
        self.assertIs(acp._auth().get("claude"), True)

    async def test_ordinary_error_untouched(self):
        c = self.chat()
        await c._finish(turn(), None, "Prompt is too long", None)
        self.assertEqual(c.b.channel.sent[-1], "出错了：Prompt is too long")


async def _noop():
    return None


if __name__ == "__main__":
    unittest.main()
