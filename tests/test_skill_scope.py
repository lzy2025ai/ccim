"""平台 Skill 只给指定的 Agent 用（#843）：挂载、改范围、重新交、同步都带着范围；不碰真实主目录。"""
import asyncio
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ccim import agents, registry, skills


class SkillScopeTests(unittest.TestCase):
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

    def src(self, name, body="正文"):
        d = os.path.join(self.home, "src", name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "SKILL.md"), "w", encoding="utf-8") as f:
            f.write(f"---\nname: {name}\ndescription: {name} 的说明\n---\n{body}")
        return d

    def mounted(self, aid):
        view = skills.plugin_for(agents.get(aid) if aid else None)
        return set(os.listdir(os.path.join(view, "skills"))) if view else set()

    def test_scope_mount(self):
        skills.import_path(self.src("all"))
        skills.import_path(self.src("mine"), agents=[self.a])
        self.assertEqual(self.mounted(self.a), {"all", "mine"})
        self.assertEqual(self.mounted(self.b), {"all"})
        self.assertEqual(self.mounted(None), {"all"})          # 临时对话只挂全平台的
        skills.set_agents("mine", [self.a, self.b])
        self.assertEqual(self.mounted(self.b), {"all", "mine"})
        skills.set_agents("mine", [])
        self.assertNotIn("agents", skills._read_meta("mine"))

    def test_scope_kept(self):
        """重新导入、助手改文件、网页改文件都不丢范围；同步过去的也带着。"""
        skills.import_path(self.src("mine"), agents=[self.a])
        skills.import_path(self.src("mine", "新正文"))
        skills.write_any("mine", "notes.md", "x")
        self.assertEqual(skills._read_meta("mine")["agents"], [self.a])
        blob = skills.export(["mine"])
        with patch.object(registry, "HOME", os.path.join(self.home, "other")):
            skills.apply(blob, [], {})
            self.assertEqual(skills._read_meta("mine")["agents"], [self.a])

    def test_share_tool(self):
        from ccim import session
        asks = []

        async def ask(*a):
            asks.append(a[2])
            from claude_agent_sdk import PermissionResultAllow
            return PermissionResultAllow()

        def tool_for(aid, path):
            b = SimpleNamespace(entry={"agent_id": aid}, path=path, approvals=SimpleNamespace(ask=ask), channel=SimpleNamespace())
            t = session._skill_sync(SimpleNamespace(b=b, chat_id="c1"), lambda x: {"content": [{"type": "text", "text": x}]})
            return lambda **kw: asyncio.run(t.handler(kw))

        proj = os.path.join(self.home, "proj")
        os.makedirs(os.path.join(proj, ".claude", "skills"))
        d = self.src("time")
        r = tool_for(self.a, proj)(path=d)
        self.assertFalse(r.get("is_error"), r)
        self.assertEqual(skills._read_meta("time")["agents"], [self.a])
        self.assertEqual(asks, [])                              # 只给自己的新 Skill 不用确认
        r = tool_for(self.b, proj)(path=d)                      # 别的 Agent 交同名的：拒绝
        self.assertTrue(r.get("is_error"))
        self.assertIn("管家", r["content"][0]["text"])
        r = tool_for(None, proj)(path=d)                        # 临时对话不能只给自己
        self.assertTrue(r.get("is_error"))
        os.symlink(d, os.path.join(proj, ".claude", "skills", "time"))
        r = tool_for(self.a, proj)(path=d, scope="platform")    # 改成全平台：要确认，提示工作目录里还有一份
        self.assertFalse(r.get("is_error"), r)
        self.assertEqual(len(asks), 1)
        self.assertNotIn("agents", skills._read_meta("time"))
        self.assertIn(os.path.join(proj, ".claude", "skills", "time"), r["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
