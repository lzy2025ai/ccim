"""自动压缩（#686）：到多少压缩用 Claude Code 自带的设置；长对话空闲断开之前先压缩。Claude 是 fake_claude.py，不联网。"""
import asyncio
import os
import types
import unittest
from unittest.mock import patch

from ccim import platform, registry, session
from tests.test_keep_turns import KeepCase


class WindowTests(unittest.TestCase):
    def env(self, conf, meta=None, environ=None):
        c = types.SimpleNamespace(chat_id="w-1", b=types.SimpleNamespace(store=types.SimpleNamespace(read=lambda: {"w-1": meta or {}})))
        c._compact_ok = lambda: session.Chat._compact_ok(c)
        with patch.object(registry, "global_config", lambda: conf), patch.dict(os.environ, environ or {}):
            return session.Chat.compact_env(c).get(session.COMPACT_VAR)

    def test_window(self):
        self.assertEqual(self.env({}), "400000")            # 默认和 Claude Code 新版本一样
        self.assertEqual(self.env({"ctx_auto": "20"}), "200000")
        self.assertEqual(self.env({"ctx_auto": "off"}), "1000000")
        self.assertIsNone(self.env({}, environ={session.COMPACT_VAR: "300000"}))   # 电脑上自己设过的不盖

    def test_apps_opt_in(self):
        self.assertIsNone(self.env({}, {"app": {"id": "x"}}))
        self.assertEqual(self.env({}, {"app": {"id": "x", "features": ["auto_compact"]}}), "400000")

    def test_settings(self):
        got = {}
        with patch.object(registry, "set_global", lambda **kw: got.update(kw)):
            platform.set_ctx_auto("60")
            platform.set_ctx_idle(False)
            self.assertRaises(platform.Problem, platform.set_ctx_auto, "1")
        self.assertEqual(got, {"ctx_auto": "60", "ctx_idle": "off"})


class ShownTests(KeepCase):
    async def test_step(self):
        """做到一半自动压缩：步骤里看得到，连着报几次只算一步。"""
        pf = self.platform()
        await pf.send("c-1", self.script(["squeeze"], ["squeeze"], ["bash", "echo"], ["done", "好了"]))
        r = (await self.until(lambda: self.rows(pf)))[0]
        self.assertEqual((r["steps"][0], len(r["steps"])), (session.COMPACTING, 2))
        await pf.shutdown()


class IdleTests(KeepCase):
    async def idle(self, used=300000, conf=None, **meta):
        """聊一句，放到空闲断开。返回 (平台, 对话)。"""
        p = patch.object(registry, "global_config", lambda: {"keep_turns": "all", **(conf or {})})
        p.start()
        self.addCleanup(p.stop)
        q = patch.object(session, "IDLE", 1)
        q.start()
        self.addCleanup(q.stop)
        pf = self.platform()
        await pf.send("c-1", "你好")
        await self.until(lambda: self.rows(pf) and not self.chat(pf).busy)
        pf._bridge("c-1").save("c-1", ctx={"used": used, "max": 1000000, "pct": 30}, **meta)
        return pf, self.chat(pf)

    async def gone(self, c):
        await self.until(lambda: c.worker.done())

    async def test_long_chat_compacted(self):
        pf, c = await self.idle()
        await self.gone(c)
        self.assertEqual([r["text"] for r in self.rows(pf, "note")], ["有一阵没聊，先压缩了上下文。"])
        self.assertEqual(len(self.rows(pf)), 1)             # 不算新回答
        await pf.send("c-1", "接着聊")
        await self.until(lambda: len(self.rows(pf)) == 2)
        self.assertIn("接着聊", self.rows(pf)[1]["text"])
        await pf.shutdown()

    async def test_left_alone(self):
        """短的、关掉了的、已完成的、定时任务的：照旧直接断开。"""
        for kw in ({"used": 150000}, {"conf": {"ctx_idle": "off"}}, {"archived": True}, {"schedule": "s1"}):
            with self.subTest(kw):
                pf, c = await self.idle(**kw)
                await self.gone(c)
                self.assertEqual(self.rows(pf, "note"), [])
                pf._bridge("c-1").save("c-1", archived=None, schedule=None)
                await pf.shutdown()

    async def test_user_comes_back(self):
        """正压缩着用户又说话了：停下来先回他。"""
        self.touch("slow")
        pf, c = await self.idle()
        await asyncio.sleep(1.5)
        self.assertFalse(c.worker.done())
        await pf.send("c-1", "我回来了")
        r = (await self.until(lambda: self.rows(pf)[1:], 8))[0]
        self.assertIn("我回来了", r["text"])
        self.assertEqual(self.rows(pf, "note"), [])
        os.remove(self.f("slow"))
        await pf.shutdown()


if __name__ == "__main__":
    unittest.main()
