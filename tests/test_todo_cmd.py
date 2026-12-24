"""/todo 命令（#746）：加到最前 / 最后、Agent 的 add_todo 工具（来源记外层对话、访客不给）、/todo 交给 Agent 时带上说明。不跑真实对话。"""
import asyncio
import os
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ccim import progress, registry, space

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # 引用别的测试文件：按模块名跑、按目录发现都要找得到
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
        space.todo_add(None, "二")                      # 新加的默认排在最前面
        time.sleep(0.01)
        space.todo_add(None, "三")
        self.assertEqual(queue(), ["三", "二", "一"])
        space.todo_add(None, "末尾", first=False)       # /todo 说了「放最后」
        self.assertEqual(queue(), ["三", "二", "一", "末尾"])
        space.todo_set(None, a["id"], defer=True)        # 延后的排到后面，再加的照样在所有没做完的前面
        time.sleep(0.01)
        space.todo_add(None, "顶")
        self.assertEqual(queue(), ["顶", "三", "二", "末尾", "一"])
        r = space.todo_chat(None, "c9", True, {"title": "对话"})   # 对话列表「加到待办」也排最前
        self.assertEqual(queue()[0], "对话")

    def test_first_when_empty(self):
        done = space.todo_add(None, "做完的")["item"]
        space.todo_set(None, done["id"], done=True)
        item = space.todo_add(None, "第一件", first=True)["item"]
        self.assertNotIn("q", item)                      # 没有别的没做完的：不用特意排

    def test_parse(self):
        self.assertEqual(space.todo_parse("给客户回电话"), ("给客户回电话", True))          # 默认排第一
        self.assertEqual(space.todo_parse("放最前面 给客户回电话"), ("给客户回电话", True))
        self.assertEqual(space.todo_parse("周五前发报价，追加到最后"), ("周五前发报价", False))
        self.assertEqual(space.todo_parse("放最后 整理发票"), ("整理发票", False))
        self.assertEqual(space.todo_parse("第一季度报表"), ("第一季度报表", True))        # 内容里的「第一」不动

    def test_cmd(self):
        self.assertIsNone(space.todo_cmd(None, "/today 不是"))
        self.assertIsNone(space.todo_cmd(None, "帮我记个待办"))
        with self.assertRaises(space.Problem):
            space.todo_cmd(None, "/todo")
        with self.assertRaises(space.Problem):
            space.todo_cmd("guest-1", "/todo 买牛奶")
        space.todo_cmd(None, "/todo 买牛奶")
        r = space.todo_cmd(None, "/todo 放到最后 交房租", {"chat": "c1", "title": "t"})
        self.assertFalse(r["first"])
        self.assertEqual(r["item"]["src"]["via"], "cmd")
        self.assertEqual(r["item"]["src"]["msg"], space.card_id(r["item"]["id"]))   # 「打开对话」滚到留在对话里的卡片
        r = space.todo_cmd(None, "> 引用的话\n\n/todo", None)        # 只引用了别的消息：加的就是引用的那件
        self.assertEqual(r["item"]["text"], "引用的话")
        self.assertEqual(queue(), ["引用的话", "买牛奶", "交房租"])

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
        r = self.call(tools["add_todo"], {"text": "改标题", "position": "last"})
        self.assertIn("最后", r["content"][0]["text"])
        r = self.call(tools["add_todo"], {"text": "先发报价"})                 # 默认排第一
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

    def test_send_adds_directly(self):
        """网页、接口里发 /todo：直接加到待办，不交给 Agent，对话里只留一张待办卡片。"""
        from ccim import platform
        pf = self.pf
        cid = pf.call(pf.new_chat, agent=self.main_agent, title="随手")
        r = platform.send(pf, cid, "/todo 周五前给客户发报价", [])
        self.assertTrue(r["first"])
        self.assertEqual(r["item"]["src"]["chat"], cid)
        self.assertEqual(queue()[0], "周五前给客户发报价")
        self.assertFalse(any(x.get("type") == "user" for x in pf.channel.logs.read(cid)))
        card = [x for x in pf.channel.logs.read(cid) if x.get("type") == "todo"]   # 对话里留一张待办卡片，滚得到
        self.assertEqual([(x["id"], x["text"]) for x in card], [(r["item"]["src"]["msg"], "周五前给客户发报价")])


class TodoViaToolTests(unittest.TestCase):
    def test_chat_done_keeps_tool_todos(self):
        import tempfile
        from unittest import mock
        with tempfile.TemporaryDirectory() as h, mock.patch.object(space.registry, "HOME", h):
            space.todo_add(None, "买牛奶", {"chat": "c1", "title": "t", "via": "tool"})
            r = space.todo_chat(None, "c1", True, {"title": "t"})
            self.assertEqual(r["item"]["text"], "t")          # 对话自己的待办照常能加
            r = space.todo_chat(None, "c1", False)
            self.assertEqual(len(r["ids"]), 1)                  # 只勾掉对话自己的那条
            left = [t for t in space._read(None)["todos"] if not t.get("done")]
            self.assertEqual([t["text"] for t in left], ["买牛奶"])


if __name__ == "__main__":
    unittest.main()
