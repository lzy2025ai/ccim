"""Codex 的思考深度按模型清单里的档位（#1049）：max、ultra、持续工作只在模型支持时能选，持续工作不当默认设置。"""
import asyncio, json, os, tempfile, unittest
from types import SimpleNamespace
from unittest import mock

from ccim import commands, models, multichat, platform
from ccim.codex import CodexChat
from tests.test_snap_bg import make_chat

LEVELS = ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"]


class CodexEffortsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        cache = os.path.join(self.tmp, "models_cache.json")
        with open(cache, "w") as f:
            json.dump({"models": [
                {"slug": "gpt-6.3-astra", "visibility": "list",
                 "supported_reasoning_levels": [{"effort": e, "description": ""} for e in LEVELS]},
                {"slug": "gpt-6.2-sol", "visibility": "list",
                 "supported_reasoning_levels": [{"effort": e} for e in LEVELS[:-1]]},
                {"slug": "gpt-old", "visibility": "list"}]}, f)
        models._CODEX[:] = [None, [], {}]
        real = os.path.expanduser
        self.patches = [mock.patch("os.path.expanduser", lambda p: cache if p == "~/.codex/models_cache.json" else real(p)),
                        mock.patch("ccim.codex.defaults", return_value=("gpt-6.2-sol", None)),
                        mock.patch("ccim.registry.global_config", return_value={})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        models._CODEX[:] = [None, [], {}]

    def test_levels_follow_model(self):
        self.assertEqual(models.codex_efforts("gpt-6.3-astra"), LEVELS)
        self.assertEqual(models.codex_efforts("gpt-6.3-astra", long=False), LEVELS[:-1])
        self.assertEqual(models.codex_efforts(None), LEVELS[:-1])          # 没选模型按 Codex 的默认模型
        self.assertEqual(models.codex_efforts("gpt-old"), list(models.CODEX_BASIC))   # 清单里没档位的
        self.assertEqual(models.codex_levels()["gpt-6.3-astra"], LEVELS)

    def test_no_cache_falls_back(self):
        os.remove(os.path.join(self.tmp, "models_cache.json"))
        self.assertEqual(models.codex_efforts("gpt-6.3-astra"), list(models.CODEX_BASIC))
        self.assertEqual(models.codex_levels(), {})

    def test_multichat_no_persistent(self):
        self.assertEqual(multichat._target({"base": "codex", "model": "gpt-6.3-astra", "effort": "max"})["effort"], "max")
        with self.assertRaises(ValueError):
            multichat._target({"base": "codex", "model": "gpt-6.3-astra", "effort": "persistent"})

    def test_defaults_reject_persistent(self):
        with self.assertRaises(platform.Problem):
            platform.save_global({"codex_effort": "persistent"})

    def test_switch_model_drops_unsupported(self):
        c = make_chat(CodexChat)
        c.model, c.effort = "gpt-6.3-astra", "persistent"
        c.b.save(c.chat_id, model="gpt-6.3-astra", effort="persistent")
        c.set(model="gpt-6.2-sol")
        self.assertIsNone(c.b.saved(c.chat_id)["effort"])
        c.set(effort="max")
        c.set(model="gpt-6.3-astra")
        self.assertEqual(c.b.saved(c.chat_id)["effort"], "max")

    def test_effort_command(self):
        c = make_chat(CodexChat)
        c.model, c.effort = "gpt-6.3-astra", None
        said = self._cmd(c, "/effort persistent")
        self.assertEqual(c.effort, "persistent")
        self.assertIn("持续工作", said[-1])
        self.assertIn("/stop", said[-1])
        said = self._cmd(c, "/effort")
        self.assertIn("persistent（持续工作）", said[-1])
        self.assertIn("max", said[-1])
        said = self._cmd(c, "/model gpt-6.2-sol")
        self.assertIn("回到默认", said[-1])
        self.assertIsNone(c.b.saved(c.chat_id).get("effort"))
        said = self._cmd(c, "/effort persistent")
        self.assertIsNone(c.b.saved(c.chat_id).get("effort"))
        self.assertNotIn("persistent", said[-1])
        self._cmd(c, "/effort ultra")
        self.assertEqual(c.effort, "ultra")

    def _cmd(self, chat, text):
        said = []

        async def say(t, *a, **k):
            said.append(t)
        bridge = SimpleNamespace(path="/tmp", name="p", saved=chat.b.saved, owner=lambda: "me", help_extra="")
        self.assertTrue(asyncio.run(commands.handle(bridge, chat, text, None, say=say)))
        return said


if __name__ == "__main__":
    unittest.main()
