"""从 ccim 选的极速真的传到了 Codex（#1120）：真实的 Bridge → CodexChat → Codex，模型接口换成本地的假服务，
看请求里的 service_tier。本机没装 Codex 时跳过。"""
import asyncio, json, os, unittest
from unittest import mock

from ccim import codex as cx
from ccim.bridge import Bridge
from ccim.channels.base import Incoming
from tests.test_acp import FakeChannel
from tests import test_codex_effort_e2e as base
from tests.test_codex_effort_e2e import FakeResponses, LEVELS


class CodexFastE2E(base.CodexEffortE2E):
    test_effort_reaches_codex = test_stop_persistent = None   # 只借它的假服务和临时目录

    def setUp(self):
        super().setUp()
        with open(os.path.join(self.tmp, "codex", "models_cache.json"), "w") as f:
            json.dump({"models": [{"slug": "gpt-6.3-astra", "visibility": "list",
                                   "supported_reasoning_levels": [{"effort": e} for e in LEVELS],
                                   "service_tiers": [{"id": "priority", "name": "Fast", "description": "2x"}],
                                   "additional_speed_tiers": ["fast"]}]}, f)

    def test_fast_reaches_codex(self):
        async def go():
            proj = os.path.join(self.tmp, "proj")
            os.makedirs(proj)
            b = Bridge(proj, {"agent": "codex", "channel": "feishu", "owner_open_id": "u"})
            b.attach(FakeChannel())
            ended = asyncio.Event()
            orig = cx.CodexChat._finish

            async def fin(chat, t, result, error, reply_to):
                self.results.append(error)
                await orig(chat, t, result, error, reply_to)
                ended.set()
            n = 0

            async def send(cid, text, turn):
                nonlocal n
                n += 1
                ended.clear()
                await b.on_message(Incoming(chat_id=cid, chat_type="p2p", sender_id="u", message_id=f"in{n}", text=text))
                if turn:
                    await asyncio.wait_for(ended.wait(), 120)
            with mock.patch.object(cx.CodexChat, "_finish", fin):
                await send("on", "/fast 开", False)
                await send("on", "说一句：on", True)
                await send("on", "/fast 关", False)
                await send("on", "说一句：off", True)       # 接着聊：关掉后真的回到标准
                await send("plain", "说一句：plain", True)

        self.results = []
        asyncio.run(go())
        self.assertEqual(self.results, [None] * 3)
        bodies = {}
        for raw in FakeResponses.seen:
            for k in ("on", "off", "plain"):
                if f"说一句：{k}" in raw and f"说一句：{'off' if k == 'on' else '~'}" not in raw:
                    bodies[k] = json.loads(raw)
        self.assertEqual(bodies["on"].get("service_tier"), "priority")
        self.assertNotEqual(bodies["off"].get("service_tier"), "priority")
        self.assertNotEqual(bodies["plain"].get("service_tier"), "priority")


if __name__ == "__main__":
    unittest.main()
