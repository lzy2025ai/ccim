"""Agent 自己上线（#862）：哪些改动能直接上线、网页顶部的推送怎么变。不碰 GitHub。"""
import os
import subprocess
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from ccim import devpanel
from ccim.devpanel import Dev


def git(cwd, *a):
    return subprocess.run(["git", "-C", cwd, *a], capture_output=True, text=True, check=True).stdout.strip()


class ScopeTests(unittest.TestCase):
    """auto_scope：比 origin/main 和分支，看改了什么。"""
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        r = self.r = self.d.name
        git(r, "init", "-q", "-b", "main")
        git(r, "config", "user.email", "t@t")
        git(r, "config", "user.name", "t")
        self.write("ccim/a.py", "x = 1\n")
        git(r, "add", "-A")
        git(r, "commit", "-q", "-m", "init")
        git(r, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(r, "checkout", "-q", "-b", "feat")

    def tearDown(self):
        self.d.cleanup()

    def write(self, path, text):
        f = os.path.join(self.r, path)
        os.makedirs(os.path.dirname(f), exist_ok=True)
        with open(f, "w") as fp:
            fp.write(text)

    def commit(self):
        git(self.r, "add", "-A")
        git(self.r, "commit", "-q", "-m", "change")
        return git(self.r, "rev-parse", "HEAD")

    def test_small_change_with_test_passes(self):
        self.write("ccim/a.py", "x = 2\n")
        self.write("tests/test_a.py", "import unittest\n")
        self.write("docs/a.md", "说明\n" * 500)          # 文档不算行数
        sc = devpanel.auto_scope(self.commit(), cwd=self.r)
        self.assertEqual(sc["problems"], [])
        self.assertEqual(sc["tests"], ["tests.test_a"])
        self.assertEqual(sc["lines"], 2)

    def test_blocks_risky_ui_big_and_untested(self):
        self.write("ccim/session.py", "y = 1\n")
        self.write("ccim/web.html", "<p></p>\n")
        self.write("ccim/b.py", "z = 1\n" * (devpanel.AUTO_LINES + 1))
        pb = " ".join(devpanel.auto_scope(self.commit(), cwd=self.r)["problems"])
        self.assertIn("ccim/session.py", pb)
        self.assertIn("界面", pb)
        self.assertIn("超过", pb)
        self.assertIn("没有新加或改过的测试", pb)


class NoticeTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.p = mock.patch("ccim.runtime._stable", lambda: self.d.name)
        self.p.start()
        self.dev = dev = object.__new__(Dev)
        dev.started = "abc1234"
        dev.pf = SimpleNamespace(home="/plat", channel=SimpleNamespace(events=SimpleNamespace(publish=lambda e: None)))

    def tearDown(self):
        self.p.stop()
        self.d.cleanup()

    def pr(self, n, issue=None, draft=False):
        return {"pr": n, "issue": issue, "title": f"需求 {n}", "url": f"https://x/pull/{n}", "draft": draft,
                "chat": {"id": "w-1", "title": "提需求的对话"}}

    def test_review_only_for_new_prs(self):
        self.dev._note_review([self.pr(1, 10)])               # 头一回：已经开着的不推
        self.assertEqual(self.dev.notices(), [])
        self.dev._note_review([self.pr(1, 10), self.pr(2, 20), self.pr(3, 30, draft=True)])
        ns = self.dev.notices()
        self.assertEqual([(x["key"], x["state"]) for x in ns], [("20", "review")])
        self.assertEqual(ns[0]["chat"]["id"], "w-1")
        self.dev._note_review([self.pr(1, 10)])               # PR 关了、合了：去掉
        self.assertEqual(self.dev.notices(), [])

    def test_ship_then_live_then_dismiss(self):
        self.dev._note("20", state="ship", wait=True, sha="def5678", issue=20, pr=2, title="需求 2", url="u", auto=True)
        self.assertTrue(self.dev.notices()[0]["wait"])
        with mock.patch("ccim.devpanel.load_queue", lambda *a: {"labels": ["#20"]}):
            self.dev._live_tick()                             # 还排着等重启：不算上线
        self.assertTrue(self.dev.notices()[0]["wait"])
        with mock.patch("ccim.devpanel.load_queue", lambda *a: None), \
                mock.patch("ccim.runtime._git", lambda *a: SimpleNamespace(returncode=0, stdout="")):
            self.dev._live_tick()                             # 这个进程的代码已经包含它
        n = self.dev.notices()[0]
        self.assertFalse(n["wait"])
        self.assertTrue(n["auto"])
        self.dev.dismiss("20")
        self.assertEqual(self.dev.notices(), [])

    def test_live_note_expires(self):
        self.dev._note("20", state="ship", wait=False, issue=20, pr=2, title="需求 2")
        d = devpanel.load_notes()
        d["items"][0]["at"] = time.time() - devpanel.NOTE_KEEP - 10
        devpanel._save_notes(d)
        self.assertEqual(self.dev.notices(), [])

    def test_new_round_replaces_old_line(self):
        """撤回后同一个 issue 又开了 PR：那条换回等验收。"""
        self.dev._note_review([])
        self.dev._note("20", state="revert", wait=False, issue=20, pr=2, title="需求 2")
        self.dev._note_review([self.pr(5, 20)])
        ns = self.dev.notices()
        self.assertEqual([(x["key"], x["state"], x["pr"]) for x in ns], [("20", "review", 5)])

    def test_revert_pr_does_not_push_review(self):
        """撤回时开的 PR 标题带着原 issue：那条还在撤回，不换成等验收。"""
        self.dev._note_review([])
        self.dev._note("20", state="reverting", wait=True, issue=20, pr=2, title="需求 2")
        self.dev._note_review([self.pr(9, 20)])
        self.assertEqual(self.dev.notices()[0]["state"], "reverting")


if __name__ == "__main__":
    unittest.main()
