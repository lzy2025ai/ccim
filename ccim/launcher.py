"""启动器（#1170）：ccim 的后台进程只由它启动。

它是 ccim 进程的父进程：系统托管（launchd / systemd）跑的是它，不是 ccim 本身。重启时 ccim 退出，它照停之前写好的计划换代码、
起新版，起不来依次换稳定版、停之前那一版；起来了继续守着。所以停掉之后由谁来起只有一个答案，也不会起两次。

只用标准库、不导入 ccim：daemon.launcher() 把这个文件按内容命名拷到 ~/.ccim/launcher/，用 Python 本体（不是 venv 里的）跑，
换哪个版本的代码都动不到它。改了这个文件，新起的才用新的，正在跑的照旧跑完。

命令行：launcher.py 状态目录 项目路径。状态目录里：
- launch.json           平时跑什么：{"run": 一种跑法, "spare": 起不来时换上的稳定版, "child": 正在跑的进程号}
- restart-doing.json    已经认领的一次重启（drain.take），plan 是停掉之后怎么做
- restart-last.json     结果，由它写
- .launcher.lock        一个项目只有一个启动器；.run.lock 由 ccim 进程活着时拿着，里面写着进程号
一种跑法：{"argv", "env"（空串是去掉）, "desc", "undo"（起它之前先做的几步）, "pre"（起它之前跑的命令，出错不管）}。
一步：{"cmd", "cwd", "want"（做完之后 HEAD 要是这次提交）} 或 {"json": 文件, "lock": 锁文件, "set": 要改的几项}。
"""
import fcntl, json, os, signal, subprocess, sys, time

ONLINE = 60                                   # 起来之后这么久还没连上，算起不来
WATCH = 8                                     # 连上之后再看一会儿，确认不是马上就崩
PAST = 20                                     # 结果留最近几次


class Failed(Exception):
    pass


def read(f):
    try:
        with open(f, encoding="utf-8") as fp:
            d = json.load(fp)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write(f, d):
    tmp = f"{f}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(d, fp, ensure_ascii=False)
    os.replace(tmp, f)


def step(x):
    """做一步。重复做没关系。没做成抛 Failed。"""
    if "json" in x:
        with open(x["lock"], "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            write(x["json"], dict(read(x["json"]), **x["set"]))
        return
    try:
        r = subprocess.run(x["cmd"], cwd=x.get("cwd") or "/", capture_output=True, text=True, timeout=x.get("timeout", 120),
                           stdin=subprocess.DEVNULL, env=dict(os.environ, **(x.get("env") or {})))
    except (OSError, subprocess.SubprocessError) as e:
        raise Failed(str(e)[:200])
    if r.returncode:
        raise Failed(((r.stderr or r.stdout).strip().splitlines() or [f"命令返回 {r.returncode}"])[-1][:200])
    if x.get("want"):
        head = subprocess.run(["git", "-C", x["cwd"], "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        if head != x["want"]:
            raise Failed(f"代码停在 {head[:7]}，不是要换的 {x['want'][:7]}")


class Launcher:
    def __init__(self, pd, path):
        self.pd, self.path = pd, path
        self.owe = None                       # 没写进去的结果：(什么时候再试, 哪一次, 结果)
        self.child, self.off = None, False    # off：让我停的（关停、注销、关机）
        self.lock = open(self.f(".launcher.lock"), "a+")

    def f(self, name):
        return os.path.join(self.pd, name)

    def say(self, *a):
        print(time.strftime("%Y-%m-%d %H:%M:%S"), "启动器：", *a, flush=True)

    # ----- 正在跑的那个 -----

    def holder(self):
        """拿着运行锁的进程号：上一个启动器没了、它留下的 ccim 还在跑。没有返回 None。"""
        with open(self.f(".run.lock"), "a+") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return None
            except OSError:
                f.seek(0)
                s = f.read().strip()
                return int(s) if s.isdigit() else 0

    def left(self):
        """不会拿运行锁的旧版本：看上次记着的子进程还在不在。"""
        pid = read(self.f("launch.json")).get("child")
        r = subprocess.run(["ps", "-ww", "-o", "args=", "-p", str(pid)], capture_output=True, text=True).stdout if pid else ""
        return pid if f" run {self.path} --channel " in r else None

    def alive(self):
        return self.child.poll() is None if self.child else (self.holder() is not None or self.left() is not None)

    def kill(self, sig):
        pid = self.child.pid if self.child else self.holder() or self.left()
        if pid and self.alive():
            try:
                os.kill(pid, sig)
            except OSError:
                pass

    def stop(self, *_):
        self.off = True
        self.kill(signal.SIGTERM)

    # ----- 起 -----

    def up(self, run):
        """起这一种，等它连上、再看一会儿。起不来就收拾干净（它是我起的、还没接过活）并抛 Failed。"""
        for c in run.get("pre") or []:
            try:
                subprocess.run(c["cmd"], cwd="/", timeout=60, stdin=subprocess.DEVNULL, env=self.env(c))
            except (OSError, subprocess.SubprocessError) as e:
                self.say("准备没做成", e)
        if self.off:
            raise Failed("已关停")
        began = time.time()
        try:
            self.child = subprocess.Popen(run["argv"], cwd=self.path, stdin=subprocess.DEVNULL, start_new_session=True,
                                          env=dict(self.env(run), CCIM_LAUNCH=str(os.getpid())))      # 它据此认出是我起的，不是的不接单（cli.run）
        except OSError as e:
            raise Failed(str(e))
        try:
            write(self.f("launch.json"), dict(read(self.f("launch.json")), child=self.child.pid))
        except OSError:
            pass
        if self.off:
            self.kill(signal.SIGTERM)
        seen = None
        while True:
            if self.child.poll() is not None:
                st = read(self.f("state.json"))
                mine = (st.get("error_at") or "") >= time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(began))
                raise Failed((st.get("error") if mine and st.get("error") else None) or f"启动后很快退出了（{self.child.returncode}）：{self.tail()}")
            st, now = read(self.f("state.json")), time.time()
            if st.get("pid") == self.child.pid and st.get("online"):
                seen = seen or now
                if now - seen >= WATCH:
                    return
            elif not seen and now - began > ONLINE:
                self.kill(signal.SIGTERM)
                try:
                    self.child.wait(10)
                except subprocess.TimeoutExpired:
                    self.child.kill()
                    self.child.wait()
                raise Failed(f"{ONLINE} 秒还没连上")
            time.sleep(0.2)

    def env(self, run):
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH" and not k.startswith("CCIM_")}
        env.update(run.get("env") or {})
        return {k: v for k, v in env.items() if v != ""}

    def tail(self):
        try:
            with open(self.f("ccim.log"), encoding="utf-8", errors="replace") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - 4000))
                return ([x.strip() for x in f.read().splitlines() if x.strip()] or ["没有输出"])[-1][:300]
        except OSError:
            return "没有日志"

    # ----- 重启 -----

    def doing(self):
        """认领了、还没有结果的那一次。有了结果、只是文件没删掉的不再做一遍。"""
        d = read(self.f("restart-doing.json"))
        if d and not d.get("stuck") and d.get("id") in (read(self.f("restart-last.json")).get("past") or {}):
            try:
                os.unlink(self.f("restart-doing.json"))
            except OSError:
                pass
            return {}
        return d

    def mark(self, d, **kw):
        d.update(kw)
        try:
            write(self.f("restart-doing.json"), d)
        except OSError as e:                  # 磁盘满了：记不下来也要接着起
            self.say("做到哪一步没记下来", e)

    def swap(self, d):
        """停掉了：换代码、起来。返回起来了没有。"""
        plan, err, errs = d.get("plan") or {}, None, []
        self.mark(d, stage="stopped")
        try:
            for x in plan.get("steps") or []:
                step(x)
        except (Failed, OSError, KeyError) as e:
            err = str(e) or type(e).__name__
            self.say("新代码没换上", err)
        ran, runs = [], plan.get("runs") or []
        if err:                               # 代码没换上：先用停之前那一版（排在最后）
            runs = runs[-1:] + runs[:-1]
        for i, run in enumerate(runs):
            if run["argv"] in ran and not run.get("undo"):      # 稳定版就是刚才没起来的那个
                continue
            ran.append(run["argv"])
            self.mark(d, stage="starting", back=bool(i), desc=run.get("desc"), err=err or (errs[0] if errs else None))
            try:
                for x in run.get("undo") or []:
                    step(x)
                self.up(run)
            except (Failed, OSError, KeyError) as e:
                if self.off:
                    return False
                errs.append(str(e) or type(e).__name__)
                self.say(run.get("desc"), "没起来：", errs[-1])
                continue
            self.keep(run, plan.get("spare"))
            self.good(d)
            return True
        self.done(d, ok=False, online=False, back=False, err=err or "；".join(errs)[:500])
        return False

    def good(self, d):
        """起来了。"""
        self.done(d, ok=not d.get("back") and not d.get("err") and not d.get("stuck"), online=True, back=bool(d.get("back")), desc=d.get("desc"), err=d.get("err"))

    def keep(self, run, spare=None):
        """以后开机、崩溃都跑这一种，它起不来换 spare。写不进去不影响已经在线的。"""
        try:
            write(self.f("launch.json"), dict(read(self.f("launch.json")), run={k: run[k] for k in ("argv", "env", "desc") if k in run},
                                               **({"spare": spare} if spare else {})))
        except OSError as e:
            self.say("这次的跑法没记下来", e)

    def done(self, d, **res):
        """写结果。磁盘满了写不进去的先欠着，守着的时候再补：平台已经在线了，不能因为这个动它。"""
        self.owe = None
        try:
            with open(self.f(".restart-ask.lock"), "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                old = read(self.f("restart-last.json"))
                past = dict(list((old.get("past") or {}).items())[-PAST:], **{i: res["ok"] for i in d.get("ids") or [d.get("id")]})
                write(self.f("restart-last.json"), dict(res, id=d.get("id"), at=time.time(), past=past))
                os.unlink(self.f("restart-doing.json"))
        except OSError as e:
            self.say("结果没记下来", e)
            self.owe = (time.time() + 10, d, res)

    # ----- 守着 -----

    def first(self):
        """平时的启动。代码坏到一点都没跑起来时换稳定版；连不上网这类照实退出，由系统隔一会儿再拉。"""
        c = read(self.f("launch.json"))
        if not c.get("run"):
            raise Failed("没有记着要跑什么")
        began = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            self.up(c["run"])
        except Failed as e:
            if self.off or not c.get("spare") or c["spare"]["argv"] == c["run"]["argv"] or (read(self.f("state.json")).get("started") or "") >= began:
                raise
            self.say("没起来，换稳定版：", e)
            self.up(c["spare"])

    def main(self):
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        while True:                           # 前一个启动器还在（正在退）：等它
            try:
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if self.off:
                    return 0
                time.sleep(0.2)
        try:
            self.lock.truncate(0)
            self.lock.write(str(os.getpid()))
            self.lock.flush()
        except OSError as e:                  # 磁盘满了也要接着起，进程号只是给别人看的
            self.say("进程号没记下来", e)
        orphan = self.holder() if self.holder() is not None else self.left()     # 上一个启动器没了，它起的还在跑：接着守，不再起一个
        if orphan is None and not self.start():
            return 0 if self.off else 1
        while True:
            while self.alive():
                d = self.doing()
                pid = self.child.pid if self.child else orphan
                if d.get("kill") and d.get("pid") == pid:      # 用户要求结束停不下来的那个
                    self.kill(signal.SIGKILL)
                if d.get("plan") and not d.get("pid") and d.get("stage") == "claimed":      # 认领时它还没起来：现在请它停，它看到自己的进程号就退
                    self.mark(d, pid=pid)
                if orphan and d.get("stage") == "starting" and d.get("pid") != orphan:      # 上一个启动器刚起好它就没了，结果还没写
                    st = read(self.f("state.json"))
                    if st.get("pid") == orphan and st.get("online"):
                        self.good(d)
                if self.owe and time.time() > self.owe[0]:
                    self.done(self.owe[1], **self.owe[2])
                time.sleep(0.2 if self.child else 1)
            code, self.child, orphan = self.child.returncode if self.child else 1, None, None
            if self.off:
                return 0
            d = self.doing()
            if d.get("plan"):
                if not self.swap(d):
                    return 0 if self.off else 1
            elif read(self.f("state.json")).get("quit") or code == 0:
                return 0
            else:                             # 崩了：和以前一样由系统隔一会儿拉起来
                self.say("进程退出了", code)
                return 1

    def start(self):
        err = None
        if not self.doing().get("plan"):
            try:
                self.first()
                return True
            except (Failed, OSError) as e:
                err = e
        d = self.doing()                      # 刚起来、还在看它稳不稳的时候就被认领，它自己退了：不是起不来，照计划换
        if d.get("plan") and not self.off:
            return self.swap(d)
        self.say("没起来：", err)
        return False


if __name__ == "__main__":
    sys.exit(Launcher(sys.argv[1], sys.argv[2]).main())
