"""每一轮的文件改动：拍快照、对比、撤销（#617）。"""
import os, subprocess, tempfile, unittest
from unittest import mock

from ccim import registry, turnsnap


def git(cwd, *a):
    return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, check=True).stdout


def state(repo):
    return (git(repo, "status", "--porcelain"), git(repo, "stash", "list"), git(repo, "rev-parse", "HEAD"),
            git(repo, "diff", "--cached", "--name-only"))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = os.path.realpath(self.tmp.name)
        self.home = os.path.join(self.base, "ccimhome")
        os.makedirs(self.home)
        self.p = mock.patch.object(registry, "HOME", self.home)
        self.p.start()

    def tearDown(self):
        self.p.stop()
        self.tmp.cleanup()

    def write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def read(self, path):
        with open(path) as f:
            return f.read()

    def turn(self, root, edit, chat="c1"):
        pending = turnsnap.begin(root)
        self.assertIsNotNone(pending)
        edit()
        return turnsnap.finish(chat, pending)


class PlainDir(Base):
    def test_diff_and_revert(self):
        root = os.path.join(self.base, "vault")
        self.write(os.path.join(root, "a.md"), "第一行\n第二行\n")
        self.write(os.path.join(root, "gone.md"), "要删的\n")
        self.write(os.path.join(root, ".obsidian", "workspace.json"), "{}")

        def edit():
            self.write(os.path.join(root, "a.md"), "第一行\n改过的第二行\n")
            self.write(os.path.join(root, "new", "b.md"), "新的\n")
            os.remove(os.path.join(root, "gone.md"))
            self.write(os.path.join(root, ".obsidian", "workspace.json"), '{"x":1}')   # 易变文件不算

        r = self.turn(root, edit)
        got = {os.path.relpath(f["path"], root): f["status"] for f in r["files"]}
        self.assertEqual(got, {"a.md": "M", "new/b.md": "A", "gone.md": "D"})
        d = turnsnap.diff("c1", r["turn"])
        a = next(f for f in d["files"] if f["path"].endswith("a.md"))
        self.assertEqual(a["before"], "第一行\n第二行\n")
        self.assertEqual(a["after"], "第一行\n改过的第二行\n")
        plan = turnsnap.revert("c1", r["turn"], dry_run=True)
        self.assertEqual(len(plan["restore"]), 3)
        self.assertFalse(plan["done"])
        out = turnsnap.revert("c1", r["turn"])
        self.assertTrue(out["done"])
        self.assertEqual(self.read(os.path.join(root, "a.md")), "第一行\n第二行\n")
        self.assertFalse(os.path.exists(os.path.join(root, "new", "b.md")))
        self.assertEqual(self.read(os.path.join(root, "gone.md")), "要删的\n")

    def test_conflict(self):
        root = os.path.join(self.base, "d")
        self.write(os.path.join(root, "a.txt"), "1\n")
        r = self.turn(root, lambda: self.write(os.path.join(root, "a.txt"), "2\n"))
        self.write(os.path.join(root, "a.txt"), "3\n")           # 之后又被改了
        out = turnsnap.revert("c1", r["turn"])
        self.assertFalse(out["done"])
        self.assertEqual(len(out["conflicts"]), 1)
        self.assertEqual(self.read(os.path.join(root, "a.txt")), "3\n")
        out = turnsnap.revert("c1", r["turn"], force=True)
        self.assertTrue(out["done"])
        self.assertEqual(self.read(os.path.join(root, "a.txt")), "1\n")

    def test_partial_revert(self):
        root = os.path.join(self.base, "d")
        self.write(os.path.join(root, "a.txt"), "a\n")
        self.write(os.path.join(root, "b.txt"), "b\n")

        def edit():
            self.write(os.path.join(root, "a.txt"), "A\n")
            self.write(os.path.join(root, "b.txt"), "B\n")

        r = self.turn(root, edit)
        turnsnap.revert("c1", r["turn"], files=[os.path.join(root, "a.txt")])
        self.assertEqual(self.read(os.path.join(root, "a.txt")), "a\n")
        self.assertEqual(self.read(os.path.join(root, "b.txt")), "B\n")

    def test_no_change(self):
        root = os.path.join(self.base, "d")
        self.write(os.path.join(root, "a.txt"), "a\n")
        self.assertIsNone(self.turn(root, lambda: None))

    def test_skip_home_and_big(self):
        self.assertIsNone(turnsnap.where(os.path.expanduser("~")))
        root = os.path.join(self.base, "big")
        for i in range(30):
            self.write(os.path.join(root, f"{i}.txt"), "x")
        with mock.patch.object(turnsnap, "MAX_FILES", 10):
            self.assertIsNone(turnsnap.where(root))

    def test_binary(self):
        root = os.path.join(self.base, "d")
        os.makedirs(root)
        with open(os.path.join(root, "x.bin"), "wb") as f:
            f.write(b"\0\1\2")

        def edit():
            with open(os.path.join(root, "x.bin"), "wb") as f:
                f.write(b"\0\3\4")

        r = self.turn(root, edit)
        d = turnsnap.diff("c1", r["turn"])
        self.assertTrue(d["files"][0]["binary"])


class GitRepo(Base):
    def setUp(self):
        super().setUp()
        self.repo = os.path.join(self.base, "repo")
        os.makedirs(self.repo)
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.email", "t@example.com")
        git(self.repo, "config", "user.name", "t")
        self.write(os.path.join(self.repo, "docs", "a.md"), "旧\n")
        self.write(os.path.join(self.repo, "top.txt"), "top\n")
        self.write(os.path.join(self.repo, ".gitignore"), "ignored.log\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")
        self.write(os.path.join(self.repo, "staged.txt"), "staged\n")
        git(self.repo, "add", "staged.txt")                        # 用户自己暂存了一个文件
        self.write(os.path.join(self.repo, "untracked.txt"), "u\n")
        git(self.repo, "stash", "list")

    def test_user_git_state_untouched(self):
        before = state(self.repo)

        def edit():
            self.write(os.path.join(self.repo, "docs", "a.md"), "新\n")
            self.write(os.path.join(self.repo, "untracked.txt"), "u2\n")
            self.write(os.path.join(self.repo, "ignored.log"), "x\n")

        r = self.turn(self.repo, edit)
        got = {os.path.relpath(f["path"], self.repo) for f in r["files"]}
        self.assertEqual(got, {"docs/a.md", "untracked.txt"})
        after_turn = state(self.repo)
        self.assertEqual(before[1:], after_turn[1:])               # stash、HEAD、暂存区不变
        turnsnap.revert("c1", r["turn"])
        self.assertEqual(self.read(os.path.join(self.repo, "docs", "a.md")), "旧\n")
        self.assertEqual(self.read(os.path.join(self.repo, "untracked.txt")), "u\n")
        self.assertEqual(state(self.repo), before)

    def test_subdir_only(self):
        sub = os.path.join(self.repo, "docs")

        def edit():
            self.write(os.path.join(sub, "a.md"), "新\n")
            self.write(os.path.join(self.repo, "top.txt"), "改了外面\n")

        r = self.turn(sub, edit)
        self.assertEqual([os.path.relpath(f["path"], self.repo) for f in r["files"]], ["docs/a.md"])


if __name__ == "__main__":
    unittest.main()
