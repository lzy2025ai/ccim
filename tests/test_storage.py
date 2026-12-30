"""ccim 占用统计和清理（#1024）：只清闲置、没人用的临时文件夹和代码副本，执行前复查，移到废纸篓能恢复。全在临时目录里跑。"""
import json, os, subprocess, tempfile, time, unittest
from unittest import mock

from ccim import registry, storage

OLD = time.time() - 60 * 86400


def git(cwd, *a):
    return subprocess.run(["git", "-C", cwd, *a], capture_output=True, text=True, check=True).stdout


def age(path, t=OLD):
    for d, dirs, files in os.walk(path):
        for n in files + dirs:
            os.utime(os.path.join(d, n), (t, t), follow_symlinks=False)
    os.utime(path, (t, t))


def stamp(t):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = os.path.realpath(self.tmp.name)
        self.home = os.path.join(self.base, "ccimhome")
        self.trash = os.path.join(self.base, "Trash")
        self.logs = os.path.join(self.base, "logs")
        for d in (self.home, self.trash, self.logs, os.path.join(self.home, "scratch")):
            os.makedirs(d, exist_ok=True)
        self.patches = [mock.patch.object(registry, "HOME", self.home),
                        mock.patch.object(storage, "trash_dir", lambda: self.trash),
                        mock.patch.object(storage, "has_trash", lambda: True)]
        for p in self.patches:
            p.start()
        self.chats, self.agent_dirs, self.sched, self.trying = {}, [], set(), None
        self.store = storage.Store(self.base, self.refs)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def refs(self):
        return {"chats": self.chats, "agent_dirs": self.agent_dirs, "sched": self.sched, "trying": self.trying,
                "logs": lambda c: os.path.join(self.logs, c + ".jsonl"), "log_dir": self.logs}

    def scratch(self, name, files=None, old=True):
        p = os.path.join(self.home, "scratch", name)
        for rel, data in (files or {"out.txt": "x" * 5000}).items():
            os.makedirs(os.path.dirname(os.path.join(p, rel)), exist_ok=True)
            with open(os.path.join(p, rel), "w") as f:
                f.write(data)
        if old:
            age(p)
        return p

    def chat(self, cid, scratch=None, **kw):
        m = {"type": "p2p", "temp": {"base": "claude"}, "title": "整理 " + cid, "last_active": stamp(OLD), "archived": True}
        self.log(cid)
        if scratch:
            m["temp"]["scratch"] = scratch
        m.update(kw)
        self.chats[cid] = m
        return m

    def log(self, cid, *rows):
        with open(os.path.join(self.logs, cid + ".jsonl"), "a") as f:
            for r in rows or [{"type": "user", "text": "整理一下"}]:
                f.write((r if isinstance(r, str) else json.dumps(r, ensure_ascii=False)) + "\n")

    def why(self, name):
        self.store.start()
        for _ in range(200):
            if self.store.job.get("state") != "running":
                break
            time.sleep(0.02)
        row = next(r for r in self.store.view()["scratch"] if r["name"] == name)
        return row["why"]


class Scratch(Base):
    def test_idle_folder_cleaned_and_restored(self):
        p = self.scratch("w-1")
        self.chat("w-1")
        self.assertEqual(self.why("w-1"), [])
        r = self.store.clean(["w-1"])
        self.assertEqual(len(r["done"]), 1)
        self.assertGreater(r["moved"], 0)
        self.assertGreater(r["est_free"], 0)
        self.assertFalse(os.path.exists(p))
        moved = r["done"][0]["trash"]
        self.assertTrue(moved.startswith(self.trash + os.sep))
        self.assertTrue(os.path.isfile(os.path.join(moved, "out.txt")))
        self.assertIn("整理 w-1", os.path.basename(moved))
        h = self.store.view()["history"][0]
        self.assertTrue(h["can"])
        self.store.restore(h["id"])
        self.assertTrue(os.path.isfile(os.path.join(p, "out.txt")))
        self.assertFalse(self.store.view()["history"][0]["can"])
        with self.assertRaises(storage.Problem):
            self.store.restore(h["id"])

    def test_protected_cases(self):
        cases = {
            "busy": ({"busy": True}, "正在干活"),
            "pin": ({"pin": 1}, "置顶了"),
            "fresh": ({"last_active": stamp(time.time())}, "最近用过"),
        }
        for name, (kw, why) in cases.items():
            self.scratch(name)
            self.chat(name, **kw)
        self.scratch("shared")
        self.chat("shared")
        self.chat("fork", scratch="shared")
        self.scratch("pocket")
        self.chat("helper", scratch="pocket")
        self.scratch("orphan")
        agent = self.scratch("asagent")
        self.chat("asagent")
        self.agent_dirs.append(agent)
        self.scratch("sched")
        self.chat("sched")
        self.sched.add("sched")
        self.scratch("touched", old=False)
        self.chat("touched")
        for name, (_, why) in cases.items():
            self.assertIn(why, self.why(name), name)
        self.assertIn("几个对话共用", self.why("shared"))
        self.assertIn("右下角助理共用", self.why("pocket"))
        self.assertIn("找不到对应的对话", self.why("orphan"))
        self.assertIn("是 Agent 的工作目录", self.why("asagent"))
        self.assertIn("定时任务还在用", self.why("sched"))
        self.assertIn("最近用过", self.why("touched"))
        names = ["busy", "pin", "fresh", "shared", "pocket", "orphan", "asagent", "sched", "touched"]
        r = self.store.clean(names)                # 绕过网页直接点也清不掉
        self.assertEqual(r["done"], [])
        self.assertEqual(len(r["skipped"]), len(names))
        for n in names:
            self.assertTrue(os.path.isdir(os.path.join(self.home, "scratch", n)), n)

    def test_user_folder_and_agent_project_not_listed(self):
        mine = os.path.join(self.base, "Desktop", "proj")
        os.makedirs(mine)
        self.chat("w-u", temp={"base": "claude", "dir": mine})
        self.assertIsNone(storage.chat_scratch("w-u", self.chats["w-u"]))
        self.chats["a-1"] = {"agent": "x", "cwd": mine}
        self.assertIsNone(storage.chat_scratch("a-1", self.chats["a-1"]))
        self.chats["m-1"] = {"agent": "x", "cwd": os.path.join(self.home, "scratch", "m-1")}
        self.assertEqual(storage.chat_scratch("m-1", self.chats["m-1"]), os.path.join(self.home, "scratch", "m-1"))

    def test_unfinished_chat_kept(self):
        self.scratch("w-u1")
        self.chat("w-u1", archived=False)                  # 闲置很久但没标完成
        self.assertEqual(self.why("w-u1"), ["对话还没标完成"])
        self.assertEqual(self.store.clean(["w-u1"])["done"], [])
        self.assertTrue(os.path.isdir(os.path.join(self.home, "scratch", "w-u1")))

    def test_sent_file_always_protected(self):
        p = self.scratch("w-s", {"成片.mp4": "v" * 3000, "tmp.txt": "t"})
        self.chat("w-s")
        self.log("w-s", {"type": "file", "path": os.path.join(p, "成片.mp4"), "name": "成片.mp4"})
        self.assertEqual(self.why("w-s"), ["里面有发给你的文件"])
        self.assertEqual(self.store.clean(["w-s"])["done"], [])
        os.link(os.path.join(p, "成片.mp4"), os.path.join(p, "成片-副本.mp4"))   # 另一条硬链接在同一个文件夹里，算不上外面有副本
        age(p)
        self.assertEqual(self.why("w-s"), ["里面有发给你的文件"])
        self.assertEqual(self.store.clean(["w-s"])["done"], [])
        self.assertTrue(os.path.isfile(os.path.join(p, "成片.mp4")))

    def test_sent_file_hardlinked_into_same_batch(self):
        a = self.scratch("w-h1", {"成片.mp4": "v" * 3000})
        b = self.scratch("w-h2", {"other.txt": "o"})
        os.link(os.path.join(a, "成片.mp4"), os.path.join(b, "成片.mp4"))
        age(a), age(b)
        self.chat("w-h1")
        self.chat("w-h2")
        self.log("w-h1", {"type": "file", "path": os.path.join(a, "成片.mp4"), "name": "成片.mp4"})
        r = self.store.clean(["w-h1", "w-h2"])            # 同一批里两边都清掉就一份都不剩：发过的那个留着
        self.assertEqual([os.path.basename(d["path"]) for d in r["done"]], ["w-h2"])
        self.assertTrue(os.path.isfile(os.path.join(a, "成片.mp4")))

    def test_unreadable_log_kept(self):
        self.scratch("w-q1")
        self.chat("w-q1")
        os.remove(os.path.join(self.logs, "w-q1.jsonl"))   # 记录读不到
        self.scratch("w-q2")
        self.chat("w-q2")
        self.log("w-q2", '{"type": "file", "path": 认不出')  # 有认不出的行
        for n in ("w-q1", "w-q2"):
            self.assertEqual(self.why(n), ["读不到对话记录"], n)
        self.assertEqual(self.store.clean(["w-q1", "w-q2"])["done"], [])

    def test_broken_file_records_kept(self):
        for n, bad in (("w-c1", '{"type":"fi'), ("w-c2", {"type": "file", "name": "out.txt"}),
                       ("w-c3", {"type": "file", "path": None}), ("w-c4", '[1, 2]'),
                       ("w-c5", {"type": "user", "files": "坏了"})):
            self.scratch(n, {"out.txt": "o" * 2000})
            self.chat(n)
            self.log(n, bad)
            self.assertEqual(self.why(n), ["读不到对话记录"], n)
        r = self.store.clean(["w-c1", "w-c2", "w-c3", "w-c4", "w-c5"])
        self.assertEqual(r["done"], [])

    def test_image_orig_protected(self):
        p = self.scratch("w-i", {"图.png": "p" * 3000})
        self.chat("w-i")
        copy = os.path.join(self.logs, "snap", "abc-图.png")     # 图片消息：path 是记录里存的一份，orig 是原文件
        self.log("w-i", {"type": "file", "path": copy, "orig": os.path.join(p, "图.png"), "name": "图.png"})
        self.assertEqual(self.why("w-i"), ["里面有发给你的文件"])

    def test_file_sent_from_another_chat_protected(self):
        p = self.scratch("w-src", {"周报.xlsx": "x" * 3000})
        self.chat("w-src")
        self.chat("s-run", scratch="w-src", schedule="s1", shown_in="w-other")   # 定时任务的运行用这个文件夹，文件记在别的对话里
        del self.chats["s-run"]
        self.chat("w-other")
        self.log("w-other", {"type": "file", "path": os.path.join(p, "周报.xlsx"), "name": "周报.xlsx"})
        self.assertEqual(self.why("w-src"), ["里面有发给你的文件"])
        self.assertEqual(self.store.clean(["w-src"])["done"], [])

    def test_broken_line_elsewhere_naming_folder_kept(self):
        p = self.scratch("w-n1")
        self.chat("w-n1")
        self.chat("w-x")
        self.log("w-x", '{"type": "file", "path": "' + os.path.join(p, "out.txt"))   # 别的对话里一条写坏的记录提到了它
        self.assertEqual(self.why("w-n1"), ["读不到对话记录"])
        self.scratch("w-n2")
        self.chat("w-n2")
        self.assertEqual(self.why("w-n2"), [])            # 写坏的那条跟它无关

    def test_shown_in_log_broken_kept(self):
        self.scratch("w-r1")
        self.chat("w-r1", shown_in="w-r0")
        self.chat("w-r0")
        self.log("w-r0", '{"type":')
        self.assertEqual(self.why("w-r1"), ["读不到对话记录"])

    def test_marker_from_deleted_log_protects(self):
        p = self.scratch("w-k", {"交付.pdf": "d" * 3000})
        self.chat("w-k")
        relay = os.path.join(self.logs, "w-gone.jsonl")
        with open(relay, "w") as f:
            f.write(json.dumps({"type": "file", "path": os.path.join(p, "交付.pdf")}) + "\n")
        storage.remember_log(relay, self.logs)
        os.remove(relay)                                     # 代发的对话已经删了，只剩标记
        storage._IDX.clear()
        self.assertEqual(self.why("w-k"), ["里面有发给你的文件"])

    def test_broken_marker_blocks(self):
        self.scratch("w-m")
        self.chat("w-m")
        with open(storage.keep_file(self.logs), "w") as f:
            f.write("{坏了")
        self.assertEqual(self.why("w-m"), ["读不到对话记录"])
        relay = os.path.join(self.logs, "w-r.jsonl")
        with open(relay, "w") as f:
            f.write(json.dumps({"type": "file", "path": os.path.join(self.home, "scratch", "w-x", "a")}) + "\n")
        storage.remember_log(relay, self.logs)               # 标记坏了还要再记：另存坏的那份，新的一直当读不到
        self.assertEqual(self.why("w-m"), ["读不到对话记录"])

    def test_unknown_last_active_counts_as_recent(self):
        self.scratch("w-t")
        self.chat("w-t", last_active="")
        self.assertIn("最近用过", self.why("w-t"))

    def test_refs_unreadable_blocks_everything(self):
        self.scratch("w-z")
        self.chat("w-z")
        self.assertEqual(self.why("w-z"), [])

        def broken():
            raise storage.Problem("读不到定时任务或 Agent 的设置，先不清理。")
        self.store.refs = broken
        row = next(r for r in self.store.view()["scratch"] if r["name"] == "w-z")
        self.assertEqual(row["why"], ["读不到对话状态"])
        with self.assertRaises(storage.Problem):
            self.store.clean(["w-z"])
        self.assertTrue(os.path.isdir(os.path.join(self.home, "scratch", "w-z")))

    def test_recheck_before_clean(self):
        self.scratch("w-r")
        self.chat("w-r")
        self.assertEqual(self.why("w-r"), [])
        self.chats["w-r"]["busy"] = True                    # 看完列表到点清理之间，对话又开始干活了
        r = self.store.clean(["w-r"])
        self.assertEqual(r["done"], [])
        self.assertEqual(r["skipped"][0]["why"], "正在干活")
        self.chats["w-r"]["busy"] = False
        with open(os.path.join(self.home, "scratch", "w-r", "new.txt"), "w") as f:
            f.write("刚写的")                               # 又有新文件：也不清
        self.assertEqual(self.store.clean(["w-r"])["skipped"][0]["why"], "最近用过")

    def test_folder_open_in_a_program_kept(self):
        p = self.scratch("w-p")
        self.chat("w-p")
        with mock.patch.object(storage, "proc_cwds", lambda: [os.path.join(p, "sub")]):   # 终端里有程序开在里面
            r = self.store.clean(["w-p"])
        self.assertEqual(r["skipped"][0]["why"], "有对话、Agent 或程序正在用")
        self.assertTrue(os.path.isdir(p))

    def test_bad_names_ignored(self):
        outside = os.path.join(self.home, "keep")
        os.makedirs(outside)
        age(outside)
        r = self.store.clean(["../keep", "/etc", "missing"])
        self.assertEqual(r["done"], [])
        self.assertTrue(os.path.isdir(outside))

    def test_symlink_not_followed(self):
        target = os.path.join(self.base, "real")
        os.makedirs(target)
        os.symlink(target, os.path.join(self.home, "scratch", "w-l"))
        self.chat("w-l")
        self.assertEqual(self.store.clean(["w-l"])["done"], [])
        self.assertTrue(os.path.isdir(target))

    def test_restore_after_chat_reopened(self):
        p = self.scratch("w-o", {"a.txt": "a", "b.txt": "b"})
        self.chat("w-o")
        h = self.store.clean(["w-o"])["done"][0]
        os.makedirs(p)                                      # 对话又打开过：建了个空文件夹
        self.store.restore(h["id"])
        self.assertEqual(sorted(os.listdir(p)), ["a.txt", "b.txt"])

    def test_restore_merges_without_overwriting(self):
        p = self.scratch("w-m", {"a.txt": "旧", "b.txt": "b"})
        self.chat("w-m")
        h = self.store.clean(["w-m"])["done"][0]
        os.makedirs(p)
        with open(os.path.join(p, "a.txt"), "w") as f:
            f.write("新")
        r = self.store.restore(h["id"])
        self.assertEqual(r["left"], ["a.txt"])
        with open(os.path.join(p, "a.txt")) as f:
            self.assertEqual(f.read(), "新")                # 后来写的不被盖掉
        self.assertTrue(os.path.isfile(os.path.join(p, "b.txt")))
        self.assertTrue(os.path.isfile(os.path.join(h["trash"], "a.txt")))

    def test_restore_when_trash_emptied(self):
        self.scratch("w-e")
        self.chat("w-e")
        h = self.store.clean(["w-e"])["done"][0]
        import shutil
        shutil.rmtree(h["trash"])
        self.assertFalse(self.store.view()["history"][0]["can"])
        with self.assertRaises(storage.Problem):
            self.store.restore(h["id"])

    def test_no_trash_refuses(self):
        self.scratch("w-n")
        self.chat("w-n")
        with mock.patch.object(storage, "has_trash", lambda: False):
            with self.assertRaises(storage.Problem):
                self.store.clean(["w-n"])
        self.assertTrue(os.path.isdir(os.path.join(self.home, "scratch", "w-n")))

    def test_categories(self):
        self.scratch("w-c")
        os.makedirs(os.path.join(self.home, "projects"))
        with open(os.path.join(self.home, "projects", "log.jsonl"), "w") as f:
            f.write("x" * 9000)
        res = self.store.scan()
        cats = {c["id"]: c["size"] for c in res["cats"]}
        self.assertGreater(cats["scratch"], 0)
        self.assertGreater(cats["projects"], 0)
        self.assertEqual(set(cats), {"scratch", "snapshots", "worktrees", "agents", "projects", "other"})


class AutoKeep(Base):
    """到期自动删对话时，它的临时文件夹留不留（在删记录之前判断）。"""
    def keep(self, cid):
        return storage.auto_keep(os.path.join(self.home, "scratch", cid), cid, storage.with_index(self.refs()), cwds=[])

    def test_plain_folder_can_go(self):
        self.scratch("w-a")
        self.chat("w-a")
        self.assertEqual(self.keep("w-a"), "")

    def test_sent_file_kept(self):
        p = self.scratch("w-b", {"成片.mp4": "v" * 3000})
        self.chat("w-b")
        self.log("w-b", {"type": "file", "path": os.path.join(p, "成片.mp4")})
        self.assertEqual(self.keep("w-b"), "里面有发给你的文件")

    def test_sent_from_other_chat_kept(self):
        p = self.scratch("w-c", {"成片.mp4": "v" * 3000})
        self.chat("w-c")
        self.chat("w-d")
        self.log("w-d", {"type": "file", "path": os.path.join(p, "成片.mp4")})
        self.assertEqual(self.keep("w-c"), "里面有发给你的文件")

    def test_broken_log_kept(self):
        self.scratch("w-e")
        self.chat("w-e")
        self.log("w-e", '{"type":"fi')
        self.assertEqual(self.keep("w-e"), "读不到对话记录")

    def test_in_use_and_recent_kept(self):
        p = self.scratch("w-f")
        self.chat("w-f")
        self.assertEqual(storage.auto_keep(p, "w-f", storage.with_index(self.refs()), cwds=[p]), "有对话、Agent 或程序正在用")
        q = self.scratch("w-g", old=False)
        self.chat("w-g")
        self.assertEqual(self.keep("w-g"), "最近用过")
        self.scratch("w-h")
        self.chat("w-h")
        self.chat("w-h2", scratch="w-h")
        self.assertEqual(self.keep("w-h"), "几个对话共用")

    def test_empty_folder_can_go(self):
        os.makedirs(os.path.join(self.home, "scratch", "w-z"))
        self.chat("w-z")
        os.remove(os.path.join(self.logs, "w-z.jsonl"))
        self.assertEqual(self.keep("w-z"), "")


class Refs(Base):
    def pf(self, sched=None):
        from types import SimpleNamespace as NS
        def all_():
            if sched is Exception:
                raise ValueError("坏了")
            return sched or {}
        return NS(chats_view=lambda: {"w-1": {}}, store=NS(deleted=set()), schedules=NS(all=all_),
                  channel=NS(logs=NS(_f=lambda c: c, folder=self.logs)))

    def test_ok(self):
        r = storage.refs_of(self.pf({"s1": {"target": {"kind": "chat", "id": "w-1"}}}))
        self.assertEqual(r["sched"], {"w-1"})

    def test_schedule_read_error_raises(self):
        with self.assertRaises(storage.Problem):
            storage.refs_of(self.pf(Exception))

    def test_broken_agents_file_raises(self):
        with open(os.path.join(self.home, "agents.json"), "w") as f:
            f.write("{坏了")
        with self.assertRaises(storage.Problem):
            storage.refs_of(self.pf())


class Trees(Base):
    def setUp(self):
        super().setUp()
        self.repo = os.path.join(self.base, "repo")
        os.makedirs(self.repo)
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init")

    def tree(self, name, commit=False):
        wt = os.path.join(self.home, "worktrees", name)
        git(self.repo, "worktree", "add", "-q", "-b", name, wt, "main")
        if commit:
            git(wt, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "wip")
        return os.path.realpath(wt)

    def old(self, wt):
        age(wt)
        gd = git(wt, "rev-parse", "--absolute-git-dir").strip()
        age(gd)

    def row(self, wt):
        self.store.result = self.store.scan()
        return next(t for t in self.store.view()["trees"] if t["path"] == wt)

    def test_merged_idle_tree_cleaned_and_restored(self):
        wt = self.tree("issue-1")
        with open(os.path.join(wt, ".gitignore"), "w") as f:
            f.write("deps/\n.gitignore\n")
        os.makedirs(os.path.join(wt, "deps"))
        with open(os.path.join(wt, "deps", "model.bin"), "w") as f:
            f.write("m" * 4000)
        self.old(wt)
        self.assertEqual(self.row(wt)["why"], [])
        r = self.store.clean(trees=[wt])
        self.assertEqual(len(r["done"]), 1)
        self.assertFalse(os.path.exists(wt))
        self.assertIn("issue-1", git(self.repo, "branch", "--list", "issue-1"))   # 分支留着
        self.store.restore(r["done"][0]["id"])
        self.assertTrue(os.path.isfile(os.path.join(wt, "deps", "model.bin")))  # 忽略的文件也一起回来
        self.assertEqual(git(wt, "rev-parse", "--abbrev-ref", "HEAD").strip(), "issue-1")

    def test_protected_trees(self):
        dirty = self.tree("dirty")
        with open(os.path.join(dirty, "new.txt"), "w") as f:
            f.write("没提交")
        unmerged = self.tree("unmerged", commit=True)
        used = self.tree("used")
        self.chats["m-1"] = {"agent": "a", "cwd": used, "worktree": used}
        trying = self.tree("trying")
        self.trying = trying
        recent = self.tree("recent")
        for wt in (dirty, unmerged, used, trying):
            self.old(wt)
        self.assertIn("有没提交的改动", self.row(dirty)["why"])
        self.assertIn("分支还没合进主分支", self.row(unmerged)["why"])
        self.assertIn("有对话、Agent 或程序正在用", self.row(used)["why"])
        self.assertIn("正在试用", self.row(trying)["why"])
        self.assertIn("最近用过", self.row(recent)["why"])
        r = self.store.clean(trees=[dirty, unmerged, used, trying, recent])
        self.assertEqual(r["done"], [])
        for wt in (dirty, unmerged, used, trying, recent):
            self.assertTrue(os.path.isdir(wt))

    def test_squash_merged_counts_as_merged(self):
        wt = self.tree("issue-2")
        c = ["-c", "user.email=t@t", "-c", "user.name=t"]
        for i in (1, 2):                                    # 分支上两个提交
            with open(os.path.join(wt, "f.txt"), "a") as f:
                f.write(f"第 {i} 行\n")
            git(wt, "add", "f.txt")
            git(wt, *c, "commit", "-q", "-m", f"c{i}")
        self.old(wt)
        self.assertIn("分支还没合进主分支", self.row(wt)["why"])
        git(self.repo, "merge", "--squash", "-q", "issue-2")   # 压缩合并成一个提交，之后主分支又往前走
        git(self.repo, *c, "commit", "-q", "-m", "squash")
        git(self.repo, *c, "commit", "-q", "--allow-empty", "-m", "later")
        self.old(wt)
        self.assertEqual(self.row(wt)["why"], [])
        with open(os.path.join(wt, "f.txt"), "a") as f:     # 合并后又改了没提交：不清
            f.write("又改了\n")
        self.old(wt)
        self.assertIn("有没提交的改动", self.row(wt)["why"])

    def test_main_checkout_never_listed(self):
        self.assertNotIn(os.path.realpath(self.repo), storage.find_trees())
        r = self.store.clean(trees=[self.repo])
        self.assertEqual(r["done"], [])
        self.assertTrue(os.path.isdir(os.path.join(self.repo, ".git")))


if __name__ == "__main__":
    unittest.main()
