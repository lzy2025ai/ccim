"""ccim ship（#230）：对话里上线 ccim 的需求；对话里直接 gh pr merge ccim 的仓库会被拦下。"""
import asyncio
import contextlib
import io
import subprocess
import tempfile
import time
import types
import unittest
from unittest.mock import patch

from ccim import cli, devpanel, runtime, session


class ShipTests(unittest.TestCase):
    ahead = 0

    def run_ship(self, check, jobs, env=None):
        calls, it = [], iter(jobs)
        self.bodies = {}

        def api(path, body=None):
            calls.append(path)
            self.bodies[path] = body
            if path == "/api/dev/check":
                return check
            if path == "/api/dev/ship":
                return {"ok": True, "ahead": self.ahead}
            j = dict(next(it))
            line = j.pop("line", None)        # 上线队列（#1104）；以前的平台没有
            return {"job": dict(j, at=time.time()), **({"line": line} if line is not None else {})}
        out = io.StringIO()
        env = env or {}
        with patch.object(cli, "_platform_api", api), patch("time.sleep", lambda s: None), contextlib.redirect_stdout(out), \
                patch.dict("os.environ", env) as e:
            for k in ("CCIM_PROCESS", "CCIM_CHAT"):
                if k not in env:
                    e.pop(k, None)
            try:
                cli.cmd_ship(types.SimpleNamespace(prs=["#229", "227"]))
                err = None
            except SystemExit as e:
                err = str(e)
        return calls, out.getvalue(), err

    def test_problem_stops_before_ship(self):
        check = {"items": [{"pr": 229, "issue": 228, "title": "a", "problem": "检查没通过"},
                           {"pr": 227, "issue": 226, "title": "b", "problem": None}]}
        calls, out, err = self.run_ship(check, [])
        self.assertNotIn("/api/dev/ship", calls)
        self.assertIn("检查没通过", out)
        self.assertIn("一个都没动", err)

    def test_ship_waits_for_result(self):
        check = {"items": [{"pr": 227, "issue": 226, "title": "b", "problem": None}]}
        jobs = [{"kind": "ship", "state": "running", "step": "#226 合并"},
                {"kind": "ship", "state": "done", "note": "#226 已上线"}]
        calls, out, err = self.run_ship(check, jobs)
        self.assertIsNone(err)
        self.assertIn("/api/dev/ship", calls)
        self.assertIn("#226 合并", out)
        self.assertIn("#226 已上线", out)

    def test_in_chat_reports_back(self):
        """在对话里运行（#282）：把对话带给平台，列出没合上的，提醒这一轮收尾。"""
        check = {"items": [{"pr": 227, "issue": 226, "title": "b", "problem": None},
                           {"pr": 229, "issue": 228, "title": "a", "problem": None}]}
        jobs = [{"kind": "ship", "state": "done", "note": "#226 已上线", "missed": [{"tag": "#228", "pr": 229, "why": "落后于最新代码"}]}]
        calls, out, err = self.run_ship(check, jobs, {"CCIM_PROCESS": "/p", "CCIM_CHAT": "c1"})
        self.assertIsNone(err)
        self.assertEqual(self.bodies["/api/dev/ship"]["caller"], {"process": "/p", "chat": "c1"})
        self.assertIn("#228 没合上：落后于最新代码", out)
        self.assertIn("这一轮先收尾", out)

    def test_in_chat_queued(self):
        """排队等重启（#672）：说清楚等对话做完再重启，不再说最多等几分钟。"""
        check = {"items": [{"pr": 227, "issue": 226, "title": "b", "problem": None}]}
        jobs = [{"kind": "ship", "state": "done", "queued": True, "note": "#226 已上线，这台 Mac 等手头的对话做完再重启生效"}]
        calls, out, err = self.run_ship(check, jobs, {"CCIM_PROCESS": "/p", "CCIM_CHAT": "c1"})
        self.assertIn("都做完再重启", out)
        self.assertNotIn("最多等", out)

    def test_line_waits_only_for_own(self):
        """上线队列（#1104）：说前面还有几个，自己的合好就回来，不等后面别人的。"""
        check = {"items": [{"pr": 227, "issue": 226, "title": "b", "problem": None}]}
        row = lambda pr, st, **k: dict({"kind": "ship", "pr": pr, "issue": pr - 1, "state": st}, **k)
        run = {"kind": "ship", "state": "running"}
        self.ahead = 1
        jobs = [dict(run, step="#200 合并", line=[row(201, "merge"), row(227, "wait"), row(301, "wait")]),
                dict(run, step="#226 合并", line=[row(201, "missed", why="冲突"), row(227, "merge"), row(301, "wait")]),
                dict(run, step="#300 同步最新代码", line=[row(201, "missed", why="冲突"), row(227, "merged"), row(301, "sync")])]
        calls, out, err = self.run_ship(check, jobs, {"CCIM_PROCESS": "/p", "CCIM_CHAT": "c1"})
        self.assertIsNone(err)
        self.assertIn("排队上线：#226，前面还有 1 个", out)
        self.assertNotIn("#200", out)
        self.assertIn("#226 已合并，后面还有 1 个在上线", out)
        self.assertIn("这一轮先收尾", out)

    def test_line_last_one_and_missed(self):
        check = {"items": [{"pr": 227, "issue": 226, "title": "b", "problem": None}]}
        row = {"kind": "ship", "pr": 227, "issue": 226, "state": "merged"}
        jobs = [{"kind": "ship", "state": "running", "line": [row]}, {"kind": "ship", "state": "done", "note": "#226 已上线，不用重启", "line": [row]}]
        calls, out, err = self.run_ship(check, jobs)
        self.assertIsNone(err)
        self.assertIn("#226 已上线，不用重启", out)
        jobs = [{"kind": "ship", "state": "failed", "error": "x", "line": [dict(row, state="missed", why="检查没通过")]}]
        calls, out, err = self.run_ship(check, jobs)
        self.assertEqual(out.count("检查没通过"), 1)
        self.assertEqual(err, "没有合上的。")

    def test_in_terminal_no_caller(self):
        check = {"items": [{"pr": 227, "issue": 226, "title": "b", "problem": None}]}
        calls, out, err = self.run_ship(check, [{"kind": "ship", "state": "done", "note": "#226 已上线"}])
        self.assertIsNone(self.bodies["/api/dev/ship"]["caller"])
        self.assertNotIn("收尾", out)

    def test_set_try_caller_env(self):
        """平台代为重启时，发起的对话随重启进程的环境带过去，_before_restart 认它。"""
        seen = []
        with patch.object(runtime, "_is_dev_install", lambda: True), patch.object(runtime, "_save_channel", lambda **k: None), \
                patch.object(runtime, "dev_projects", lambda: ["/p"]), patch("ccim.daemon.running", lambda p: (1, "bg")), \
                patch.object(runtime, "schedule_restart", lambda p, **k: seen.append(k["env"])), \
                patch.object(runtime, "proc_label", lambda p: "网页平台"), patch.dict("os.environ", {"CCIM_PROCESS": "/p"}):
            runtime.set_try("main", caller={"process": "/p", "chat": "c1"}, label="上线 #226")
        self.assertEqual(seen[0]["CCIM_CHAT"], "c1")
        self.assertEqual(seen[0]["CCIM_PROCESS"], "/p")
        self.assertEqual(seen[0]["CCIM_RESTART_LABEL"], "上线 #226")

    def test_ship_failure(self):
        check = {"items": [{"pr": 227, "issue": 226, "title": "b", "problem": None}]}
        calls, out, err = self.run_ship(check, [{"kind": "ship", "state": "failed", "error": "合并失败"}])
        self.assertEqual(err, "合并失败")


class MergeHookTests(unittest.TestCase):
    def setUp(self):
        self.c = session.Chat.__new__(session.Chat)
        self.c.b = types.SimpleNamespace(path="/tmp")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.other = self.tmp.name
        subprocess.run(["git", "init", "-q", self.other], check=True)
        subprocess.run(["git", "-C", self.other, "remote", "add", "origin", "https://github.com/someone/other.git"], check=True)
        for p in (patch.object(runtime, "_is_dev_install", lambda: True), patch.object(devpanel, "_repo", lambda: "owner/ccim")):
            p.start()
            self.addCleanup(p.stop)

    def denied(self, cmd, cwd):
        return bool(asyncio.run(self.c._pre_bash({"tool_input": {"command": cmd}, "cwd": cwd}, None, None)))

    def test_repo_flag(self):
        self.assertTrue(self.denied("gh pr merge 1 --squash --repo owner/ccim", "/tmp"))
        self.assertFalse(self.denied("gh pr merge 1 -R someone/other", "/tmp"))

    def test_by_cwd(self):
        with patch.object(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "git@github.com:owner/ccim.git\n", "")):
            self.assertTrue(self.denied("gh pr merge 1 --squash", "/x"))
        self.assertFalse(self.denied("gh pr merge 1 --squash", self.other))

    def test_other_commands(self):
        self.assertFalse(self.denied("gh pr view 1 --repo owner/ccim", "/tmp"))

    def test_not_dev(self):
        with patch.object(runtime, "_is_dev_install", lambda: False), patch.object(runtime, "_channel", lambda: {}):
            self.assertFalse(self.denied("gh pr merge 1 --repo owner/ccim", "/tmp"))


if __name__ == "__main__":
    unittest.main()
