"""每一轮的文件改动：拍快照、对比、撤销（#617）。"""
import json, os, shutil, subprocess, tempfile, time, unittest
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


class Cleanup(Base):
    """清理和读不到开始前内容时的撤销（#918）。"""
    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.base, "vault")
        self.a = os.path.join(self.root, "a.md")
        self.write(self.a, "旧的\n")
        self.write(os.path.join(self.root, "b.md"), "b\n")
        self.gd = turnsnap.where(self.root)["git_dir"]

    def age(self, days):
        t = time.time() - days * 86400
        for d, _, fs in os.walk(os.path.join(self.gd, "objects")):
            for n in fs:
                os.utime(os.path.join(d, n), (t, t))

    def objects(self):
        return int(git(self.root, "--git-dir", self.gd, "count-objects").split()[0])

    def test_old_content_still_used_survives(self):
        self.turn(self.root, lambda: self.write(os.path.join(self.root, "b.md"), "b2\n"))   # a.md 的内容这时就存进去了
        r = self.turn(self.root, lambda: self.write(self.a, "新的\n"))
        self.age(turnsnap.KEEP_DAYS + 1)      # 存了很久，但这一轮的记录还引用着
        turnsnap.cleanup()
        self.assertTrue(turnsnap.revert("c1", r["turn"])["done"])
        self.assertEqual(self.read(self.a), "旧的\n")

    def test_pending_turn_survives(self):
        pending = turnsnap.begin(self.root)   # 这一轮还没结束，「之前」还没进记录
        self.age(turnsnap.KEEP_DAYS + 1)
        turnsnap.cleanup()
        self.write(self.a, "新的\n")
        r = turnsnap.finish("c1", pending)
        self.assertTrue(turnsnap.revert("c1", r["turn"])["done"])
        self.assertEqual(self.read(self.a), "旧的\n")

    def test_expired_record_released(self):
        r = self.turn(self.root, lambda: self.write(self.a, "新的\n"))
        turnsnap.cleanup()
        self.assertTrue(git(self.root, "--git-dir", self.gd, "for-each-ref", "refs/keep/").strip())
        old = time.time() - (turnsnap.KEEP_DAYS + 1) * 86400
        f = turnsnap._file("c1")
        with open(f) as fh:
            rows = json.load(fh)
        with open(f, "w") as fh:
            json.dump([dict(x, t0=old, t1=old) for x in rows], fh)
        with self.assertRaises(turnsnap.Problem):
            turnsnap.revert("c1", r["turn"], dry_run=True)   # 过期的记录不算数了
        shutil.rmtree(os.path.join(self.home, "snapshots", "index"))   # 留着接着用的 index 也没了
        self.age(turnsnap.KEEP_DAYS + 1)
        turnsnap.cleanup()
        self.assertEqual(git(self.root, "--git-dir", self.gd, "for-each-ref", "refs/keep/").strip(), "")
        self.assertEqual(self.objects(), 0)

    def test_lost_before_refuses(self):
        r = self.turn(self.root, lambda: self.write(self.a, "新的\n"))
        git(self.root, "--git-dir", self.gd, "prune", "--expire=now")   # 开始前的内容没了
        for kw in ({"dry_run": True}, {}, {"force": True}):
            with self.assertRaises(turnsnap.Problem) as cm:
                turnsnap.revert("c1", r["turn"], **kw)
            self.assertIn("a.md", str(cm.exception))
        self.assertEqual(self.read(self.a), "新的\n")          # 一个文件都没动
        self.assertEqual(turnsnap.reverted("c1"), set())        # 也没记成撤销过

    def test_tmp_leftover_removed(self):
        d = os.path.join(self.gd, "objects", "ab")
        os.makedirs(d, exist_ok=True)
        stale, fresh = os.path.join(d, "tmp_obj_old"), os.path.join(d, "tmp_obj_new")
        for p in (stale, fresh):
            self.write(p, "x")
        os.utime(stale, (time.time() - 7200,) * 2)
        turnsnap.cleanup()
        self.assertEqual((os.path.exists(stale), os.path.exists(fresh)), (False, True))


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


class ReuseIndex(Base):
    """留着的 index 接着用（#837）：每一步都和重新拍的结果比，树哈希必须一样。"""

    def setUp(self):
        super().setUp()
        self.fresh = 0
        real = turnsnap._fresh

        def count(w, idx):
            self.fresh += 1
            return real(w, idx)

        self.p2 = mock.patch.object(turnsnap, "_fresh", count)
        self.p2.start()

    def tearDown(self):
        self.p2.stop()
        super().tearDown()

    def same(self, root, reused=True):
        w = turnsnap.where(root)
        n = self.fresh
        got = turnsnap.snap(w)
        took_fresh = self.fresh - n
        self.fresh = n
        want = turnsnap.snap(w, reuse=False)
        self.assertEqual(got, want)
        if reused is not None:
            self.assertEqual(took_fresh == 0, reused)
        return got

    def make_repo(self):
        repo = os.path.join(self.base, "repo")
        os.makedirs(repo)
        git(repo, "init", "-q")
        git(repo, "config", "user.email", "t@example.com")
        git(repo, "config", "user.name", "t")
        self.write(os.path.join(repo, "a.txt"), "a\n")
        self.write(os.path.join(repo, "sub", "b.txt"), "b\n")
        self.write(os.path.join(repo, ".gitignore"), "*.log\n")
        self.write(os.path.join(repo, "forced.log"), "f\n")
        git(repo, "add", "-A")
        git(repo, "add", "-f", "forced.log")                      # 被忽略但照样跟踪的
        git(repo, "commit", "-qm", "init")
        self.write(os.path.join(repo, "u1.txt"), "u1\n")
        self.write(os.path.join(repo, "sub", "u2.txt"), "u2\n")
        self.write(os.path.join(repo, "x.log"), "ignored\n")
        self.write(os.path.join(repo, "node_modules", "m.js"), "m\n")
        return repo

    def steps(self, root, repo=None):
        """一连串改动，每一步都比一次。"""
        p = lambda *a: os.path.join(root, *a)
        self.same(root, reused=False)                              # 第一次没有留着的
        self.same(root)
        self.write(p("u1.txt"), "u1 改了\n")                       # 改未跟踪的
        self.same(root)
        self.write(p("new", "n.txt"), "新\n")                      # 新增
        self.write(p("a.txt"), "a 改了\n")                         # 改跟踪的
        self.same(root)
        os.remove(p("sub", "u2.txt"))                              # 删未跟踪的
        os.remove(p("a.txt"))                                      # 删跟踪的
        self.same(root)
        self.write(p(".gitignore"), "*.log\nu1.txt\nnew/\n")       # 上一轮拍进去的，现在被忽略了
        self.same(root)
        self.write(p(".gitignore"), "*.log\n")                     # 又不忽略了
        self.same(root)
        self.write(p("forced.log"), "f 改了\n")                    # 被忽略但跟踪的照样拍
        self.write(p("y.log"), "忽略的\n")
        self.same(root)
        os.makedirs(p("emptydir"), exist_ok=True)
        os.symlink("a.txt", p("link"))
        self.same(root)
        if repo:
            git(repo, "add", "u1.txt")                             # 仓库 index 变了：重新拍
            self.same(root, reused=False)
            self.same(root)
            git(repo, "commit", "-qm", "c2")                       # HEAD 变了：重新拍
            self.same(root, reused=False)
            self.same(root)
            git(repo, "status")                                    # 只是刷新了仓库 index：内容没变，接着用
            self.same(root)
            git(repo, "rm", "-q", "--cached", "forced.log")
            self.same(root, reused=False)
            git(repo, "checkout", "-qb", "other")
            self.write(p("u1.txt"), "在别的分支\n")
            self.same(root)

    def test_repo(self):
        repo = self.make_repo()
        before = state(repo)
        self.steps(repo, repo)
        self.assertEqual(git(repo, "stash", "list"), "")
        self.assertNotEqual(before, state(repo))                   # 测试自己改了仓库；下面单独看拍快照不动它

    def test_repo_untouched(self):
        repo = self.make_repo()
        w = turnsnap.where(repo)
        before = state(repo) + (git(repo, "branch", "--list"),)
        with open(os.path.join(repo, ".git", "index"), "rb") as f:
            idx = f.read()
        for i in range(3):
            self.write(os.path.join(repo, "u1.txt"), f"{i}\n")
            turnsnap.snap(w)
        self.assertEqual(before, state(repo) + (git(repo, "branch", "--list"),))
        with open(os.path.join(repo, ".git", "index"), "rb") as f:
            self.assertEqual(idx, f.read())

    def test_subdir(self):
        repo = self.make_repo()
        sub = os.path.join(repo, "sub")
        self.same(sub, reused=False)
        self.write(os.path.join(sub, "c.txt"), "c\n")
        self.write(os.path.join(repo, "outside.txt"), "o\n")
        self.same(sub)
        self.write(os.path.join(sub, ".gitignore"), "c.txt\n")
        self.same(sub)

    def test_plain_dir(self):
        root = os.path.join(self.base, "vault")
        self.write(os.path.join(root, "a.txt"), "a\n")
        self.write(os.path.join(root, "sub", "b.txt"), "b\n")
        self.write(os.path.join(root, "forced.log"), "f\n")
        self.write(os.path.join(root, "u1.txt"), "u1\n")
        self.write(os.path.join(root, "sub", "u2.txt"), "u2\n")
        self.write(os.path.join(root, ".gitignore"), "x.log\n")
        self.write(os.path.join(root, "node_modules", "m.js"), "m\n")
        self.steps(root)

    def test_broken_index(self):
        repo = self.make_repo()
        self.same(repo, reused=False)
        d = turnsnap._keep_dir(turnsnap.where(repo))
        for n in os.listdir(d):
            if n.startswith("index."):
                with open(os.path.join(d, n), "wb") as f:
                    f.write(b"garbage")
        self.same(repo, reused=False)
        self.same(repo)
        with open(os.path.join(d, "meta.json"), "w") as f:
            f.write("{")
        self.same(repo, reused=False)
        self.same(repo)

    def test_missing_objects(self):
        """留着的 index 里引用的对象被清掉了（外置 git-dir 定期 prune）：重新拍。"""
        root = os.path.join(self.base, "vault")
        self.write(os.path.join(root, "a.txt"), "a\n")
        w = turnsnap.where(root)
        self.same(root, reused=False)
        blob = subprocess.run(["git", "--git-dir", w["git_dir"], "hash-object", os.path.join(root, "a.txt")],
                              capture_output=True, text=True).stdout.strip()
        os.remove(os.path.join(w["git_dir"], "objects", blob[:2], blob[2:]))
        self.write(os.path.join(root, "b.txt"), "b\n")
        got = turnsnap.snap(w)
        self.assertEqual(got, turnsnap.snap(w, reuse=False))
        subprocess.run(["git", "--git-dir", w["git_dir"], "cat-file", "-e", blob], check=True)

    def test_concurrent(self):
        """两个对话同时在同一个目录拍：结果都对，留着的 index 不被踩坏。"""
        import threading
        repo = self.make_repo()
        w = turnsnap.where(repo)
        turnsnap.snap(w)
        want = turnsnap.snap(w, reuse=False)
        got, errs = [], []

        def run():
            try:
                for _ in range(8):
                    got.append(turnsnap.snap(w))
            except Exception as e:                                 # noqa
                errs.append(e)

        ts = [threading.Thread(target=run) for _ in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errs, [])
        self.assertEqual(set(got), {want})
        self.same(repo)


if __name__ == "__main__":
    unittest.main()


class BigFiles(Base):
    """单个大文件不拍、快照总量上限、拍的目录没了整个清掉（#1024）。"""
    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.base, "work")
        self.write(os.path.join(self.root, "a.md"), "a\n")
        self.big = mock.patch.object(turnsnap, "BIG_FILE", 1000)
        self.big.start()

    def tearDown(self):
        self.big.stop()
        super().tearDown()

    def blob(self, rel, n):
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(os.urandom(n))
        return p

    def test_big_file_made_this_turn_not_kept(self):
        def edit():
            self.blob("out/包 [1].zip", 5000)
            self.write(os.path.join(self.root, "a.md"), "a2\n")
        r = self.turn(self.root, edit)
        self.assertEqual([os.path.relpath(f["path"], self.root) for f in r["files"]], ["a.md"])
        gd = turnsnap.where(self.root)["git_dir"]
        tree = turnsnap._load("c1")[-1]["after"]
        names = git(self.root, "--git-dir", gd, "ls-tree", "-r", "--name-only", tree).split("\n")
        self.assertNotIn("out/包 [1].zip", names)
        turnsnap.revert("c1", r["turn"])
        self.assertTrue(os.path.exists(os.path.join(self.root, "out/包 [1].zip")))   # 撤销不碰没拍的大文件

    def test_big_files_dont_count_toward_dir_limit(self):
        self.blob("video.mp4", 5000)
        with mock.patch.object(turnsnap, "MAX_BYTES", 2000):
            self.assertIsNotNone(turnsnap.where(self.root))

    def test_file_growing_big_not_reported_deleted(self):
        p = self.blob("data.bin", 100)
        r = self.turn(self.root, lambda: self.blob("data.bin", 5000))
        self.assertIsNone(r)                  # 变大了不拍：不算删掉，撤销也不会拿旧内容盖掉它
        self.assertEqual(os.path.getsize(p), 5000)

    def test_file_shrinking_not_treated_as_new(self):
        p = self.blob("data.bin", 5000)
        r = self.turn(self.root, lambda: self.blob("data.bin", 100))
        self.assertIsNone(r)                  # 开始前没拍的大文件变小了：撤销时不能当成新建的删掉
        self.assertTrue(os.path.exists(p))

    def test_shrink_drops_oldest_keeps_recent(self):
        old = self.turn(self.root, lambda: self.blob("x.bin", 900))
        new = self.turn(self.root, lambda: self.blob("y.bin", 900))
        f = turnsnap._file("c1")
        with open(f) as fh:
            rows = json.load(fh)
        t = time.time() - 4 * 86400
        rows[0].update(t0=t, t1=t)
        with open(f, "w") as fh:
            json.dump(rows, fh)
        turnsnap._shrink(limit=1)              # 怎么都降不下来：删到只剩最近一天
        turns = [r["turn"] for r in turnsnap._load("c1")]
        self.assertEqual(turns, [new["turn"]])
        self.assertTrue(turnsnap.revert("c1", new["turn"])["done"])
        self.assertFalse(os.path.exists(os.path.join(self.root, "y.bin")))
        self.assertNotIn(old["turn"], turns)

    def test_shrink_noop_under_limit(self):
        r = self.turn(self.root, lambda: self.blob("x.bin", 900))
        with open(turnsnap._file("c1")) as fh:
            rows = json.load(fh)
        t = time.time() - 4 * 86400
        rows[0].update(t0=t, t1=t)
        with open(turnsnap._file("c1"), "w") as fh:
            json.dump(rows, fh)
        turnsnap._shrink()
        self.assertEqual([x["turn"] for x in turnsnap._load("c1")], [r["turn"]])

    def old_record(self, r, days=4):
        with open(turnsnap._file("c1")) as fh:
            rows = json.load(fh)
        t = time.time() - days * 86400
        for x in rows:
            if x["turn"] == r["turn"]:
                x.update(t0=t, t1=t)
        with open(turnsnap._file("c1"), "w") as fh:
            json.dump(rows, fh)

    def test_limit_off_keeps_everything(self):
        r = self.turn(self.root, lambda: self.blob("x.bin", 900))
        self.old_record(r)
        gone = os.path.join(self.base, "gone")
        self.write(os.path.join(gone, "a.md"), "a")
        gd = turnsnap.where(gone)["git_dir"]
        shutil.rmtree(gone)
        with mock.patch.object(turnsnap, "limit_on", lambda: False), mock.patch.object(turnsnap, "MAX_TOTAL", 1):
            turnsnap.cleanup()                 # 没打开：超了也不删记录，目录没了也不删
        self.assertEqual([x["turn"] for x in turnsnap._load("c1")], [r["turn"]])
        self.assertTrue(os.path.isdir(gd))

    def test_limit_on_shrinks_in_cleanup(self):
        old = self.turn(self.root, lambda: self.blob("x.bin", 900))
        new = self.turn(self.root, lambda: self.blob("y.bin", 900))
        self.old_record(old)
        with mock.patch.object(turnsnap, "limit_on", lambda: True), mock.patch.object(turnsnap, "MAX_TOTAL", 1):
            p = turnsnap.preview()
            self.assertTrue(p["over"])
            self.assertEqual((p["turns"], p["chats"]), (1, 1))   # 最近一天的那轮不算在内
            turnsnap.cleanup()
        self.assertEqual([x["turn"] for x in turnsnap._load("c1")], [new["turn"]])

    def test_gitdir_of_removed_dir_dropped_when_on(self):
        gd = turnsnap.where(self.root)["git_dir"]
        shutil.rmtree(self.root)
        with mock.patch.object(turnsnap, "limit_on", lambda: True):
            self.assertEqual(turnsnap.preview()["gone"], 1)
            turnsnap.cleanup()
        self.assertFalse(os.path.exists(os.path.dirname(gd)))

    def test_unreachable_root_not_treated_as_gone(self):
        d = os.path.join(self.base, "snapdir")
        os.makedirs(d)
        for root in ("/Volumes/ccim-test-not-mounted-1024/proj",     # 外接盘没接上
                     os.path.join(self.base, "no-parent", "proj"),    # 上一级也不在（整个挪走了、网络盘断了）
                     ""):
            with open(os.path.join(d, "root"), "w") as f:
                f.write(root)
            self.assertFalse(turnsnap._root_gone(d), root)
        locked = os.path.join(self.base, "locked")
        os.makedirs(locked)
        with open(os.path.join(d, "root"), "w") as f:
            f.write(os.path.join(locked, "proj"))
        os.chmod(locked, 0)
        try:
            self.assertFalse(turnsnap._root_gone(d))                  # 没权限看
        finally:
            os.chmod(locked, 0o755)
        self.assertTrue(turnsnap._root_gone(d))

    def test_gitdir_with_live_record_kept(self):
        self.turn(self.root, lambda: self.write(os.path.join(self.root, "a.md"), "b\n"))
        gd = turnsnap.where(self.root)["git_dir"]
        shutil.rmtree(self.root)
        with mock.patch.object(turnsnap, "limit_on", lambda: True):
            turnsnap.cleanup()
        self.assertTrue(os.path.isdir(gd))
