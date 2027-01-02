"""ACP 底座（#703）：用 tests/fake_acp_agent.py 当 Agent，走真实的 Bridge → AcpChat：
回复、接着聊（session/load 回放的旧话不算）、审批卡片、停止、没登录、工具步骤的写法。"""
import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from ccim import acp, registry
from ccim.bridge import Bridge
from ccim.channels.base import Channel, Incoming

FAKE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_acp_agent.py")


class FakeChannel(Channel):
    name, label, live = "feishu", "飞书", False

    def __init__(self):
        self.texts, self.cards, self.n = [], [], 0
        self.on_card = None

    def _id(self):
        self.n += 1
        return f"m{self.n}"

    async def send_text(self, chat_id, text, reply_to=None, **k):
        self.texts.append(text)
        return self._id()

    async def send_card(self, chat_id, card, reply_to=None, **k):
        self.cards.append(card)
        if self.on_card:
            self.on_card(card)
        return self._id()

    async def update_card(self, mid, card, **k):
        self.cards.append(card)

    async def delete_message(self, *a, **k):
        pass

    async def add_reaction(self, *a, **k):
        return None

    async def remove_reaction(self, *a, **k):
        pass

    async def send_file(self, *a, **k):
        return self._id()

    async def download(self, *a, **k):
        return None


class AcpTurnTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ccim-acp-test-")
        home = os.path.join(self.tmp, "home")
        os.makedirs(home)
        self.patches = [mock.patch.object(registry, "HOME", home),
                        mock.patch.object(registry, "REG", os.path.join(home, "registry.json")),
                        mock.patch.object(acp, "ROOT", os.path.join(home, "acp")),
                        mock.patch.dict(acp.AGENTS, {"hermes": {"cmd": [sys.executable, "-I", FAKE], "login": "fake login"}})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_turns(self, msgs, project="proj", during=None):
        async def go():
            proj = os.path.join(self.tmp, project)
            os.makedirs(proj, exist_ok=True)
            b = Bridge(proj, {"agent": "hermes", "channel": "feishu", "owner_open_id": "u"})
            ch = FakeChannel()
            b.attach(ch)
            ended = asyncio.Event()
            orig = acp.AcpChat._finish

            async def fin(chat, t, result, error, reply_to):
                self.results.append((result, error, list(t.steps)))
                await orig(chat, t, result, error, reply_to)
                ended.set()

            with mock.patch.object(acp.AcpChat, "_finish", fin):
                for i, m in enumerate(msgs):
                    ended.clear()
                    await b.on_message(Incoming(chat_id="c1", chat_type="p2p", sender_id="u", message_id=f"in{i}", text=m))
                    if during:
                        await during(b, ch)
                    await asyncio.wait_for(ended.wait(), 60)
            return b, ch

        self.results = []
        return asyncio.run(go())

    def test_reply_and_continue(self):
        b, ch = self.run_turns(["hello", "again"])
        self.assertEqual(self.results[0][:2], ("echo: hello", None))
        self.assertEqual(self.results[1][:2], ("echo: again", None))   # session/load 回放的旧话不算进这一轮
        self.assertEqual(b.saved("c1").get("hermes_session_id"), "s-1")
        with open(os.path.join(acp.ROOT, "history", "s-1.jsonl"), encoding="utf-8") as f:
            rows = [json.loads(l) for l in f]
        self.assertEqual([r["type"] for r in rows], ["user", "answer"] * 2)

    def _approve(self, choice):
        async def during(b, ch):
            for _ in range(100):
                if b.approvals.pending:
                    break
                await asyncio.sleep(0.1)
            pid = next(iter(b.approvals.pending))
            b.approvals.resolve(pid, choice)
        return during

    def test_approval_allow(self):
        _, ch = self.run_turns(["please ask"], during=self._approve("allow"))
        self.assertEqual(self.results[0][0], "outcome=selected option=yes")
        self.assertTrue(any("rm -rf build" in json.dumps(c, ensure_ascii=False) for c in ch.cards))
        self.assertIn("运行：rm -rf build", self.results[0][2])

    def test_approval_deny(self):
        self.run_turns(["please ask"], during=self._approve("deny"))
        self.assertEqual(self.results[0][0], "outcome=selected option=no")

    def test_stop(self):
        async def during(b, ch):
            await asyncio.sleep(1.5)
            await b.chats["c1"].stop()
        self.run_turns(["slow"], during=during)
        self.assertIsNone(self.results[0][1])

    def test_agent_error(self):
        self.run_turns(["warn me"])
        result, error, _ = self.results[0]
        self.assertIsNone(result)
        self.assertTrue(error.startswith("**Hermes 报错**：Hermes 的额度"))
        self.assertIn("原文：request failed (code 429)", error)

    def test_not_logged_in(self):
        self.run_turns(["hello"], project="need-login")
        self.assertIn("还没登录", self.results[0][1])
        self.assertIn("fake login", self.results[0][1])
        self.assertFalse(acp.status("hermes")["login"])


LOGIN_FAKE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_acp_login.py")


class StopTest(unittest.IsolatedAsyncioTestCase):
    async def test_late_reply_keeps_the_turn(self):
        """叫停的消息发得慢、这一轮已经自己结束了（#1169）：到点要结束的还是原来那一轮，不是后面那一轮。"""
        c, got = object.__new__(acp.AcpChat), []

        async def notify(*a):
            c.turn = "后一轮"

        async def later(t):
            got.append(t)
        c.turn, c.session_id, c.rpc, c._kill_later = "这一轮", "s", mock.Mock(notify=notify), later
        await c._interrupt()
        await asyncio.sleep(0)
        self.assertEqual(got, ["这一轮"])


class LoginTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ccim-acp-login-")
        self.patches = [mock.patch.object(acp, "ROOT", self.tmp),
                        mock.patch.object(acp, "find", return_value=sys.executable),
                        mock.patch.dict(acp.LOGIN, {"agy": {"args": ["-I", LOGIN_FAKE, "paste"], "paste": True},
                                                    "kimi": {"args": ["-I", LOGIN_FAKE, "device"], "paste": False}})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def wait(self, jid, states, n=50):
        import time
        for _ in range(n):
            v = acp.login_view(jid)
            if v["state"] in states:
                return v
            time.sleep(0.2)
        return v

    def test_paste_code(self):
        v = acp.login_start("agy")
        self.assertEqual((v["state"], v["url"], v["paste"]), ("waiting", "https://example.com/auth?x=1", True))
        v = acp.login_code(v["id"], "good")
        self.assertEqual(self.wait(v["id"], ("done", "failed"))["state"], "done")
        self.assertTrue(acp.status("agy")["login"])

    def test_bad_code(self):
        v = acp.login_start("agy")
        acp.login_code(v["id"], "bad")
        v = self.wait(v["id"], ("done", "failed"))
        self.assertEqual(v["state"], "failed")

    def test_device(self):
        acp.mark_auth("kimi", False)
        v = acp.login_start("kimi")
        self.assertEqual(v["code"], "AB12-CD34")
        with self.assertRaises(ValueError):
            acp.login_code(v["id"], "x")          # 设备码登录不用贴码
        self.assertEqual(self.wait(v["id"], ("done", "failed"))["state"], "done")
        self.assertTrue(acp.status("kimi")["login"])

    def test_open_on_this_machine(self):
        """在那台电脑上打开登录页（#734）：用登录命令给浏览器的链接，授权后自动完成；没给就用打印的那条"""
        from urllib.parse import parse_qs, urlsplit
        from urllib.request import urlopen
        seen = []

        def authorize(url):
            seen.append(url)
            urlopen(parse_qs(urlsplit(url).query)["redirect_uri"][0].replace("localhost", "127.0.0.1"), timeout=5).close()
            return 0

        with mock.patch.dict(acp.LOGIN, {"agy": {"args": ["-I", LOGIN_FAKE, "callback"], "paste": True}}), \
                mock.patch.object(acp, "CAN_OPEN", True), mock.patch.object(acp, "_open_url", side_effect=authorize):
            v = acp.login_start("agy")
            self.assertEqual((v["state"], v["url"], v["can_open"], v["opened"]), ("waiting", "https://example.com/auth?x=1", True, None))
            self.assertEqual(seen, [])                # 没选之前不打开
            v = acp.login_open(v["id"])
            self.assertEqual(v["opened"], "auto")
            self.assertEqual(self.wait(v["id"], ("done", "failed"))["state"], "done")
            self.assertEqual([f for f in os.listdir(self.tmp) if f.endswith(".url")], [])
            with self.assertRaises(ValueError):
                acp.login_open(v["id"])

    def test_open_falls_back_to_paste(self):
        with mock.patch.object(acp, "CAN_OPEN", True), mock.patch.object(acp, "_open_url", return_value=0) as op:
            v = acp.login_start("agy")
            self.assertEqual(acp.login_open(v["id"])["opened"], "paste")
            op.assert_called_once_with("https://example.com/auth?x=1")
            acp.login_cancel(v["id"])

    def test_terminal_only(self):
        with self.assertRaises(ValueError):
            acp.login_start("hermes")

    def test_hint(self):
        self.assertIn("](#/login/agy)", acp.login_hint("agy", True))
        self.assertIn("hermes --setup", acp.login_hint("hermes", True))


class StepTest(unittest.TestCase):
    def test_steps(self):
        self.assertEqual(acp.step_of({"title": "terminal: ls", "kind": "execute"}), "运行：ls")
        self.assertEqual(acp.step_of({"title": "search: *.txt", "kind": "search"}), "搜索：*.txt")
        self.assertEqual(acp.step_of({"title": "Read", "kind": "read", "rawInput": {"path": "a.py"}}), "读取：a.py")
        self.assertEqual(acp.step_of({"title": "mcp_ccim_send_file"}), "发送文件")

    def test_kimi_request(self):
        tool = {"title": "Shell", "kind": "execute",
                "content": [{"type": "content", "content": {"type": "text", "text": "Requesting approval to delete build/"}}]}
        self.assertEqual(acp.request_of("kimi", tool), ("delete build/", {}))
        self.assertEqual(acp.request_of("hermes", {"rawInput": {"command": "ls"}, "title": "t"})[0], "Bash")


class ReloginTest(unittest.TestCase):
    """Claude Code、Codex 登录失效（#734）"""

    def test_auth_failed(self):
        for t in ("Error during compaction: Failed to authenticate: OAuth session expired and could not be refreshed",
                  "Failed to authenticate. API Error: 401", "Invalid API key · Please run /login"):
            self.assertTrue(acp.auth_failed("claude", t), t)
        self.assertTrue(acp.auth_failed("codex", "unexpected status 401 Unauthorized: Missing bearer"))
        self.assertTrue(acp.auth_failed("codex", "refresh token was already used. Please log out and sign in again."))
        self.assertFalse(acp.auth_failed("claude", "改好了，测试都过了"))
        self.assertFalse(acp.auth_failed("kimi", "Failed to authenticate"))

    def test_codex_device_code(self):
        out = "1. Open this link\n   https://auth.openai.com/codex/device\n\n2. Enter this one-time code (expires in 15 minutes)\n   AB12-CD34E\n"
        self.assertEqual(acp._CODE.search(out).group(1), "AB12-CD34E")
        self.assertEqual(acp._URL.search(out).group(0), "https://auth.openai.com/codex/device")

    def test_relogin_text_marks_logged_out(self):
        tmp = tempfile.mkdtemp(prefix="ccim-relogin-")
        try:
            with mock.patch.object(acp, "ROOT", tmp):
                t = acp.relogin_text("claude", True)
                self.assertIn("(#/login/claude)", t)
                self.assertIs(acp._auth().get("claude"), False)
                self.assertIn("claude auth login", acp.relogin_text("claude", False))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_claude_login_runs_its_cli(self):
        tmp = tempfile.mkdtemp(prefix="ccim-relogin-")
        try:
            with mock.patch.object(acp, "ROOT", tmp), \
                    mock.patch("ccim.bases._claude_cli", return_value=sys.executable), \
                    mock.patch.dict(acp.LOGIN, {"claude": {"args": ["-I", LOGIN_FAKE, "paste"], "paste": True}}):
                v = acp.login_start("claude")
                self.assertEqual(v["state"], "waiting")
                self.assertTrue(v["paste"] and v["url"])
                acp.login_cancel(v["id"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
