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


class MachineEffortsTest(unittest.TestCase):
    """几台电脑、经总控打开时，页面也拿得到每台电脑的档位（#1049 第二轮）。"""

    def test_merged_state_keeps_efforts(self):
        import threading, time, types
        from ccim import peers
        from ccim.platform import Events
        p = peers.Peers(types.SimpleNamespace(channel=types.SimpleNamespace(events=Events())))
        p.me = {"id": "me", "name": "这台"}
        p.machines = lambda account=None: [{"id": "me", "me": True, "online": True}, {"id": "m2", "me": False, "online": True}]
        lv = {"codex": {"gpt-6.3-astra": LEVELS}}
        p.cache, p.cache_at = {"m2": {"chats": [], "efforts": lv}}, {"m2": time.time()}
        p.forward = lambda *a, **k: (200, "application/json", json.dumps({"chats": [], "efforts": lv}).encode())
        out = p.merged_state({"agents": [], "chats": [], "schedules": [], "efforts": lv})
        self.assertEqual(out["machine_info"]["me"]["efforts"], lv)
        self.assertEqual(out["machine_info"]["m2"]["efforts"], lv)

    def test_page_prefers_machine_entry(self):
        """经总控打开：S.me 是那台电脑，顶层没有 efforts，要从 machine_info 里取。"""
        import shutil, subprocess
        from pathlib import Path
        if not shutil.which("node"):
            self.skipTest("没有 node")
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        i = html.index("function effortLevels(")
        code = html[i:html.index("function effortOpts(", i)]
        script = r"""
const assert = require("node:assert/strict");
const EFFORTS = {claude:["low"], codex:["minimal","low","medium","high","xhigh"]};
const appHas = () => true; let ctxMachine = null;
const LV = ["low","medium","high","xhigh","max","ultra","persistent"];
let S = {me:"mac", global:{}, defaults:{}, machine_info:{mac:{efforts:{codex:{"gpt-6.3-astra":LV}}, global:{}, defaults:{codex:["gpt-6.3-astra"]}}}};
assert.deepEqual(effortLevels("codex","gpt-6.3-astra",undefined,true), LV);
assert.deepEqual(effortLevels("codex","",undefined,false), LV.slice(0,-1));
S = {me:"mac", efforts:{codex:{"gpt-6.3-astra":LV}}, global:{}, defaults:{}};   // 本机打开：只有顶层的
assert.deepEqual(effortLevels("codex","gpt-6.3-astra",undefined,true), LV);
S = {me:"mac", global:{}, defaults:{}};                                          // 旧版本：没有
assert.deepEqual(effortLevels("codex","gpt-6.3-astra",undefined,true), EFFORTS.codex);
"""
        subprocess.run(["node", "-"], input=code + script, text=True, check=True)
