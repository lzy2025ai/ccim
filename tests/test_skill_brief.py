"""Codex、DSH、ACP 底座也能看到平台 Skill（#955）：清单范围、什么时候给、历史里去掉说明；不碰真实主目录。"""
import asyncio
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from ccim import acp, agents, codex, dsh, history, registry, skills


class SkillBriefTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = self.home = os.path.realpath(self.tmp.name)
        for p in (patch.object(registry, "HOME", os.path.join(home, ".ccim")),
                  patch.object(registry, "REG", os.path.join(home, ".ccim", "registry.json")),
                  patch.dict(os.environ, {"HOME": home})):
            p.start()
            self.addCleanup(p.stop)
        self.a = agents.create(name="管家")["id"]
        self.b = agents.create(name="写作")["id"]

    def add(self, name, desc=None, **k):
        d = os.path.join(self.home, "src", name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "SKILL.md"), "w", encoding="utf-8") as f:
            f.write(f"---\nname: {name}\ndescription: {desc or name + ' 的说明'}\n---\n正文")
        skills.import_path(d, **k)

    def chat(self, cls=codex.CodexChat, aid=None, state=None):
        state = {} if state is None else state

        class B:
            path, entry = self.home, {"agent_id": aid, "role": "你管家务"}
            channel = type("C", (), {"name": "fake", "label": "测试", "style": "简单"})()
            def saved(self, cid): return dict(state)
            def save(self, cid, **kw): state.update(kw)

        c = cls.__new__(cls)
        c.b, c.chat_id, c.chat_type, c.session_id, c.as_fence = B(), "c", "p2p", state.get("sid"), None
        return c, state

    def test_scope_same_as_plugin(self):
        self.add("all")
        self.add("mine", agents=[self.a])
        self.add("off")
        skills.set_disabled("off", True)
        for aid, want in ((self.a, {"all", "mine"}), (self.b, {"all"}), (None, {"all"})):
            agent = agents.get(aid) if aid else None
            text = skills.brief(agent)
            self.assertEqual({n for n in ("all", "mine", "off") if f"- {n}：" in text}, want)
            self.assertEqual(set(os.listdir(os.path.join(skills.plugin_for(agent), "skills"))), want)
        path = skills.brief(None).rsplit("（", 1)[1].rstrip("）")
        self.assertTrue(os.path.isfile(path))                  # 给的位置真能读到

    def test_long_desc(self):
        self.add("long", "字" * 2000)
        self.assertLess(len(skills.brief()), 1200)

    def test_every_base_new_chat(self):
        self.add("wechat")
        for cls in (codex.CodexChat, dsh.DshChat, acp.AcpChat):
            text = self.chat(cls, self.a)[0]._opening("看下微信", True)
            self.assertIn("- wechat：", text)
            self.assertIn("你管家务", text)
            self.assertTrue(text.endswith(history.NOTE_DONE + "看下微信"))

    def test_codex_both_ways_of_running(self):
        """app-server 和 exec 两种跑法（#1057）交给 Codex 的话都带着清单。"""
        self.add("one")
        for ver, run in (((99,), "_run_app"), ((0,), "_run_exec")):
            c, _ = self.chat(aid=self.a)
            c.fork_from = c.fork_at = None
            got = []

            async def fake(t, exe, prompt, guest, env):
                got.append(prompt)
                return None, None, False

            async def nothing(*a, **k):
                pass
            c._to_model = lambda p: asyncio.sleep(0, "in English")
            c._tick = c._context = c._finish = nothing
            c._guest, c.ccim_env = lambda: None, lambda: {}
            setattr(c, run, fake)
            with patch.object(codex, "find_codex", lambda: "/x/codex"), patch.object(codex, "_version", lambda _: ver), \
                    patch.object(codex, "_tools_ready", nothing):
                asyncio.run(c._turn_inner("你好", None))
            self.assertIn("- one：", got[0], run)
            self.assertTrue(got[0].endswith(history.NOTE_DONE + "in English"), run)   # 译过的是用户的话

    def test_resume_only_when_changed(self):
        self.add("one")
        c, state = self.chat(aid=self.a, state={"sid": "s1"})
        self.assertIn("- one：", c._opening("旧对话", False))    # 以前没给过
        self.assertIn("- one：", c._opening("上次没答出来", False))
        c._opened()
        self.assertEqual(c._opening("接着聊", False), "接着聊")
        self.add("two")
        self.assertIn("- two：", c._opening("又装了一个", False))
        c._opened()
        c.session_id = None                                    # 分叉：还没有自己的会话编号
        self.assertIn("- two：", c._opening("分叉", False))
        c.session_id = "s1"
        skills.delete("one"), skills.delete("two")
        self.assertIn("作废", c._opening("都删了", False))
        c._opened()
        self.assertEqual(c._opening("接着聊", False), "接着聊")

    def test_no_skills(self):
        c, _ = self.chat(state={"sid": "s1"})
        self.assertEqual(c._opening("你好", False), "你好")
        self.assertNotIn("平台 Skill\n", c._opening("你好", True))

    def test_codex_history_drops_note(self):
        self.add("one")
        c, _ = self.chat(aid=self.a)
        p = os.path.join(self.home, "r.jsonl")
        with open(p, "w", encoding="utf-8") as f:
            for text in (c._opening("第一句", True), "第二句"):
                f.write(json.dumps({"type": "event_msg", "timestamp": "2026-12-25T00:00:00Z", "payload": {
                    "type": "item_completed", "item": {"type": "UserMessage", "content": [{"type": "text", "text": text}]}}}) + "\n")
        with patch.object(history, "codex_file", lambda _: p):
            self.assertEqual([r["text"] for r in history.codex("x")], ["第一句", "第二句"])


if __name__ == "__main__":
    unittest.main()
