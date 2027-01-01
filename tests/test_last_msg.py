"""个人空间的群聊在消息列表里显示最后一条消息（#1144）。"""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ccim import agents, board, people, registry

HTML = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")


class LastSayTests(unittest.TestCase):
    def test_latest_by_finish_time(self):
        rows = [{"type": "user", "text": "大家看看", "at": 1},
                {"type": "mention", "id": "a", "agent": "x", "agent_name": "小王", "state": "done", "text": "**看完了**", "at": 1, "done_at": 9},
                {"type": "answer", "text": "我先说", "at": 5}]
        self.assertEqual(board.last_say(rows), {"text": "看完了", "agent": "x", "name": "小王"})
        rows.append({"type": "user", "text": "> 看完了\n\n好", "at": 10})
        self.assertEqual(board.last_say(rows), {"text": "好"})

    def test_skips_what_nobody_said(self):
        rows = [{"type": "answer", "text": "早", "at": 1},
                {"type": "user", "text": "定时提示", "sched": "日报", "at": 2},
                {"type": "mention", "state": "queued", "agent": "x", "at": 3},
                {"type": "mention", "state": "done", "pass": True, "text": "", "agent": "x", "at": 3, "done_at": 4},
                {"type": "note", "text": "重启好了", "at": 5}, {"type": "answer", "text": "", "at": 6}]
        self.assertEqual(board.last_say(rows), {"text": "早", "host": True})
        self.assertIsNone(board.last_say([]))

    def test_files_and_mentions(self):
        say = lambda **r: board.last_say([dict(r, at=1)])["text"]
        self.assertEqual(say(type="user", text="", files=[{"name": "a.PNG"}]), "[图片]")
        self.assertEqual(say(type="file", name="报价.xlsx"), "[文件] 报价.xlsx")
        self.assertEqual(say(type="chatlog", title="设计群", text="一大段"), "[聊天记录] 设计群")
        self.assertEqual(say(type="user", text="看下", to=["x"], names={"x": "小王"}), "@小王 看下")
        self.assertEqual(say(type="user", text="@小王 看下", to=["x"], names={"x": "小王"}), "@小王 看下")
        self.assertEqual(say(type="user", text="都说说", to=["x"], names={"x": "小王"}, free=True), "都说说")

    def test_plain_text(self):
        self.assertEqual(board.say_text("## 结论\n- 用 `git_repo`，见 [PR](https://x/1)\n```py\nx = 1\n```"), "结论 - 用 git_repo，见 PR x = 1")
        self.assertEqual(board.say_text("> 只有引用"), "> 只有引用")
        self.assertEqual(len(board.say_text("长" * 500)), 120)


class RowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = os.path.realpath(self.tmp.name)
        for p in (patch.object(registry, "HOME", os.path.join(home, ".ccim")),
                  patch.object(registry, "REG", os.path.join(home, ".ccim", "registry.json")),
                  patch.dict(os.environ, {"HOME": home})):
            p.start()
            self.addCleanup(p.stop)
        from ccim import platform
        h = os.path.join(home, ".ccim", "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18979}
        pf = self.pf = platform.Platform(h, entry)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        self.boss = agents.create(name="群主")["id"]
        self.mate = agents.create(name="成员")["id"]

    def test_group_row(self):
        pf = self.pf
        g = pf.new_chat(agent=self.boss, space={"name": "群", "members": [self.mate], "icon": 0})
        a = pf.new_chat(agent=self.boss, space={})
        pf.channel.logs.append(a, {"type": "user", "text": "单聊"})
        row = lambda c: next(r for r in pf.inbox_rows()["rows"] if r["id"] == c)
        self.assertIsNone(row(g)["last_msg"])
        self.assertNotIn("last_msg", row(a))
        add = lambda **r: pf.channel.logs.append(g, r)
        add(type="user", text="开工", person={"id": people.OWNER, "name": "我"})
        self.assertEqual(row(g)["last_msg"], {"agent": "", "name": "", "text": "开工"})
        add(type="user", text="收到", person={"id": "a1", "name": "小林"})
        self.assertEqual(row(g)["last_msg"], {"agent": "", "name": "小林", "text": "收到"})
        add(type="answer", text="我来安排")
        self.assertEqual(row(g)["last_msg"], {"agent": self.boss, "name": "群主", "text": "我来安排"})
        add(type="mention", id="u:1", agent=self.mate, state="done", text="做完了")
        self.assertEqual(row(g)["last_msg"]["name"], "成员")
        self.assertEqual(pf.chat_view(g)["last_msg"], row(g)["last_msg"])     # 推送的那一行也带着，列表跟着更新

    def test_invited_sees_nothing(self):
        pf = self.pf
        g = pf.new_chat(agent=self.boss, space={"name": "群", "members": [self.mate], "icon": 0})
        with patch.object(people, "state_of", lambda *a: "invited"):
            self.assertNotIn("last_msg", people.attention(pf, g, "a1", {"id": g, "last_msg": {"text": "x"}}))


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class WebTests(unittest.TestCase):
    def test_preview(self):
        i = HTML.index("function imPreview(c)")
        script = HTML[i:HTML.index("\n}\n", i) + 3] + r"""
const assert = require("node:assert/strict");
const working = c => !!c.busy, imGroup = c => !!c.members, agentOf = id => id === "x" ? {name: "新名字"} : undefined;
const g = {members: ["x"], brief: "进度摘要", ask: "问"};
assert.equal(imPreview({...g, last_msg: {agent: "x", name: "旧名字", text: "好了"}}), "新名字: 好了");
assert.equal(imPreview({...g, last_msg: {agent: "gone", name: "旧名字", text: "好了"}}), "旧名字: 好了");
assert.equal(imPreview({...g, busy: true, last_msg: {agent: "", name: "", text: "开工"}}), "开工");
assert.equal(imPreview(g), "进度摘要");
assert.equal(imPreview({brief: "进度摘要", last_msg: {text: "x"}}), "进度摘要");
"""
        subprocess.run(["node", "-"], input=script, text=True, check=True)


if __name__ == "__main__":
    unittest.main()
