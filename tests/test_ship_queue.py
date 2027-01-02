"""上线后排队等重启（#672）：合并完不马上重启，等上线那一刻在干活的对话这一轮做完。"""
import tempfile
import time
import types
import unittest
from unittest.mock import patch

from ccim import daemon, devpanel, registry, runtime


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.states = {"/plat": {"chats": {}}, "/bot": {"chats": {}}}
        self.entries = {"/plat": {"kind": "platform"}, "/bot": {"owner_open_id": "ou"}}
        self.notes, self.updates, self.trying = [], [], None
        ps = [patch.object(runtime, "_stable", lambda: self.tmp),
              patch.object(registry, "all_projects", lambda: dict(self.entries)),
              patch.object(registry, "get", lambda p: self.entries.get(p)),
              patch.object(registry, "read_state", lambda p: self.states.get(p, {})),
              patch.object(daemon, "running", lambda p: (1, "bg")),
              patch.object(runtime, "_git", lambda *a: types.SimpleNamespace(stdout="abc\n", returncode=0)),
              patch.object(runtime, "stable_behind", lambda new=None: False),
              patch.object(runtime, "needs_restart", lambda a, b, live=False: True),
              patch.object(runtime, "trying", lambda: self.trying),
              patch.object(runtime, "post_note", lambda p, c, t: self.notes.append((p, c, t)))]
        for p in ps:
            p.start()
            self.addCleanup(p.stop)
        d = object.__new__(devpanel.Dev)
        d.pf = types.SimpleNamespace(home="/plat", chats=lambda: {"c1": {"agent": "a1"}},
                                     channel=types.SimpleNamespace(events=types.SimpleNamespace(publish=lambda e: None)))
        d.cache, d.job, d.started, d.caller = None, None, "old", None

        def upd(label=None, caller=None):
            self.updates.append((label, caller))
            return False
        d._update = upd
        d._start = lambda kind, fn, **kw: fn()
        self.d = d

    def busy(self, path, cid, since):
        self.states[path]["chats"][cid] = {"busy": True, "since": since}

    def idle(self, path, cid):
        self.states[path]["chats"][cid] = {"busy": False}

    def test_waits_for_turns_running_at_ship(self):
        self.busy("/plat", "c1", "t1")
        self.busy("/bot", "x", "t2")
        self.d.caller = {"process": "/plat", "chat": "c1"}
        self.assertIsNone(self.d._enqueue(["#1"]))
        self.d._tick()
        self.assertEqual(self.updates, [])
        self.idle("/plat", "c1")
        self.d._tick()
        self.assertEqual(self.updates, [])
        self.busy("/bot", "x", "t3")          # 做完又起了新的一轮：不算排队时那一轮
        self.busy("/plat", "new", "t4")       # 排队之后新开的对话不算
        self.d._tick()
        self.assertEqual(self.updates, [("上线 #1", {"process": "/plat", "chat": "c1"})])
        self.assertIsNone(devpanel.load_queue())

    def test_second_ship_merges(self):
        self.busy("/plat", "c1", "t1")
        self.d._enqueue(["#1"])
        self.busy("/bot", "x", "t2")
        self.d.caller = {"process": "/plat", "chat": "c2"}
        self.d._enqueue(["#2", "#1"])
        q = devpanel.load_queue()
        self.assertEqual(q["labels"], ["#1", "#2"])
        self.assertEqual(q["wait"], {"/plat": {"c1": "t1"}, "/bot": {"x": "t2"}})
        self.assertEqual(q["caller"]["chat"], "c2")
        self.idle("/plat", "c1")
        self.d._tick()
        self.assertEqual(self.updates, [])
        self.idle("/bot", "x")
        self.d._tick()
        self.assertEqual(len(self.updates), 1)

    def test_nobody_busy_updates_now(self):
        self.assertFalse(self.d._enqueue(["#1"]))
        self.assertEqual(len(self.updates), 1)
        self.assertIsNone(devpanel.load_queue())

    def test_no_restart_needed_updates_now(self):
        self.busy("/plat", "c1", "t1")
        with patch.object(runtime, "needs_restart", lambda a, b, live=False: False):
            self.d._enqueue(["#1"])
        self.assertEqual(len(self.updates), 1)
        self.assertIsNone(devpanel.load_queue())

    def test_remind_once_after_long_wait(self):
        self.busy("/plat", "c1", "t1")
        self.d._enqueue(["#1"])
        q = devpanel.load_queue()
        q["at"] = time.time() - devpanel.QUEUE_REMIND - 1
        devpanel._save_queue(q)
        self.d._tick()
        self.d._tick()
        self.assertEqual(len([n for n in self.notes if n[1] == runtime.OWNER]), 1)
        self.assertEqual(self.notes[0][0], "/bot")
        self.assertIn("立即重启", self.notes[0][2])
        self.assertEqual(self.updates, [])

    def test_trying_open_branch_not_switched(self):
        self.trying = {"label": "#9", "branch": "issue-9-x", "src": "/wt"}
        with patch.object(devpanel, "_run", lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="sha refs/heads/issue-9-x")):
            self.assertFalse(self.d._dev_restart("abc"))
        with patch.object(devpanel, "_run", lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="")):
            self.assertTrue(self.d._dev_restart("abc"))

    def test_queue_view_counts_left(self):
        self.busy("/plat", "c1", "t1")
        self.busy("/bot", "x", "t2")
        self.d._enqueue(["#1", "#2"])
        self.idle("/bot", "x")
        v = self.d._queue_view()
        self.assertEqual((v["labels"], v["chats"]), (["#1", "#2"], 1))


if __name__ == "__main__":
    unittest.main()


class RestartWaitTests(unittest.TestCase):
    """对话里的等待条（#1079）：排队中 → 正在重启 → 好了。"""
    setUp, busy, idle = QueueTests.setUp, QueueTests.busy, QueueTests.idle

    def note(self, **kw):
        devpanel._save_notes({"items": [dict({"key": "7", "state": "ship", "wait": True, "issue": 7, "pr": 8,
                                              "chat": {"id": "need"}, "at": time.time()}, **kw)]})

    def test_phases(self):
        self.assertIsNone(self.d.restart_wait())
        self.busy("/plat", "c1", "t1")
        self.busy("/bot", "x", "t2")
        self.d.caller = {"process": "/plat", "chat": "c1"}
        self.note()
        self.assertIsNone(self.d._enqueue(["#7"]))
        w = self.d.restart_wait()
        self.assertEqual((w["phase"], w["left"], w["labels"], w["chats"]), ("queue", 2, ["#7"], ["c1", "need"]))
        self.idle("/bot", "x")
        self.assertEqual(self.d.restart_wait()["left"], 1)
        devpanel._save_queue(None)            # 排完队，还没换上新版本
        w = self.d.restart_wait()
        self.assertEqual((w["phase"], w["chats"], "left" in w), ("restart", ["need"], False))
        self.note(wait=False)                 # 换上了
        self.assertIsNone(self.d.restart_wait())

    def test_restart_cards_keep_hidden_and_pr_only(self):
        devpanel._save_notes({"items": [
            {"state": "ship", "wait": True, "issue": 7, "pr": 8, "title": "新需求", "hide": True,
             "chat": {"id": "need"}, "at": time.time()},
            {"state": "revert", "wait": True, "pr": 9, "title": "旧改动", "at": time.time()},
            {"state": "review", "pr": 10, "title": "未合并", "at": time.time()}]})
        w = self.d.restart_wait()
        self.assertEqual(w["labels"], ["#7", "#9"])
        self.assertEqual(w["items"], [
            {"number": 7, "title": "新需求", "chat": "need", "revert": False},
            {"number": 9, "title": "旧改动", "chat": None, "revert": True}])

    def test_stale_restart_not_shown(self):
        self.note(at=time.time() - devpanel.RESTART_SHOW - 5, hide=True)
        self.assertIsNone(self.d.restart_wait())
        self.note(hide=True)                  # 顶部推送关掉了也照样显示
        self.assertEqual(self.d.restart_wait()["phase"], "restart")
