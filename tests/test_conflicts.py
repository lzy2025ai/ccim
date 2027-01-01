"""上线有冲突的一次交给一个 Agent 处理（#1117）：撞在哪、交给谁、不重复交、队列里怎么显示。用临时的 git 仓库，不连 GitHub。"""
import os
import subprocess
import tempfile
import time
import types
import unittest
from unittest.mock import patch

from ccim import agents, conflicts, devpanel, platform, runtime


def missed(pr, why=devpanel.CONFLICT, **kw):
    return dict({"kind": "ship", "req": "r", "pr": pr, "issue": pr + 100, "title": f"需求{pr}", "url": f"u{pr}", "key": str(pr + 100),
                 "state": "missed", "why": why, "at": time.time(), "since": time.time(), "chat": None}, **kw)


class ConflictTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.repo, self.chats, self.sent = os.path.join(t.name, "repo"), {}, []
        self.make_repo(t.name)
        for p in (patch.object(runtime, "_stable", lambda: os.path.join(t.name, "stable")), patch.object(runtime, "_repo", lambda: self.repo),
                  patch.object(runtime, "worktrees", lambda: [(self.repo, "main"), ("/wt/1", "b1")]),
                  patch.object(agents, "all_agents", lambda: ["x", "me"]),
                  patch.object(agents, "get", lambda a: {"x": {"id": "x", "dir": t.name}, "me": {"id": "me", "dir": self.repo}}[a]),
                  patch.object(platform, "send", lambda pf, cid, text, files, hidden=None: self.sent.append((cid, text, hidden)))):
            p.start()
            self.addCleanup(p.stop)
        d = self.d = object.__new__(devpanel.Dev)
        d.cache, d.at, d.job = {"review": [{"pr": n, "issue": n + 100, "branch": f"b{n}"} for n in (1, 2, 3)]}, 0, None
        d._publish, d._kick = lambda: None, lambda: None
        d.pf = types.SimpleNamespace(chats=lambda: self.chats, call=lambda fn, *a, **k: fn(*a, **k), new_chat=self.new_chat)

    def git(self, *a, cwd=None):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd or self.repo, check=True, capture_output=True)

    def write(self, name, text, msg):
        with open(os.path.join(self.repo, name), "w") as f:
            f.write(text)
        self.git("add", name)
        self.git("commit", "-qm", msg)

    def make_repo(self, top):
        """b1 和 main 改了同一行，b2 没有冲突。"""
        bare = os.path.join(top, "origin.git")
        self.git("init", "-q", "--bare", "-b", "main", bare, cwd=top)
        self.git("init", "-q", "-b", "main", self.repo, cwd=top)
        self.git("remote", "add", "origin", bare)
        self.write("说明.md", "一\n", "起步")
        self.write("other.txt", "a\n", "别的")
        for b, name, text in (("b1", "说明.md", "二\n"), ("b2", "new.txt", "n\n"), ("b3", "说明.md", "四\n")):
            self.git("checkout", "-q", "-b", b, "main")
            self.write(name, text, b)
            self.git("checkout", "-q", "main")
        self.write("说明.md", "三\n", "后来改了说明 #9")
        self.write("other.txt", "b\n", "无关的 #10")
        self.git("push", "-q", "origin", "main", "b1", "b2", "b3")

    def new_chat(self, agent=None, title=None):
        cid = f"w-{len(self.chats)}"
        self.chats[cid] = {"agent": agent, "title": title}
        return cid

    def test_hands_over_with_context(self):
        devpanel._save_line([missed(1, chat={"id": "w-old", "title": "当初的对话"}), missed(2)])
        cid = self.d.resolve([1, 2])["chat"]
        self.assertEqual(self.chats[cid]["agent"], "me")        # 工作目录就是代码目录的那个
        (to, text, hidden), = self.sent
        self.assertEqual(to, cid)
        self.assertIn("- #101 需求1\n- #102 需求2", text)
        one, two = hidden.split("## #102")
        self.assertIn("冲突的文件：说明.md", one)               # 中文文件名不转义
        self.assertIn("后来改了说明 #9", one)
        self.assertNotIn("无关的 #10", one)
        self.assertIn("/wt/1", one)
        self.assertIn("w-old", one)
        self.assertIn("已经没有冲突", two)

    def test_not_handed_over_twice(self):
        devpanel._save_line([missed(1), missed(3)])
        cid = self.d.resolve([1])["chat"]
        self.assertEqual(self.d.resolve([1])["chat"], cid)
        self.assertNotEqual(self.d.resolve([1, 3])["chat"], cid)   # 只交还没交过的
        self.assertNotIn("#101", self.sent[1][1])
        self.assertEqual(len(self.sent), 2)
        self.chats.clear()                                        # 对话删了：能重新交
        self.assertIsNone(self.d.line_view()[0]["fix"])

    def test_view(self):
        devpanel._save_line([missed(1), missed(2, why="检查没通过"), missed(3, why="和别的改动有冲突，回到提这个需求的对话让 Agent 处理")])
        cid = self.d.resolve([1])["chat"]
        v = {x["pr"]: x for x in self.d.line_view()}
        self.assertEqual(v[1]["fix"], {"id": cid, "busy": True})   # 刚交出去
        self.assertNotIn("conflict", v[2])
        self.assertTrue(v[3]["conflict"])
        with patch.object(conflicts, "STARTING", 0):
            self.assertFalse(self.d.line_view()[0]["fix"]["busy"])
            self.chats[cid]["busy"] = True
            self.assertTrue(self.d.line_view()[0]["fix"]["busy"])

    def test_only_conflicts(self):
        devpanel._save_line([missed(2, why="检查没通过")])
        with self.assertRaises(ValueError):
            self.d.resolve([2, 7])
        self.assertEqual(self.sent, [])

    def test_kept_for_a_day_until_closed(self):
        old = time.time() - 2 * devpanel.LINE_KEEP
        devpanel._save_line([missed(1, since=old), missed(2, why="检查没通过", since=old), missed(9, since=old)])
        self.assertEqual([x["pr"] for x in self.d.line_view()], [1, 9])
        self.d.at = time.time()                                   # 之后查过 GitHub：9 已经不在开着的里面
        self.assertEqual([x["pr"] for x in self.d.line_view()], [1])

    def test_shipping_again_keeps_the_chat(self):
        devpanel._save_line([missed(1)])
        cid = self.d.resolve([1])["chat"]
        self.d.ship([1])
        x, = devpanel.load_line()
        self.assertEqual((x["state"], x["fix"]["id"]), ("wait", cid))
        self.assertNotIn("conflict", self.d.line_view()[0])


if __name__ == "__main__":
    unittest.main()
