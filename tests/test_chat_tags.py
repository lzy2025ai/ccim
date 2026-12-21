"""对话标签（#880）：打标签、按标签取对话、未分类、改名 / 合并 / 删除、自动打标签。不碰真实主目录。"""
import asyncio
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from ccim import agents, board, registry, share
from ccim import tags as tags_mod


class ChatTagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = os.path.realpath(self.tmp.name)
        ps = [patch.object(registry, "HOME", os.path.join(home, ".ccim")),
              patch.object(registry, "REG", os.path.join(home, ".ccim", "registry.json")),
              patch.dict(os.environ, {"HOME": home})]
        for p in ps:
            p.start()
            self.addCleanup(p.stop)
        from ccim import platform
        h = os.path.join(home, ".ccim", "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18981}
        pf = self.pf = platform.Platform(h, entry)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        pf.channel.events.tag = lambda ev: share.tag(pf, ev)
        pf.loop = asyncio.new_event_loop()
        threading.Thread(target=pf.loop.run_forever, daemon=True).start()
        self.addCleanup(pf.loop.call_soon_threadsafe, pf.loop.stop)
        self.aid = agents.create(name="写代码的")["id"]

    def chat(self, text, agent=None):
        cid = self.pf.call(self.pf.new_chat, agent=agent)
        at = time.time()
        self.pf.channel.logs.append(cid, {"type": "user", "id": "u1", "text": text, "at": at})
        self.pf.channel.logs.append(cid, {"type": "answer", "text": "好的", "at": at + 1})
        chats = self.pf.chats()
        chats[cid].update(title=text, last_active=time.strftime("%Y-%m-%d %H:%M:%S"))
        self.pf.store.write(chats)
        return cid

    def ids(self, tag, q=""):
        return [r["id"] for r in self.pf.chat_page(tag=tag, q=q)["rows"]]

    def test_clean(self):
        self.assertEqual(tags_mod.clean("  #调研 "), "调研")
        self.assertEqual(tags_mod.clean("＃技术  问题"), "技术 问题")
        self.assertEqual(tags_mod.clean("*"), "")
        self.assertEqual(tags_mod.clean_list(["#写作", "写作", "", "兴趣"]), ["写作", "兴趣"])

    def test_mark_and_filter(self):
        a, b, c = self.chat("Orca 是什么"), self.chat("f-string 报错"), self.chat("房贷怎么算")
        g = self.chat("Agent 里的调研", agent=self.aid)
        self.pf.call(self.pf.mark_chat, a, {"tags": ["#调研"]})
        self.pf.call(self.pf.mark_chat, b, {"tags": ["技术问题", "调研"]})
        self.pf.call(self.pf.mark_chat, g, {"tags": ["调研"]})
        self.assertEqual(self.pf.meta(b)["tags"], ["技术问题", "调研"])
        self.assertTrue(self.pf.meta(b)["tags_set"])
        self.assertEqual(self.pf.chat_view(a)["tags"], ["调研"])
        # 用了新名字就记进这台电脑的标签列表
        self.assertEqual(tags_mod.vocab(), ["调研", "技术问题"])
        # 和 Agent 的对话也算进标签里
        self.assertEqual(set(self.ids("调研")), {a, b, g})
        self.assertEqual(self.ids("调研", q="orca"), [a])
        # 未分类：只看「对话」列表里没打标签的
        self.assertEqual(self.ids(tags_mod.NONE), [c])
        # 已完成的排在后面
        self.pf.call(self.pf.mark_chat, a, {"archived": True})
        self.assertEqual(self.ids("调研")[-1], a)
        # 清空标签
        self.pf.call(self.pf.mark_chat, b, {"tags": []})
        self.assertNotIn("tags", self.pf.meta(b))
        self.assertIn(b, self.ids(tags_mod.NONE))

    def test_rename_merge_delete(self):
        a, b = self.chat("一"), self.chat("二")
        self.pf.call(self.pf.mark_chat, a, {"tags": ["调研", "写作"]})
        self.pf.call(self.pf.mark_chat, b, {"tags": ["研究"]})
        self.pf.call(tags_mod.edit, self.pf, "add", "#生活")
        self.assertEqual(tags_mod.vocab(), ["调研", "写作", "研究", "生活"])
        self.pf.call(tags_mod.edit, self.pf, "rename", "写作", "公众号")
        self.assertEqual(self.pf.meta(a)["tags"], ["调研", "公众号"])
        self.assertEqual(tags_mod.vocab(), ["调研", "公众号", "研究", "生活"])
        self.pf.call(tags_mod.edit, self.pf, "merge", "研究", "调研")       # 合并到已有的
        self.assertEqual(self.pf.meta(b)["tags"], ["调研"])
        self.assertEqual(tags_mod.vocab(), ["调研", "公众号", "生活"])
        counts = {t["name"]: t["count"] for t in self.pf.tag_counts()["tags"]}
        self.assertEqual(counts, {"调研": 2, "公众号": 1, "生活": 0})
        self.pf.call(tags_mod.edit, self.pf, "delete", "调研")
        self.assertEqual(self.pf.meta(a)["tags"], ["公众号"])
        self.assertNotIn("tags", self.pf.meta(b))
        self.assertEqual(tags_mod.vocab(), ["公众号", "生活"])

    def test_external_chat_tags_in_marks(self):
        self.pf.call(self.pf.mark_chat, "x:abc", {"tags": ["兴趣"]})
        marks = registry.read_state(self.pf.home).get("marks") or {}
        self.assertEqual(marks["x:abc"]["tags"], ["兴趣"])
        self.pf.call(tags_mod.edit, self.pf, "rename", "兴趣", "爱好")
        marks = registry.read_state(self.pf.home).get("marks") or {}
        self.assertEqual(marks["x:abc"]["tags"], ["爱好"])

    def run_brief(self, cid, pick):
        got = []

        async def fake(user, answer, first=None, tags=None):
            got.append(tags)
            return "进度", "标题", pick

        with patch.object(board, "make_brief", fake):
            asyncio.run_coroutine_threadsafe(board.refresh_brief(self.pf, cid), self.pf.loop).result(10)
        return got

    def test_auto_tags(self):
        tags_mod.edit(self.pf, "add", "技术问题")
        tags_mod.edit(self.pf, "add", "兴趣")
        a = self.chat("Python 报错")
        # 开关关着：不给模型标签，也不打
        self.assertEqual(self.run_brief(a, "技术问题"), [None])
        self.assertNotIn("tags", self.pf.meta(a))
        tags_mod.set_auto(True)
        self.assertEqual(self.run_brief(a, "技术问题"), [["技术问题", "兴趣"]])
        self.assertEqual(self.pf.meta(a)["tags"], ["技术问题"])
        self.assertTrue(self.pf.meta(a)["tags_auto"])
        # 手动改过的不再自动改
        self.pf.call(self.pf.mark_chat, a, {"tags": ["兴趣"]})
        self.assertEqual(self.run_brief(a, "技术问题"), [None])
        self.assertEqual(self.pf.meta(a)["tags"], ["兴趣"])

    def test_make_brief_parses_tag(self):
        from claude_agent_sdk import AssistantMessage, TextBlock
        seen = {}

        async def fake_query(prompt, options):
            seen["prompt"] = prompt
            yield AssistantMessage(content=[TextBlock(text="进度：在查原因\n标签：#技术问题")], model="x")

        with patch("claude_agent_sdk.query", fake_query):
            out = asyncio.run(board.make_brief("问", "答", None, ["技术问题", "兴趣"]))
            self.assertEqual(out, ("在查原因", None, "技术问题"))
            self.assertIn("标签：", seen["prompt"])
            self.assertNotIn("标题：", seen["prompt"])
            # 挑了列表外的不算
            out = asyncio.run(board.make_brief("问", "答", "开头", ["兴趣"]))
            self.assertIsNone(out[2])
            self.assertIn("标题：", seen["prompt"])


if __name__ == "__main__":
    unittest.main()
