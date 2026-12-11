"""/todo 命令（#746）：加到最前 / 最后、Agent 的 add_todo 工具（来源记外层对话、访客不给）、/todo 交给 Agent 时带上说明。不跑真实对话。"""
import asyncio
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ccim import progress, registry, space

import test_side_mention


def queue(acct=None):
    """任务面板里待办的顺序：没做完的按 q（没有就用 at）从早到晚（和网页 tdQueue 一样）。"""
    ts = [t for t in space.view(acct)["todos"] if not t.get("done")]
    return [t["text"] for t in sorted(ts, key=lambda t: t.get("q") or t.get("at") or 0)]


class SpaceFirstTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = patch.object(registry, "HOME", os.path.join(self.tmp.name, ".ccim"))
        p.start()
        self.addCleanup(p.stop)

    def test_first_and_last(self):
        a = space.todo_add(None, "一")["item"]
        time.sleep(0.01)
        space.todo_add(None, "二")
        time.sleep(0.01)
        space.todo_add(None, "三")                      # 默认追加到最后
        self.assertEqual(queue(), ["一", "二", "三"])
        space.todo_add(None, "急事", first=True)
        self.assertEqual(queue(), ["急事", "一", "二", "三"])
        space.todo_add(None, "更急", first=True)
        self.assertEqual(queue(), ["更急", "急事", "一", "二", "三"])
        space.todo_set(None, a["id"], defer=True)        # 延后的排到后面，再加最前的照样在所有没做完的前面
        time.sleep(0.01)
        space.todo_add(None, "最后")
        self.assertEqual(queue(), ["更急", "急事", "二", "三", "一", "最后"])
        space.todo_add(None, "顶", first=True)
        self.assertEqual(queue()[0], "顶")

    def test_first_when_empty(self):
        done = space.todo_add(None, "做完的")["item"]
        space.todo_set(None, done["id"], done=True)
        item = space.todo_add(None, "第一件", first=True)["item"]
        self.assertNotIn("q", item)                      # 没有别的没做完的：不用特意排

    def test_prompt(self):
        self.assertIsNone(space.todo_prompt("/today 不是"))
        self.assertIsNone(space.todo_prompt("帮我记个待办"))
        self.assertEqual(space.todo_prompt("/todo"), "")
        self.assertEqual(space.todo_prompt("/todo   "), "")
        p = space.todo_prompt("/todo 放最前面 给客户回电话")
        self.assertTrue(p.startswith("放最前面 给客户回电话\n\n"))
        self.assertIn("add_todo", p)
        self.assertIn("不要问用户", p)

    def test_progress_line(self):
        self.assertEqual(progress.describe_tool("mcp__ccim__add_todo", {"text": "买牛奶"}), "加到待办：买牛奶")
        self.assertEqual(progress.describe_tool("add_todo", {"text": "买牛奶"}), "加到待办：买牛奶")   # Codex 没有前缀


class TodoToolTests(unittest.TestCase):
    setUp = test_side_mention.SideMentionTests.setUp
    group = test_side_mention.SideMentionTests.group

    def tool(self, cid, entry=None):
        async def go():
            b = self.real_bridge(cid)
            if entry:
                b.entry.update(entry)
            chat = b.chat(cid, "p2p")
            return {t.name: t for t in chat._tool_list()}
        return asyncio.run_coroutine_threadsafe(go(), self.pf.loop).result(20)

    def call(self, t, args):
        return asyncio.run_coroutine_threadsafe(t.handler(args), self.pf.loop).result(20)

    def test_tool(self):
        pf = self.pf
        main = self.group()
        tools = self.tool(main)
        self.assertIn("add_todo", tools)
        r = self.call(tools["add_todo"], {"text": "改标题"})
        self.assertIn("最后", r["content"][0]["text"])
        r = self.call(tools["add_todo"], {"text": "先发报价", "position": "first"})
        self.assertIn("最前面", r["content"][0]["text"])
        self.assertEqual(queue(), ["先发报价", "改标题"])
        item = space.view(None)["todos"][0]
        self.assertEqual(item["src"]["chat"], main)
        self.assertEqual(item["src"]["title"], "写公众号")
        self.assertEqual(item["src"]["agent"], self.main_agent)
        self.assertTrue(self.call(tools["add_todo"], {"text": "  "}).get("is_error"))
        # 侧边对话里加的：来源记主对话
        side = pf.run(pf.side_chat(main))
        self.call(self.tool(side)["add_todo"], {"text": "侧边说的"})
        t = next(x for x in space.view(None)["todos"] if x["text"] == "侧边说的")
        self.assertEqual(t["src"]["chat"], main)
        # 借给访客的 Agent 不给
        self.assertNotIn("add_todo", self.tool(pf.call(pf.new_chat, agent=self.helper, title="x"), {"lent": True}))

    def test_send_passes_note(self):
        """网页里发 /todo：去掉命令、带上说明交给 Agent；记录里还是用户的原话。"""
        pf = self.pf
        cid = pf.call(pf.new_chat, agent=self.main_agent, title="随手")
        got = []

        async def on_message(inc):
            got.append(inc.text)
        pf._bridge = lambda c: SimpleNamespace(entry={}, chats={}, on_message=on_message)
        asyncio.run_coroutine_threadsafe(pf.send(cid, "/todo 放最前面 周五前给客户发报价"), pf.loop).result(20)
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0].endswith(space.todo_note()))
        self.assertIn("放最前面 周五前给客户发报价", got[0])
        self.assertFalse(got[0].startswith("/"))                 # 不能还是 / 开头：Claude Code 会当成同名的 Skill、命令
        log = pf.channel.logs.read(cid)
        self.assertEqual(log[-1]["text"], "/todo 放最前面 周五前给客户发报价")

    def test_check(self):
        from ccim import platform
        platform.todo_check("你好", [], None)
        platform.todo_check("/todo 买牛奶", [], None)
        platform.todo_check("> 引用的话\n\n/todo", [], None)          # 引用了别的消息：加的就是引用的那件
        with self.assertRaises(platform.Problem):
            platform.todo_check("/todo", [], None)
        with self.assertRaises(platform.Problem):
            platform.todo_check("/todo 买牛奶", [], "guest-1")        # 共享电脑上的访客


if __name__ == "__main__":
    unittest.main()


class TodoViaToolTests(unittest.TestCase):
    def test_chat_done_keeps_tool_todos(self):
        import tempfile
        from unittest import mock
        from ccim import space
        with tempfile.TemporaryDirectory() as h, mock.patch.object(space.registry, "HOME", h):
            space.todo_add(None, "买牛奶", {"chat": "c1", "title": "t", "via": "tool"})
            r = space.todo_chat(None, "c1", True, {"title": "t"})
            self.assertEqual(r["item"]["text"], "t")          # 对话自己的待办照常能加
            r = space.todo_chat(None, "c1", False)
            self.assertEqual(len(r["ids"]), 1)                  # 只勾掉对话自己的那条
            left = [t for t in space._read(None)["todos"] if not t.get("done")]
            self.assertEqual([t["text"] for t in left], ["买牛奶"])
