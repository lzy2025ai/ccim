"""Codex 对话的极速开关（#1120）：按模型清单里的极速档传 service_tier，没选过跟随 Codex 设置。"""
import asyncio, json, os, tempfile, unittest
from types import SimpleNamespace
from unittest import mock

from ccim import codex, commands, models
from ccim.codex import CodexChat
from tests.test_snap_bg import make_chat

ENV = {"CCIM_TOKEN": "t", "CCIM_TOOLS": "x"}
FAST = [{"id": "priority", "name": "Fast", "description": "2x speed, increased usage"}]


class _Cache(unittest.TestCase):
    """临时的 Codex 模型清单和 config.toml。"""
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        cache = os.path.join(self.tmp, "models_cache.json")
        with open(cache, "w") as f:
            json.dump({"models": [
                {"slug": "gpt-6.3-astra", "visibility": "list", "service_tiers": FAST, "additional_speed_tiers": ["fast"]},
                {"slug": "gpt-legacy", "visibility": "list", "additional_speed_tiers": ["fast"]},
                {"slug": "gpt-slow", "visibility": "list"}]}, f)
        self.home_cfg = os.path.join(self.tmp, "config.toml")
        with open(self.home_cfg, "w") as f:
            f.write('service_tier = "default"\n')
        models._CODEX[:] = [None, [], {}, {}]
        real = os.path.expanduser
        paths = {"~/.codex/models_cache.json": cache, "~/.codex/config.toml": self.home_cfg}
        self.patches = [mock.patch("os.path.expanduser", lambda p: paths.get(p) or real(p)),
                        mock.patch("ccim.codex.defaults", return_value=("gpt-6.3-astra", None)),
                        mock.patch("ccim.registry.global_config", return_value={})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        models._CODEX[:] = [None, [], {}, {}]

    def chat(self, model="gpt-6.3-astra"):
        c = make_chat(CodexChat)
        c.b.path = self.tmp
        c.model, c.effort, c.fast = model, None, None
        return c


class CodexFastTest(_Cache):
    def test_tier_from_catalog(self):
        self.assertEqual(models.codex_fast_tier("gpt-6.3-astra"), "priority")
        self.assertEqual(models.codex_fast_tier("gpt-legacy"), "fast")      # 只有旧写法的
        self.assertIsNone(models.codex_fast_tier("gpt-slow"))
        self.assertEqual(models.codex_fast_tier(None), "priority")          # 没选模型按 Codex 的默认模型
        self.assertEqual(models.codex_fast_tier("gpt-brand-new"), "fast")   # 清单比模型旧

    def test_follow_codex_setting(self):
        c = self.chat()
        self.assertFalse(c.fast_on())
        self.assertIsNone(c._tier())                                        # 没选过不传
        with open(self.home_cfg, "w") as f:
            f.write('service_tier = "fast"\n')
        self.assertTrue(c.fast_on())
        self.assertIsNone(c._tier())

    def test_chosen_tier(self):
        c = self.chat()
        c.set(fast=True)
        self.assertEqual(c._tier(), "priority")
        self.assertTrue(c.b.saved(c.chat_id)["fast"])
        c.set(fast=False)
        self.assertEqual(c._tier(), "default")                              # 选了标准：Codex 设置是极速也压回去
        c.follow("fast")
        self.assertIsNone(c.fast)
        self.assertIsNone(c._tier())

    def test_model_without_tier(self):
        c = self.chat("gpt-slow")
        c.set(fast=True)
        self.assertFalse(c.fast_on())
        self.assertIsNone(c._tier())

    def test_exec_args(self):
        c = self.chat()
        c.set(fast=True)
        seen = []

        async def fake(*args, **kw):
            seen.extend(args)
            raise RuntimeError("stop")
        with mock.patch.object(codex.asyncio, "create_subprocess_exec", fake):
            with self.assertRaises(RuntimeError):
                asyncio.run(c._run_exec(SimpleNamespace(steps=[], text=""), "codex", "hi", None, ENV))
        self.assertIn("service_tier=priority", seen)

    def test_app_server_params(self):
        c = self.chat()
        c.set(fast=False)
        calls = []

        class Srv:
            proc = SimpleNamespace(returncode=0)
            thread = turn_id = None

            async def call(self, method, params):
                calls.append((method, params))
                if method == "turn/start":
                    raise RuntimeError("stop")
                return {"thread": {"id": "th1"}}

            async def close(self):
                pass

            def last_error(self):
                return ""

        async def start(*a, **k):
            return Srv()
        c.stopping = False
        c.fork_from = None
        with mock.patch.object(codex.AppServer, "start", start):
            asyncio.run(c._run_app(SimpleNamespace(steps=[], text="", ready=None), "codex", "hi", None, ENV))
        resume = dict(calls)["thread/resume"]
        self.assertEqual(resume["config"]["service_tier"], "default")
        self.assertEqual(dict(calls)["turn/start"]["serviceTier"], "default")

    def test_fast_command(self):
        c = self.chat()
        said = self._cmd(c, "/fast")
        self.assertTrue(c.fast)
        self.assertIn("极速", said[-1])
        self._cmd(c, "/fast")
        self.assertFalse(c.fast)
        self._cmd(c, "/fast 开")
        self.assertTrue(c.fast)
        self.assertIn("极速", commands._setting(c))
        said = self._cmd(c, "/fast 默认")
        self.assertIsNone(c.fast)
        self.assertIn("标准", said[-1])
        self.assertNotIn("极速", commands._setting(c))
        said = self._cmd(self.chat("gpt-slow"), "/fast")
        self.assertIn("没有极速档", said[-1])

    def test_command_other_bases(self):
        c = self.chat()
        c.agent = "dsh"
        said = self._cmd(c, "/fast")
        self.assertIn("只有 Codex", said[-1])
        self.assertIsNone(c.fast)

    def _cmd(self, chat, text):
        said = []

        async def say(t, *a, **k):
            said.append(t)
        bridge = SimpleNamespace(path=self.tmp, name="p", saved=chat.b.saved, owner=lambda: "me", help_extra="",
                                 app_translate=lambda cid: None)
        with mock.patch("ccim.commands._quota", new=mock.AsyncMock(return_value=None)):
            self.assertTrue(asyncio.run(commands.handle(bridge, chat, text, None, say=say)))
        return said


class PlatformFastTest(_Cache):
    """网页：对话的 fast 跟着模型有没有极速档给出，/api/chat/set 能改（#1120）。"""
    def setUp(self):
        super().setUp()
        import threading
        from ccim import platform, registry, share
        from ccim.peers import Peers
        home = os.path.join(self.tmp, "home")
        for p in (mock.patch.object(registry, "HOME", os.path.join(home, ".ccim")),
                  mock.patch.object(registry, "REG", os.path.join(home, ".ccim", "registry.json"))):
            p.start()
            self.addCleanup(p.stop)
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
        self.Problem = platform.Problem

    def test_view_and_set(self):
        pf = self.pf
        cid = pf.call(pf.new_chat, temp={"base": "codex", "dir": self.tmp, "model": None, "effort": None})
        self.assertIs(pf.chat_view(cid)["fast"], False)                     # 跟随 Codex 设置：标准
        self.assertIs(pf.run(pf.set_chat(cid, "fast", True))["fast"], True)
        self.assertEqual(pf._bridge(cid).chat(cid, "p2p")._tier(), "priority")
        self.assertIs(pf.run(pf.set_chat(cid, "fast", False))["fast"], False)
        self.assertEqual(pf._bridge(cid).chat(cid, "p2p")._tier(), "default")
        pf.run(pf.set_chat(cid, "model", "gpt-slow"))
        self.assertIsNone(pf.chat_view(cid)["fast"])                        # 没有极速档：网页不显示
        with self.assertRaises(self.Problem):
            pf.run(pf.set_chat(cid, "fast", True))
        claude = pf.call(pf.new_chat, temp={"base": "claude", "dir": self.tmp, "model": None, "effort": None})
        self.assertIsNone(pf.chat_view(claude)["fast"])


if __name__ == "__main__":
    unittest.main()
