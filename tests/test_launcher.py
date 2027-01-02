"""启动器（#1170）：后台的 ccim 只由它启动，换代码、起不来换别的版本、写结果都在这里。
启动器是真的进程，用 Python 本体单独跑；它起的 ccim 是一段假的（PROG），全在临时目录里。"""
import json, os, signal, subprocess, sys, time, unittest
from unittest.mock import patch

from ccim import cli, daemon, drain, launcher, registry, runtime
from tests.test_appconn import TmpHome

# 假的 ccim：拿着运行锁、写状态、看到自己被认领就退。bad 一起来就报错，deaf 怎么请都不退
PROG = """
import fcntl, json, os, signal, sys, time
pd, ver, how = sys.argv[1], sys.argv[2], sys.argv[3]
open(os.path.join(pd, "began.log"), "a").write(f"{ver} {os.environ.get('CCIM_LAUNCH') == str(os.getppid())}\\n")
if how == "bad":
    sys.exit("新代码坏了")
lock = open(os.path.join(pd, ".run.lock"), "a")
fcntl.flock(lock, fcntl.LOCK_EX)
lock.truncate(0); lock.write(str(os.getpid())); lock.flush()
off = []
signal.signal(signal.SIGTERM, lambda *a: how == "deaf" or off.append(1))
def put(**k):
    f = os.path.join(pd, "state.json")
    json.dump(k, open(f + ".t", "w")); os.replace(f + ".t", f)
put(pid=os.getpid(), online=True, started=time.strftime("%Y-%m-%d %H:%M:%S"), python=ver)
while not off:
    time.sleep(0.05)
    try:
        d = json.load(open(os.path.join(pd, "restart-doing.json")))
    except (OSError, ValueError):
        continue
    if d.get("pid") == os.getpid() and how != "deaf":
        break
"""


def git(d, *a):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@e", "-C", d, *a], capture_output=True, text=True, check=True).stdout.strip()


class LaunchCase(TmpHome):
    def setUp(self):
        super().setUp()
        self.h = os.path.realpath(os.path.join(self.tmp.name, "p"))
        os.makedirs(self.h)
        self.pd, self.ps = registry.pdir(self.h), []
        self.prog = os.path.join(self.tmp.name, "prog.py")
        with open(self.prog, "w") as f:
            f.write(PROG)
        self.addCleanup(self.clean)

    def clean(self):
        for p in self.ps:
            p.poll() is None and p.kill()
            p.wait()
        pid = (self.read("state.json") or {}).get("pid")
        if pid and pid != os.getpid() and self.prog in daemon._cmdline(pid):
            os.kill(pid, signal.SIGKILL)

    def recipe(self, ver, how="ok", **kw):
        return dict({"argv": [sys.executable, self.prog, self.pd, ver, how], "env": {}, "desc": ver}, **kw)

    def read(self, name):
        return drain._read(os.path.join(self.pd, name))

    def began(self):
        with open(os.path.join(self.pd, "began.log")) as f:
            return [x.split()[0] for x in f]

    def boss(self, run=None, **kw):
        if run:
            drain._write(os.path.join(self.pd, "launch.json"), dict(kw, run=run))
        py, f = daemon.launcher()
        code = f"import sys; sys.argv = sys.argv[1:]; s = open(sys.argv[0]).read().replace('WATCH = 8 ', 'WATCH = 0.5 '); exec(compile(s, sys.argv[0], 'exec'))"
        p = subprocess.Popen([py, "-I", "-S", "-c", code, f, self.pd, self.h], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.ps.append(p)
        return p

    def until(self, f, secs=15):
        end = time.time() + secs
        while time.time() < end:
            v = f()
            if v:
                return v
            time.sleep(0.05)
        self.fail(f"等不到，doing={self.read('restart-doing.json')} last={self.read('restart-last.json')} state={self.read('state.json')}")

    def claim(self, runs, steps=(), **kw):
        d = dict({"id": "r1", "pid": (self.read("state.json") or {}).get("pid"), "stage": "claimed", "plan": {"steps": list(steps), "runs": runs}}, **kw)
        drain._write(os.path.join(self.pd, "restart-doing.json"), d)
        return self.until(lambda: not self.read("restart-doing.json") and self.read("restart-last.json"))

    def on(self, ver):
        return self.until(lambda: (self.read("state.json") or {}).get("python") == ver and self.read("state.json"))


class LaunchTests(LaunchCase):
    def test_swap_once(self):
        """平台退出之后先换代码再起，只起一次，起的那个认得出是它起的；以后平时也跑这一版。"""
        p = self.boss(self.recipe("旧"))
        self.on("旧")
        f = os.path.join(self.tmp.name, "steps")
        r = self.claim([self.recipe("新"), self.recipe("旧")], [{"cmd": ["sh", "-c", f"cat {self.pd}/began.log > {f}"]}])
        self.assertEqual((r["ok"], r["online"], r["back"], r["past"]), (True, True, False, {"r1": True}))
        with open(f) as fp:
            self.assertEqual(fp.read(), "旧 True\n")       # 换代码的时候新的还没起
        self.assertEqual((self.began(), self.read("launch.json")["run"]["desc"], p.poll()), (["旧", "新"], "新", None))

    def test_falls_back(self):
        """新的起不来：换稳定版；稳定版也不行：代码换回去，用停之前那一版。都不行就说不在线。"""
        self.boss(self.recipe("旧"))
        self.on("旧")
        f = os.path.join(self.tmp.name, "undo")
        undo = [{"cmd": ["touch", f]}]
        r = self.claim([self.recipe("新", "bad"), self.recipe("稳"), self.recipe("旧", undo=undo)])
        self.assertEqual((r["ok"], r["online"], r["back"], r["desc"], os.path.exists(f)), (False, True, True, "稳", False))
        self.assertIn("很快退出了", r["err"])
        r = self.claim([self.recipe("新", "bad"), self.recipe("稳", "bad"), self.recipe("旧", undo=undo)], id="r2")
        self.assertEqual((r["ok"], r["back"], r["desc"], os.path.exists(f)), (False, True, "旧", True))
        r = self.claim([self.recipe("新", "bad")], id="r3")
        self.assertEqual((r["ok"], r["online"], self.ps[0].wait(10)), (False, False, 1))      # 交回系统隔一会儿再拉

    def test_code_not_swapped(self):
        """代码没换上：用停之前那一版起来，说在线、没换成。"""
        self.boss(self.recipe("旧"))
        self.on("旧")
        r = self.claim([self.recipe("新"), self.recipe("旧")], [{"cmd": ["sh", "-c", "echo 不是快进 >&2; exit 1"]}])
        self.assertEqual((r["ok"], r["online"], r["back"], r["desc"], r["err"]), (False, True, False, "旧", "不是快进"))

    def test_broken_code_at_login(self):
        """开机时代码坏了、起不来：换稳定版。代码没坏、只是连不上的不换，照旧由系统再试。"""
        self.boss(self.recipe("旧", "bad"), spare=self.recipe("稳"))
        self.on("稳")
        self.assertEqual(self.read("launch.json")["run"]["desc"], "旧")      # 下次还先试它

    def test_boss_killed_child_kept(self):
        """启动器没了、它起的还在跑：新的启动器接着守，不再起一个，照样能重启。"""
        self.boss(self.recipe("旧"))
        self.on("旧")
        self.ps[0].kill()
        self.ps[0].wait()
        b = self.boss()
        self.until(lambda: daemon.launching(self.h) == b.pid)
        time.sleep(0.5)
        self.assertEqual(self.began(), ["旧"])
        self.assertTrue(self.claim([self.recipe("新")])["ok"])
        self.assertEqual(self.began(), ["旧", "新"])

    def test_boss_killed_halfway(self):
        """换到一半启动器没了：系统再拉起来的接着做完同一次；起好了只差写结果的，只补结果。"""
        d = {"id": "r1", "pid": 1, "stage": "stopped", "plan": {"steps": [], "runs": [self.recipe("新")]}}
        drain._write(os.path.join(self.pd, "restart-doing.json"), d)
        self.boss(self.recipe("旧"))
        self.assertTrue(self.until(lambda: self.read("restart-last.json"))["ok"])
        self.ps[0].kill()
        self.ps[0].wait()
        drain._write(os.path.join(self.pd, "restart-doing.json"), dict(d, id="r2", stage="starting", back=False, desc="新"))
        self.boss()
        r = self.until(lambda: not self.read("restart-doing.json") and self.read("restart-last.json"))
        self.assertEqual((r["id"], r["ok"], self.began()), ("r2", True, ["新"]))

    def test_result_kept_from_rerun(self):
        """结果写了、认领的文件没来得及删：不再做一遍。"""
        drain._write(os.path.join(self.pd, "restart-last.json"), {"id": "r1", "ok": True, "past": {"r1": True}})
        drain._write(os.path.join(self.pd, "restart-doing.json"), {"id": "r1", "pid": 1, "plan": {"runs": [self.recipe("新")]}})
        self.boss(self.recipe("旧"))
        self.on("旧")
        self.assertEqual((self.began(), self.read("restart-doing.json")), (["旧"], None))

    def test_claimed_while_starting(self):
        """认领时平台没在跑、启动器正好把它拉起来了：请它停，再照计划换。"""
        self.boss(self.recipe("旧"))
        self.on("旧")
        self.assertTrue(self.claim([self.recipe("新")], pid=None)["ok"])
        self.assertEqual(self.began(), ["旧", "新"])

    def test_stop(self):
        """关停：带着 ccim 一起退，不再拉起来。"""
        p = self.boss(self.recipe("旧"))
        pid = self.on("旧")["pid"]
        p.terminate()
        self.assertEqual(p.wait(10), 0)
        self.until(lambda: self.prog not in daemon._cmdline(pid))

    def test_second_boss_waits(self):
        """同时来了两个启动器：后来的等着，不起第二个。"""
        self.boss(self.recipe("旧"))
        self.on("旧")
        b = self.boss()
        time.sleep(1)
        self.assertEqual((self.began(), b.poll()), (["旧"], None))

    def test_kill_only_when_asked(self):
        """停不下来的不强杀；用户要求结束它，核实是它才结束，再用原来的版本起来。"""
        self.boss(self.recipe("旧", "deaf"))
        pid = self.on("旧")["pid"]
        drain._write(os.path.join(self.pd, "restart-doing.json"), {"id": "r1", "pid": pid, "stuck": True, "plan": {"steps": [], "runs": [self.recipe("原")]}})
        time.sleep(1)
        self.assertEqual(self.read("state.json")["pid"], pid)
        with patch.object(registry, "get", lambda p: {"kind": "platform", "channel": "web"}), patch.object(daemon, "running", lambda p: (pid, "bg")), \
                patch.object(daemon, "_is_mine", lambda p, path: p == pid):
            r = runtime.kill(self.h)
        self.assertEqual((r["ok"], r["online"]), (False, True))
        self.assertNotEqual(self.on("原")["pid"], pid)

    def test_disk_full(self):
        """平台已经在线、结果写不进去：不动它，隔一会儿补写。"""
        x = launcher.Launcher(self.pd, self.h)
        self.addCleanup(x.lock.close)
        d = {"id": "r1", "pid": 1, "plan": {"runs": [self.recipe("新")]}}
        drain._write(os.path.join(self.pd, "restart-doing.json"), d)
        with patch.object(launcher, "write", side_effect=OSError("磁盘满了")), patch.object(launcher, "WATCH", 0.1), patch.object(x, "say"):
            self.assertTrue(x.swap(d))
        self.assertIsNone(x.child.poll())
        self.assertTrue(x.owe)
        x.done(*x.owe[1:2], **x.owe[2])
        self.assertEqual((self.read("restart-last.json")["ok"], self.read("restart-doing.json"), x.owe), (True, None, None))
        x.stop()
        x.child.wait(10)


class EntryTests(LaunchCase):
    """谁能起、托管配置什么时候动。"""
    def test_only_started_by_launcher(self):
        """后台的 ccim 不是启动器起的：不接单，换成启动器来起。"""
        for env, want in ((str(os.getppid()), False), ("1", True), (None, True)):
            did = []
            with patch.object(registry, "get", lambda p: {"channel": "web"}), patch.object(cli, "_logging", lambda m: None), patch.object(cli.os, "chdir", lambda p: None), \
                    patch.object(daemon, "adopt", lambda *a: did.append("换成启动器") or sys.exit()), patch.object(daemon, "run_lock", lambda p: sys.exit()), \
                    patch.dict(os.environ, {"CCIM_LAUNCH": env} if env else {}), self.assertRaises(SystemExit):
                cli.run(self.h, "always")
            self.assertEqual(bool(did), want, env)
            self.assertNotIn("CCIM_LAUNCH", os.environ)

    def test_adopt(self):
        """旧的托管配置直接跑 ccim：记下怎么跑的，托管配置改成跑启动器，同一个进程接着当启动器。"""
        ran, put = [], []
        with patch.object(daemon.os, "execv", lambda *a: ran.append(a)), patch.object(daemon, "is_always", lambda p: True), patch.object(daemon, "_write_service", put.append), \
                patch.object(runtime, "stable_python", lambda v=None: None), patch.dict(os.environ, {"PYTHONPATH": "/wt"}):
            daemon.adopt(self.h, "web", "always")
        argv = ran[0][1]
        self.assertEqual((argv[1:3], argv[4:], put), (["-I", "-S"], [self.pd, self.h], [self.h]))
        self.assertTrue(argv[3].startswith(os.path.join(registry.HOME, "launcher")))
        self.assertEqual((self.read("launch.json")["run"]["argv"][0], self.read("launch.json")["run"]["env"]["PYTHONPATH"]), (sys.executable, "/wt"))

    def test_service_written_before_unload(self):
        """托管配置写不进去（磁盘满了）：旧的托管没撤，原来的配置还在。没变的不重写。"""
        f, did = os.path.join(self.tmp.name, "x.plist"), []
        with patch.object(daemon, "plist_path", lambda p: f), patch.object(daemon.sys, "platform", "darwin"), patch.object(daemon, "_launchctl", lambda *a: did.append(a)), \
                patch.object(runtime, "stable_python", lambda v=None: None), patch.object(runtime, "which", lambda *a: ("/py", "开发版")):
            daemon._write_service(self.h)
            with open(f) as fp:
                old = fp.read()
            at = os.stat(f).st_ino
            daemon._write_service(self.h)
            self.assertEqual(os.stat(f).st_ino, at)
            with open(f, "w") as fp:
                fp.write("旧的")
            with patch.object(daemon.os, "replace", side_effect=OSError("磁盘满了")), self.assertRaises(OSError):
                daemon.start_always(self.h, "web")
            with open(f) as fp:
                self.assertEqual(fp.read(), "旧的")
        self.assertEqual(did, [])
        self.assertIn("launcher-", old)
        self.assertNotIn("ccim.cli", old)

    def test_not_stopped_if_cannot_write(self):
        """还不归启动器管的：要跑什么先写好再停，写不进去就不停。"""
        with patch.object(registry, "get", lambda p: {"channel": "web"}), patch.object(daemon, "running", lambda p: (1, "always")), patch.object(daemon, "is_always", lambda p: True), \
                patch.object(runtime, "stable_python", lambda v=None: None), patch.object(runtime, "which", lambda *a: ("/py", "开发版")), \
                patch.object(daemon, "ready", side_effect=OSError("磁盘满了")), patch.object(registry, "read_state", lambda p: {}), patch.object(drain, "state_rows", lambda *a: []), \
                patch.object(drain, "parked", lambda a: None), patch.object(drain.time, "sleep", lambda s: None):
            drain.ask(self.h, now=True)
            self.assertIsNone(drain.run(self.h, self.fail, prepare=lambda a: runtime._plan(self.h, a)))
        self.assertIn("磁盘满了", drain.last(self.h)["msg"])
        self.assertIsNone(drain.doing(self.h))


class PlanTests(LaunchCase):
    """真的 git 仓库，主目录和试用的工作目录各有各的提交。"""
    def setUp(self):
        super().setUp()
        t = os.path.realpath(self.tmp.name)
        self.main, self.wt, self.up = os.path.join(t, "main"), os.path.join(t, "wt"), os.path.join(t, "up")
        os.makedirs(os.path.join(self.up, "ccim"))
        git(self.up, "init", "-q", "-b", "main")
        self.a = self.commit(self.up, "1")
        subprocess.run(["git", "clone", "-q", self.up, self.main], check=True)
        git(self.main, "worktree", "add", "-q", "-b", "issue-9-x", self.wt)
        self.t = self.commit(self.wt, "试用")
        self.b = self.commit(self.up, "2")
        runtime._save_channel(**{"try": {"label": "#9", "src": self.wt, "branch": "issue-9-x"}})
        for p in (patch.object(runtime, "code_dir", lambda: self.wt), patch.object(registry, "get", lambda p: {"channel": "web"}), patch.object(daemon, "is_always", lambda p: False),
                  patch.object(runtime, "which", lambda *a: ("/dev/py", "开发版")), patch.object(runtime, "stable_python", lambda v=None: None), patch.object(daemon, "launching", lambda p: 5)):
            p.start()
            self.addCleanup(p.stop)
        drain._write(os.path.join(self.pd, "launch.json"), {"run": {"argv": ["/dev/py"], "env": {"PYTHONPATH": self.wt}, "desc": "x"}})

    def commit(self, d, text):
        for n in ("keeper.py", "drain.py", "x.py"):
            os.makedirs(os.path.join(d, "ccim"), exist_ok=True)
            with open(os.path.join(d, "ccim", n), "w") as f:
                f.write(f"# {text}\n")
        git(d, "add", "-A")
        git(d, "commit", "-qm", text)
        return git(d, "rev-parse", "HEAD")

    def test_trial_to_main_and_back(self):
        """正在试用：换的、退回的都是主目录，试用的工作目录不动；退回去核对真的回到了原来那次提交，试用也换回来。"""
        plan = runtime._plan(self.h, {"steps": {"pull": self.b, "try": None}})["plan"]
        for x in plan["steps"]:
            launcher.step(x)
        self.assertEqual((git(self.main, "rev-parse", "HEAD"), git(self.wt, "rev-parse", "HEAD"), runtime._channel()["try"]), (self.b, self.t, None))
        new, old = plan["runs"]
        self.assertEqual((new["env"].get("PYTHONPATH"), old["env"]["PYTHONPATH"]), (None, self.wt))
        for x in old["undo"]:
            launcher.step(x)
        self.assertEqual((git(self.main, "rev-parse", "HEAD"), git(self.wt, "rev-parse", "HEAD"), runtime._channel()["try"]["label"]), (self.a, self.t, "#9"))
        with self.assertRaises(launcher.Failed):
            launcher.step(dict(old["undo"][0], want=self.b))

    def test_target_not_there(self):
        """要上的那次提交本地没有、又取不到：不拿上次取到的凑数，抛错不停；取得到就用它。"""
        git(self.main, "remote", "set-url", "origin", "/没有这个仓库")
        with self.assertRaisesRegex(RuntimeError, "取不到"):
            runtime._plan(self.h, {"steps": {"pull": self.b}})
        git(self.main, "remote", "set-url", "origin", self.up)
        self.assertIn(self.b, runtime._plan(self.h, {"steps": {"pull": self.b}})["plan"]["steps"][0]["cmd"])

    def test_nothing_running(self):
        """没有在跑的开发版：切回 main 当场生效。"""
        with patch.object(runtime, "dev_projects", lambda: []):
            self.assertEqual(runtime.set_try("main", steps={"pull": self.b})[0], "main")
        self.assertEqual((runtime._channel()["try"], git(self.main, "rev-parse", "HEAD")), (None, self.b))

    def test_use_stable(self):
        """指定用哪个稳定版恢复：没有的、坏的说清楚、不改设置。"""
        st, up = os.path.join(registry.HOME, "stable"), []
        for v, code in (("1-good", "exit 0"), ("1-bad", "echo ImportError: x >&2; exit 1")):
            os.makedirs(os.path.join(st, v, "bin"))
            with open(os.path.join(st, v, "bin", "python"), "w") as f:
                f.write(f"#!/bin/sh\n{code}\n")
            os.chmod(f.name, 0o755)
        find = lambda v=None: next((p for p in [os.path.join(st, v or "x", "bin", "python")] if os.path.exists(p)), None)
        with patch.object(runtime, "stable_python", find), patch.object(registry, "update", lambda p, **k: up.append(k)):
            for v, word in (("1-none", "1-good"), ("1-bad", "ImportError")):
                with self.assertRaisesRegex(SystemExit, word):
                    runtime.use_stable(self.h, v)
            self.assertEqual(up, [])
            runtime.use_stable(self.h, "1-good")
        self.assertEqual(up, [{"runtime": "stable", "stable_version": "1-good"}])

    def test_spare_kept_up_to_date(self):
        """每次重启都把「起不来时换上的稳定版」换成现在的；启动器记着的稳定版清理时不删。"""
        st = os.path.join(registry.HOME, "stable")
        for v in ("1-old", "1-x"):
            os.makedirs(os.path.join(st, v, "bin"))
            with open(os.path.join(st, v, "bin", "python"), "w") as f:
                f.write("#!/bin/sh\n")
            os.chmod(f.name, 0o755)
        py = os.path.join(st, "1-old", "bin", "python")
        with patch.object(runtime, "stable_python", lambda v=None: py):
            plan = runtime._plan(self.h, {})["plan"]
        self.assertEqual(plan["spare"]["argv"][0], py)
        x = launcher.Launcher(self.pd, self.h)
        x.keep(plan["runs"][0], plan["spare"])
        x.lock.close()
        with patch.object(registry, "all_projects", lambda: {self.h: {}}), patch.object(daemon, "running", lambda p: None):
            runtime._prune()
        self.assertEqual(sorted(d for d in os.listdir(st) if os.path.isdir(os.path.join(st, d))), ["1-old"])


if __name__ == "__main__":
    unittest.main()
