"""重启做到一半，在每个位置把正在做的进程强行结束（#1170）：真的平台、等待的进程、启动器，真的拉代码，底座和 launchd 是假的。
最后都要：只有一个启动器、一个平台在线，请求有结果、不挂着，代码换上了；收下的每条消息按先后正好做一次。
全部在 /tmp 下的临时主目录里，不碰这台电脑真的 ~/.ccim 和 LaunchAgents。"""
import concurrent.futures, http.client, json, os, shutil, signal, socket, subprocess, sys, tempfile, threading, time, unittest

import claude_agent_sdk

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAULTS = os.path.join(ROOT, "tests", "faults")
HOOKS = {"drain.py": 'from . import _faults as _hk\nfor _n in ("take", "restore"):\n    _hk.wrap(globals(), _n, _n)\n',
         "daemon.py": 'from . import _faults as _hk\nsys, _launchctl = _hk.mac(), _hk.launchctl\n_hk.wrap(globals(), "halt", "stop")\n',
         "session.py": 'from . import _faults as _hk\n_hk.wrap(Chat, "handed", "handed")\n',
         "origin.py": "agent_request = lambda *a: False\n", "board.py": "async def refresh_brief(*a, **k): pass\n"}
# 启动器不导入 ccim，自己带上注入的代码
IN_LAUNCHER = f"""sys.path.insert(0, {FAULTS!r})
import hooks as _hk
_hk.wrap(globals(), "step", "swap"), _hk.wrap(Launcher, "up", "start"), _hk.wrap(Launcher, "done", "finish")


"""
# 在哪里杀：名字带 - 是做之前，带 + 是做之后。take、stop 是等待的进程，swap、start、finish 是启动器，逗号隔开是接连杀几个
EXECUTOR = ["none", "slow", "twice", "take-", "take+", "stop-", "stop+", "swap-", "swap+", "start-", "start+", "finish-", "finish+",
            "take+,swap+", "stop+,start+", "swap+,start-", "reboot", "bg:none", "bg:stop+", "bg:swap+", "bg:start+"]
RECEIVER = ["restore-", "restore+", "handed-", "handed+"]
BROKEN = ["broken", "broken:take+,swap+"]     # 新代码一导入就报错
GIVEN = "前面要是已经有同样的一句，就是它"


def git(d, *a):
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@e", "-C", d, *a], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(r.stderr)
    return r.stdout.strip()


class Box:
    """一台「电脑」：自己的主目录、代码目录、launchd、平台。"""
    def __init__(self, base, name, always=True):
        self.h = os.path.join(base, name)
        self.src, self.p, self.py = os.path.join(self.h, "src"), os.path.join(self.h, ".ccim", "platform"), os.path.join(base, "venv", "bin", "python")
        os.makedirs(os.path.join(self.h, ".local", "bin"))
        subprocess.run(["git", "clone", "-q", os.path.join(base, "origin.git"), self.src], check=True)
        with open(os.path.join(self.h, ".local", "bin", "hermes"), "w") as f:
            f.write(f"#!/bin/sh\nexec {sys.executable} {FAULTS}/agent.py\n")
        os.chmod(f.name, 0o755)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("CCIM_", "CLAUDE", "PYTHON"))}
        self.env.update(HOME=self.h, PATH=os.path.join(self.h, ".local", "bin") + os.pathsep + self.env["PATH"], PYTHONUNBUFFERED="1")
        self.always, self.ld = always, None
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.sent, self.chats, self.pd = [], [], None

    def run(self, code):
        r = subprocess.run([self.py, "-P", "-c", "import sys;P=sys.argv[1]\n" + code, self.p], env=self.env, capture_output=True, text=True, timeout=90)
        if r.returncode:
            raise RuntimeError(r.stderr[-1500:] + r.stdout[-500:])
        return r.stdout.strip()

    def login(self):
        """开机登录：launchd 起来，把装着的都拉起来。"""
        up = os.path.join(self.h, "launchd.up")
        os.path.exists(up) and os.unlink(up)
        self.ld = subprocess.Popen([sys.executable, os.path.join(FAULTS, "launchd.py"), self.h], env=self.env, start_new_session=True)
        self.until(lambda: os.path.exists(up), "launchd")

    def up(self):
        self.login()
        os.makedirs(self.p, exist_ok=True)
        self.pd = self.run(f"from ccim import registry;registry.put(P,dict(kind='platform',channel='web',bot_name='网页',port={self.port},paired_at='x'));print(registry.pdir(P))")
        try:
            self.run(f"from ccim import daemon;daemon.{'start_always' if self.always else 'start_background'}(P,'web')")
        except RuntimeError as e:
            raise AssertionError(f"{e}\n{self.trace()}")
        for _ in range(2):
            c = self.api("POST", "/api/chat/new", {"temp": {"base": "hermes"}})[1]["id"]
            self.chats.append(c)
            self.api("POST", "/api/chat/send", {"id": c, "text": "先聊一句"})
        self.until(lambda: len(self.got()) == 2, "聊一句")
        self.until(lambda: not any(c.get("busy") for c in self.state()["chats"].values()), "闲下来")

    def read(self, name):
        try:
            with open(os.path.join(self.pd, name), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def killed(self):
        try:
            with open(os.path.join(self.h, "killed.log")) as f:
                return [x.split()[1] for x in f]
        except OSError:
            return []

    def state(self):
        return self.read("state.json") or {}

    def got(self):
        try:
            with open(os.path.join(self.h, "got.log"), encoding="utf-8") as f:
                return [json.loads(x) for x in f]
        except OSError:
            return []

    def api(self, method, path, body=None, t=25):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=t)
        try:
            c.request(method, path, None if body is None else json.dumps(body), {"X-CCIM": "1", "Host": "127.0.0.1", "Content-Type": "application/json"})
            r = c.getresponse()
            return r.status, json.loads(r.read() or b"{}")
        finally:
            c.close()

    def until(self, f, what, secs=150):
        end = time.time() + secs
        while time.time() < end:
            try:
                v = f()
                if v:
                    return v
            except (OSError, http.client.HTTPException, KeyError, ValueError, TypeError):
                pass
            time.sleep(0.1)
        raise AssertionError(f"等不到：{what}\n" + self.trace())

    def trace(self):
        out = [f"ask={self.read('restart-ask.json')}", f"doing={self.read('restart-doing.json')}", f"last={self.read('restart-last.json')}", f"ps={self.ps()}"]
        for f in (os.path.join(self.pd or "", "restart.log"), os.path.join(self.pd or "", "ccim.log"), os.path.join(self.h, "killed.log")):
            if os.path.exists(f):
                with open(f, encoding="utf-8", errors="replace") as fp:
                    out.append(f"--- {os.path.basename(f)}\n" + fp.read()[-2500:])
        return "\n".join(out)

    def ps(self):
        """这台「电脑」上的 ccim 进程：[(进程号, 命令行)]。"""
        out = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,args="], capture_output=True, text=True).stdout
        return [(int(x.split(None, 1)[0]), x.split(None, 1)[1]) for x in out.splitlines() if ("ccim.cli" in x or "/launcher-" in x) and self.h + "/" in x]

    def send(self, secs=12):
        """从收住开始不停地发，发到它停掉为止。说收到了的记下来。"""
        n, end = len(self.sent), time.time() + secs
        most = n + 24
        while time.time() < end and n < most:
            n += 1
            c, text = self.chats[n % 2], f"话{n}号。"
            try:
                if self.api("POST", "/api/chat/send", {"id": c, "text": text})[0] != 200:
                    return
                self.sent.append((c, text))
            except (OSError, http.client.HTTPException, ValueError):
                return
            time.sleep(0.15)

    def fault(self, points=(), slow=0):
        with open(os.path.join(self.h, "fault.json"), "w") as f:
            json.dump({"points": list(points), "slow": slow}, f)

    def off(self):
        """断电：全都没了。"""
        self.ld.kill()
        self.ld.wait()
        none = 0
        while none < 4:                       # 刚被拉起来、还没换成自己命令行的，一眼看不到：连着几次都没有才算
            left = self.ps()
            none = 0 if left else none + 1
            for pid, _ in left:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
            time.sleep(0.3)

    def cli(self, *a):
        r = subprocess.run([self.py, "-P", "-m", "ccim.cli", *a], env=self.env, capture_output=True, text=True, timeout=120)
        return r.returncode, r.stdout + r.stderr

    def restart(self, want):
        self.aid = self.run(f"from ccim import runtime;print(runtime.schedule_restart(P,delay=0,notify=False,steps={{'pull':'{want}','try':None}})['id'])").splitlines()[-1]
        self.until(lambda: (self.read("restart-say.json") or {}).get("phase") == "hold" or self.read("restart-doing.json"), "收住")
        t = threading.Thread(target=self.send)
        t.start()
        return t

    def settled(self):
        st = self.state()
        return (not self.read("restart-ask.json") and not self.read("restart-doing.json") and st.get("online") and st.get("pid")
                and self.api("GET", "/api/state")[0] == 200 and not [x for x in self.ps() if "safe-restart-run" in x[1]])

    def close(self):
        for p in [self.ld.pid] if self.ld else []:
            os.kill(p, signal.SIGTERM)
        self.ld and self.ld.wait(20)
        for _ in range(3):
            for pid, _ in self.ps():
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
            time.sleep(0.3)


class FaultTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = base = os.path.realpath(tempfile.mkdtemp(prefix="cf", dir="/tmp"))     # unix socket 的路径不能太长
        cls.addClassCleanup(shutil.rmtree, base, True)
        seed = os.path.join(base, "seed")
        shutil.copytree(os.path.join(ROOT, "ccim"), os.path.join(seed, "ccim"), ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(os.path.join(ROOT, "pyproject.toml"), seed)
        shutil.copy(os.path.join(FAULTS, "hooks.py"), os.path.join(seed, "ccim", "_faults.py"))
        for name, more in HOOKS.items():
            with open(os.path.join(seed, "ccim", name), "a", encoding="utf-8") as f:
                f.write("\n\n" + more)
        f = os.path.join(seed, "ccim", "launcher.py")
        with open(f, encoding="utf-8") as fp:
            s = fp.read()
        assert "WATCH = 8 " in s and s.count('if __name__ == "__main__":') == 1
        with open(f, "w", encoding="utf-8") as fp:
            fp.write(s.replace("WATCH = 8 ", "WATCH = 3 ").replace('if __name__ == "__main__":', IN_LAUNCHER + 'if __name__ == "__main__":'))
        git(base, "init", "-q", "-b", "main", seed)
        git(seed, "add", "-A")
        git(seed, "commit", "-qm", "旧")
        git(base, "clone", "-q", "--bare", seed, "origin.git")
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", os.path.join(base, "venv")], check=True)
        site = subprocess.run([os.path.join(base, "venv", "bin", "python"), "-c", "import site;print(site.getsitepackages()[0])"], capture_output=True, text=True).stdout.strip()
        with open(os.path.join(site, "ccim.pth"), "w") as f:
            f.write(f"import os, sys; sys.path.insert(0, os.path.expanduser('~/src'))\n{os.path.dirname(os.path.dirname(claude_agent_sdk.__file__))}\n")
        cls.seed = seed
        cls.boxes, cls.results = {}, {}
        names = os.environ.get("FAULTS", "").split() or EXECUTOR + RECEIVER + BROKEN     # FAULTS="take+ stop+"：只跑这几处
        with concurrent.futures.ThreadPoolExecutor(4) as ex:
            fs = {n: ex.submit(cls.one, i, n) for i, n in enumerate(names)}
        for n, f in fs.items():
            cls.results[n] = f.exception()

    @classmethod
    def one(cls, i, name):
        bg, bad = name.startswith("bg:"), name.startswith("broken")
        points = [x for x in name.split(":")[-1].split(",") if x[-1] in "+-"] if name != "reboot" else ["swap+"]
        off = name in ("reboot", "broken:take+,swap+")      # 杀完之后整台断电，再开机登录
        box = cls.boxes[name] = Box(cls.base, f"h{i}", not bg)
        try:
            box.up()
            old = git(box.src, "rev-parse", "HEAD")
            other = os.path.join(box.h, "other")
            subprocess.run(["git", "clone", "-q", os.path.join(cls.base, "origin.git"), other], check=True)      # 每台各自的新提交，推到自己的 origin
            git(box.src, "remote", "set-url", "origin", other)
            f = os.path.join(other, "ccim", "cli.py" if bad else "drain.py")
            with open(f, encoding="utf-8") as fp:
                s = fp.read()
            with open(f, "w", encoding="utf-8") as fp:
                fp.write("raise RuntimeError('新代码坏了')\n" + s if bad else s + "# 新\n")
            git(other, "commit", "-qam", "新")
            new = git(other, "rev-parse", "HEAD")
            box.fault(points, 2 if name == "slow" else 0)
            t = box.restart(new)
            if off:
                box.until(lambda: len(box.killed()) == len(points), "杀掉")
                box.off()
                box.login()
            t.join()
            if name == "twice":               # 刚有结果、收下的还在一条条做，马上又重启一次
                box.until(lambda: (box.read("restart-last.json") or {}).get("id") == box.aid, "第一次的结果")
                box.restart(new).join()
            box.until(box.settled, "收尾")
            box.until(lambda: all(any(x in g for g in box.got()) for _, x in box.sent), "收下的都做了", 60)
            box.until(lambda: not any(c.get("handover") or c.get("busy") for c in box.state()["chats"].values()), "没有剩下的", 60)
            time.sleep(1.5)
            box.until(box.settled, "收尾之后没有再动")
            box.end = {"killed": box.killed(), "ps": box.ps(), "pid": box.state()["pid"], "head": git(box.src, "rev-parse", "HEAD"), "new": new, "old": old,
                       "last": box.read("restart-last.json"), "got": box.got(), "trace": box.trace(), "plists": os.listdir(os.path.join(box.h, "Library", "LaunchAgents")) if box.always else []}
        finally:
            box.close()

    def test_recover_by_hand(self):
        """代码目录坏了、断电再开机：自己用稳定版起来；照恢复步骤指定一个稳定版，之后开机也是它；修好了换回开发版。"""
        box = Box(self.base, "hr")
        self.addCleanup(box.close)
        box.up()
        st, good = os.path.join(box.h, ".ccim", "stable"), os.path.join(box.h, "good")
        shutil.copytree(self.seed, good)
        for v in ("1-a", "1-b"):
            subprocess.run([sys.executable, "-m", "venv", "--without-pip", os.path.join(st, v)], check=True)
            site = subprocess.run([os.path.join(st, v, "bin", "python"), "-c", "import site;print(site.getsitepackages()[0])"], capture_output=True, text=True).stdout.strip()
            os.symlink(os.path.join(good, "ccim"), os.path.join(site, "ccim"))
            with open(os.path.join(site, "x.pth"), "w") as f:
                f.write(os.path.dirname(os.path.dirname(claude_agent_sdk.__file__)) + "\n")
        with open(os.path.join(st, "channel.json"), "w") as f:
            json.dump({"current": "1-b", "previous": "1-a", "dev_python": box.py, "dev_src": box.src}, f)
        box.run("from ccim import registry;registry.update(P,runtime='dev')")
        code, out = box.cli("restart", "--now", "网页")       # 有了稳定版，记下来起不来时用它
        self.assertEqual(code, 0, out + box.trace())
        py, online = lambda: box.state().get("python") or "", lambda: box.state().get("online") and box.api("GET", "/api/state")[0] == 200
        self.assertEqual(py(), box.py)
        f = os.path.join(box.src, "ccim", "cli.py")
        with open(f, encoding="utf-8") as fp:
            fine = fp.read()
        with open(f, "w", encoding="utf-8") as fp:
            fp.write("raise RuntimeError('坏了')\n" + fine)
        box.off()
        box.login()
        box.until(lambda: "/1-b/" in py() and online(), "自己换稳定版")
        r = subprocess.run([os.path.join(st, "1-a", "bin", "python"), "-P", "-m", "ccim.cli", "start", "--always", "--use", "1-a", "网页"], env=box.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr + box.trace())
        self.assertTrue("/1-a/" in py() and online(), box.trace())
        for _ in range(2):
            self.assertEqual(len([p for p, a in box.ps() if " run " in a]), 1, box.ps())
            box.off()
            box.login()
            box.until(lambda: "/1-a/" in py() and online(), "开机还是它")
        with open(f, "w", encoding="utf-8") as fp:
            fp.write(fine)
        self.assertEqual(box.cli("config", "网页", "runtime=dev")[0], 0)
        code, out = box.cli("restart", "--now", "网页")
        self.assertEqual((code, py()), (0, box.py), out + box.trace())

    def check(self, name, swapped=True, back=False):
        if name not in self.results:
            self.skipTest("这次没跑")
        if self.results[name]:
            raise self.results[name]
        box = self.boxes[name]
        e = box.end
        points = [x for x in name.split(":")[-1].split(",") if x[-1] in "+-"] if name != "reboot" else ["swap+"]
        self.assertEqual(e["killed"][:len(points)], points, e["trace"])
        self.assertEqual(len([p for p, a in e["ps"] if "/launcher-" in a]), 1, e["trace"])
        run = [p for p, a in e["ps"] if " run " in a]
        self.assertEqual(run, [e["pid"]], e["trace"])                                  # 只有一个，就是在线的那个
        self.assertEqual(len(e["plists"]), 1 if box.always else 0)                     # 开机还会自己起来
        if swapped:
            self.assertEqual((e["head"], e["last"]["ok"], e["last"]["id"]), (e["new"], True, box.aid), e["trace"])
        if back:                              # 代码退回原来的，平台在线，照实说没换成
            self.assertEqual((e["head"], e["last"]["ok"], e["last"]["back"], e["last"]["online"], e["last"]["id"]), (e["old"], False, True, True, box.aid), e["trace"])
        self.assertTrue(box.sent, e["trace"])
        for c in box.chats:
            mine = [x for cc, x in box.sent if cc == c]
            rows = [(x, GIVEN in g) for g in e["got"] for x in mine if x in g]
            self.assertEqual(list(dict.fromkeys(x for x, _ in rows)), mine, e["trace"])     # 都做了，先后不变
            self.assertEqual(len([x for x, again in rows if not again]), len({x for x, again in rows if not again}), e["trace"])
            # 正好一次。只有正在交的那一条拿不准 Agent 收没收到，会再来一次，写明「前面有同样的一句就是它，只做一遍」
            self.assertLessEqual(len(rows) - len(mine), 1 if name.startswith("handed") else 0, e["trace"])


def _add(name, **kw):
    def t(self):
        self.check(name, **kw)
    t.__doc__ = f"在 {name} 这里杀掉。"
    setattr(FaultTests, "test_" + "".join({"-": "_before", "+": "_after", ":": "_", ",": "_"}.get(x, x) for x in name), t)


for _name in EXECUTOR:
    _add(_name)
for _name in RECEIVER:                        # 刚起来就被杀：换成了、或者当成起不来退回了都算对，消息不能丢
    _add(_name, swapped=False)
for _name in BROKEN:
    _add(_name, swapped=False, back=True)


if __name__ == "__main__":
    unittest.main()
