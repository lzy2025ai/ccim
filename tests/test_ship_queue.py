"""上线后等重启（#672、#1170）：合并完不马上重启，各个进程各等各的，代码到停掉之后才换；等待条、提醒、立即重启。"""
import os
import subprocess
import tempfile
import time
import types
import unittest
from unittest.mock import patch

from ccim import daemon, devpanel, drain, registry, runtime


class ShipCase(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.entries = {"/plat": {"kind": "platform"}, "/bot": {"owner_open_id": "ou"}, "/st": {"owner_open_id": "ou", "runtime": "stable"}}
        self.notes, self.waiters, self.trying, self.promoted, self.ran = [], [], None, 0, []
        self.behind = False
        ps = [patch.object(registry, "HOME", t.name), patch.object(registry, "all_projects", lambda: dict(self.entries)),
              patch.object(registry, "get", lambda p: self.entries.get(p)),
              patch.object(daemon, "running", lambda p: (os.getpid(), "bg")), patch.object(daemon, "_is_ccim", lambda pid: pid == os.getpid()),
              patch.object(runtime, "_git", lambda *a: types.SimpleNamespace(stdout="abc\n", returncode=0)),
              patch.object(runtime, "_repo", lambda: "/repo"), patch.object(runtime, "code_dir", lambda: "/repo"),
              patch.object(runtime, "which", lambda p, e=None, f=None: ("py", "稳定版 1" if (self.entries[p] or {}).get("runtime") == "stable" else "开发版")),
              patch.object(runtime, "stable_behind", lambda new=None: self.behind),
              patch.object(runtime, "needs_restart", lambda a, b, live=False: True),
              patch.object(runtime, "start_promote", self._promote),
              patch.object(runtime, "trying", lambda: self.trying),
              patch.object(runtime, "spawn_waiter", self.waiters.append),
              patch.object(runtime, "proc_label", lambda p: {"/plat": "网页平台"}.get(p, "机器人")),
              patch.object(devpanel, "_run", self._run),
              patch.object(runtime, "post_note", lambda p, c, t: self.notes.append((p, c, t))),
              patch.dict(os.environ, {"CCIM_PROCESS": "/plat"})]
        for p in ps:
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop("CCIM_CHAT", None)
        d = object.__new__(devpanel.Dev)
        d.pf = types.SimpleNamespace(home="/plat", chats=lambda: {"c1": {"agent": "a1"}},
                                     channel=types.SimpleNamespace(events=types.SimpleNamespace(publish=lambda e: None)))
        d.cache, d.job, d.started, d.caller, d.deploy_at = None, None, "old", None, time.time()
        d._start = lambda kind, fn, **kw: fn()
        self.d = d

    def _promote(self):
        self.promoted += 1

    def _run(self, cmd, **k):
        self.ran.append(cmd)
        return types.SimpleNamespace(returncode=0, stdout="sha refs/heads/x" if "ls-remote" in cmd else "", stderr="")

    def busy(self, path, cid, since, **kw):
        chats = registry.read_state(path).get("chats") or {}
        chats[cid] = {"busy": True, "since": since, "title": cid, **kw}
        registry.write_state(path, chats=chats)

    def idle(self, path, cid):
        chats = registry.read_state(path).get("chats") or {}
        chats[cid] = {"busy": False}
        registry.write_state(path, chats=chats)


class QueueTests(ShipCase):
    def test_code_waits_for_stop(self):
        """合并完只记下请求：拉代码、切回 main 都带在请求里，停掉之后才做；代码目录在这之前不动。"""
        self.busy("/plat", "c1", "t1")
        self.d.caller = {"process": "/plat", "chat": "c1"}
        self.assertIsNone(self.d._enqueue(["#1"]))
        a, b = drain.load("/plat"), drain.load("/bot")
        self.assertEqual((a["steps"], a["labels"], a["callers"][0]["chat"]), ({"pull": "abc", "try": None}, ["#1"], "c1"))
        self.assertEqual((b["steps"], b["after"]), ({}, {"path": "/plat", "id": a["id"]}))     # 代码只由网页平台换，它等那一次做完再重启
        self.assertTrue(drain.parked(b))
        self.assertEqual(self.waiters, ["/plat", "/bot"])
        self.assertIsNone(drain.load("/st"))
        self.assertFalse([c for c in self.ran if "pull" in c or "merge" in c])

    def test_fetch_failed_is_said(self):
        """取不到最新的代码（断网）：不拿本地记着的旧提交去重启，照实说还没更新。"""
        with patch.object(runtime, "_git", lambda *a: types.SimpleNamespace(stdout="abc\n", returncode=128 if a[0] == "fetch" else 0)), self.assertRaises(RuntimeError) as e:
            self.d._enqueue(["#1"])
        self.assertIn("还没有更新", str(e.exception))
        self.assertEqual((drain.pending(), self.promoted), ({}, 0))

    def test_second_ship_merges(self):
        self.d._enqueue(["#1"])
        self.d.caller = {"process": "/plat", "chat": "c2"}
        aid = drain.load("/plat")["id"]
        self.d._enqueue(["#2", "#1"])
        a = drain.load("/plat")
        self.assertEqual((a["id"], a["labels"], [c["chat"] for c in a["callers"]]), (aid, ["#1", "#2"], ["c2"]))

    def test_no_restart_needed_updates_now(self):
        with patch.object(runtime, "needs_restart", lambda a, b, live=False: False):
            self.assertTrue(self.d._enqueue(["#1"]))
        self.assertTrue([c for c in self.ran if "pull" in c])
        self.assertEqual(drain.pending(), {})

    def test_stable_only(self):
        """只有跑稳定版的要换：网页平台不重启，发起的对话马上有回音。"""
        self.behind = True
        self.d.caller = {"process": "/plat", "chat": "c1"}
        with patch.object(runtime, "needs_restart", lambda a, b, live=False: False):
            self.assertIsNone(self.d._enqueue(["#1"]))
        self.assertEqual((self.promoted, drain.pending()), (1, {}))
        self.assertEqual(self.notes, [("/plat", "c1", "已上线 #1。这台 Mac 已更新。")])

    def test_restart_now(self):
        """「立即重启」：等着的改成立即；等待条上点的只管网页平台；正在更新时点也有效。"""
        self.d._enqueue(["#1"])
        drain.ask("/st")
        self.d.job = {"kind": "update", "state": "running"}
        self.d.update(web=True)
        self.assertEqual({p: a["now"] for p, a in drain.pending().items()}, {"/plat": True, "/bot": False, "/st": False})
        self.d.update()
        self.assertTrue(all(a["now"] for a in drain.pending().values()))

    def test_update_without_queue(self):
        self.d.update()
        self.assertEqual(drain.load("/plat")["steps"], {"pull": "abc", "try": None})

    def test_remind_once_after_long_wait(self):
        self.busy("/plat", "写方案", "t1")
        self.d._enqueue(["#1"])
        drain.edit("/plat", at=time.time() - devpanel.QUEUE_REMIND - 1)
        drain.edit("/bot", at=time.time() - devpanel.QUEUE_REMIND - 1)      # 它在等网页平台，不另外说
        self.d._tick()
        self.d._tick()
        mine = [n for n in self.notes if n[1] == runtime.OWNER]
        self.assertEqual(len(mine), 1)
        self.assertIn("立即重启", mine[0][2])
        self.assertIn("「写方案」", mine[0][2])

    def test_old_queue_file(self):
        """换上新版本之前排着的：接着排上，不丢。"""
        os.makedirs(runtime._stable(), exist_ok=True)
        with open(os.path.join(runtime._stable(), "restart-queue.json"), "w") as f:
            f.write('{"at": 1, "labels": ["#5"], "wait": {}, "caller": {"process": "/plat", "chat": "c9"}}')
        self.d._tick()
        self.assertEqual((drain.load("/plat")["labels"], drain.load("/plat")["callers"][0]["chat"]), (["#5"], "c9"))
        self.assertFalse(os.path.exists(os.path.join(runtime._stable(), "restart-queue.json")))

    def test_trying_open_branch_not_switched(self):
        self.trying = {"label": "#9", "branch": "issue-9-x", "src": "/wt"}
        with patch.object(devpanel, "_run", lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="sha refs/heads/issue-9-x")):
            self.assertFalse(self.d._dev_restart("abc"))
        with patch.object(devpanel, "_run", lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="")):
            self.assertTrue(self.d._dev_restart("abc"))

    def test_pending_try_not_overridden(self):
        """正等着切到某个需求去试：这时别的需求上线，不把它顶回 main。"""
        drain.ask("/plat", steps={"try": {"label": "#9", "branch": "x", "src": "/wt"}})
        self.assertFalse(self.d._dev_restart("abc"))
        self.trying = {"label": "#9", "branch": "issue-9-x", "src": "/wt"}
        drain.ask("/plat", steps={"try": None})      # 在试，正等着切回 main
        self.assertTrue(self.d._dev_restart("abc"))

    def test_trial_dropped_after_switch(self):
        """试用的需求合并了：切回 main、清工作目录都带在请求里。"""
        self.trying = {"label": "#9", "branch": "issue-9-x", "src": "/wt"}
        with patch.object(devpanel, "_run", lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="")):
            self.d._enqueue(["#9"])
        self.assertEqual(drain.load("/plat")["steps"], {"pull": "abc", "try": None, "drop": {"src": "/wt", "branch": "issue-9-x"}})

    def test_queue_view(self):
        self.busy("/plat", "c1", "t1")
        self.busy("/bot", "x", "t2")
        self.d._enqueue(["#1", "#2"])
        drain.ask("/st")
        v = self.d._queue_view()
        self.assertEqual((v["labels"], v["chats"]), (["#1", "#2"], 1))      # /bot 在等网页平台，不算
        self.assertEqual([(p["name"], [r["title"] for r in p["rows"]], p.get("after")) for p in v["procs"]],
                         [("网页平台", ["c1"], None), ("机器人", ["x"], True), ("机器人", [], None)])


class DropTests(unittest.TestCase):
    def test_tried_worktree_dropped_only_when_remote_branch_gone(self):   # #927
        for code, heads, others, dropped in [(0, "", {}, True),                     # 远端没有了：合并删掉了
                                             (0, "", {"/bot": {"steps": {"drop": 1}}}, False),    # 还有进程跑着它
                                             (0, "abc\trefs/heads/issue-1-a\n", {}, False),   # 还在
                                             (128, "", {}, False)]:                  # 问不到：当它还在
            with patch.object(runtime, "_repo", lambda: "/repo"), patch.object(drain, "pending", lambda: others), \
                    patch.object(runtime, "_run", lambda cmd, **k: subprocess.CompletedProcess(cmd, code, heads, "")), \
                    patch.object(daemon, "detach", lambda cmd: cmd), patch.object(runtime.subprocess, "Popen") as popen:
                runtime._after_swap({"drop": {"src": "/w", "branch": "issue-1-a"}})
            self.assertEqual(popen.called, dropped, (code, heads))
            if dropped:
                self.assertIn("worktree remove", " ".join(popen.call_args[0][0]))


class RestartWaitTests(ShipCase):
    """对话里的等待条（#1079、#1170）：在等哪几个 → 正在重启 → 好了。"""
    def note(self, **kw):
        devpanel._save_notes({"items": [dict({"key": "7", "state": "ship", "wait": True, "issue": 7, "pr": 8,
                                              "chat": {"id": "need"}, "at": time.time()}, **kw)]})

    def test_phases(self):
        self.assertIsNone(self.d.restart_wait())
        self.busy("/plat", "c1", "t1")
        self.busy("/plat", "kept", "t1", kept=True)
        self.busy("/bot", "x", "t2")
        self.d.caller = {"process": "/plat", "chat": "c1"}
        self.note()
        self.assertIsNone(self.d._enqueue(["#7"]))
        w = self.d.restart_wait()
        self.assertEqual((w["phase"], w["left"], w["who"], w["labels"], w["chats"]),
                         ("queue", 1, [{"title": "c1"}], ["#7"], ["c1", "need"]))    # 只看网页平台自己在等谁
        self.idle("/plat", "c1")
        self.busy("/plat", "c2", "t5")        # 后来才开始的也等
        self.assertEqual(self.d.restart_wait()["who"], [{"title": "c2"}])
        drain.cancel("/plat")                 # 已经停了、还没换上新版本
        w = self.d.restart_wait()
        self.assertEqual((w["phase"], w["chats"], "left" in w), ("restart", ["need"], False))
        self.note(wait=False)                 # 换上了；别的机器人还在等不影响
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

    def test_try_shows_too(self):
        """不是上线、只是切换试用：发起的对话里也有等待条。"""
        drain.ask("/plat", label="切到 #9", caller={"process": "/plat", "chat": "c1"})
        w = self.d.restart_wait()
        self.assertEqual((w["phase"], w["label"], w["chats"]), ("queue", "切到 #9", ["c1"]))

    def test_stopping_is_not_done(self):
        """已经在停、还没起来：还是「正在重启」，不能先说已生效。"""
        drain.ask("/plat", label="切到 #9", caller={"process": "/plat", "chat": "c1"})
        d = drain.take("/plat", drain.load("/plat"))
        w = self.d.restart_wait()
        self.assertEqual((w["phase"], w["label"], w["chats"]), ("restart", "切到 #9", ["c1"]))
        drain._write(drain._f("/plat", drain.DOING), dict(d, pid=1))         # 新起来的平台看：停的不是我，好了
        self.assertIsNone(self.d.restart_wait())

    def test_silent_shown(self):
        """网页平台一直不回答：等待条说没有响应，不显示成在等几个对话。"""
        registry.write_state("/plat", caps=[drain.CAP])
        drain.ask("/plat", label="切到 #9", caller={"process": "/plat", "chat": "c1"})
        self.assertIsNone(self.d.restart_wait()["problem"])
        drain.edit("/plat", touched=time.time() - drain.SILENT - 1)
        self.assertEqual(self.d.restart_wait()["problem"], "网页平台没有响应")
        self.assertTrue(next(p for p in self.d._queue_view()["procs"] if p["name"] == "网页平台")["silent"])

    def test_stale_restart_not_shown(self):
        self.note(at=time.time() - devpanel.RESTART_SHOW - 5, hide=True)
        self.assertIsNone(self.d.restart_wait())
        self.note(hide=True)                  # 顶部推送关掉了也照样显示
        self.assertEqual(self.d.restart_wait()["phase"], "restart")


if __name__ == "__main__":
    unittest.main()
