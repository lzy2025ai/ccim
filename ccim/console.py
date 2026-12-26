"""验收台（#902）：单独的进程和端口，试用、验收、上线 ccim 的需求，看各个 ccim 进程的状态。

ccim 重启、没起来时它照常能用，所以这里不依赖网页平台：等验收的需求自己问 GitHub，进程状态读本机文件。
合并、排队重启、撤回仍然由网页平台的开发页（devpanel.Dev）来做，这里只是转交：两边各做一份会同时动同一个仓库。
试用环境由 trialrun.py 启动，每个需求一份，放在 ~/.ccim/trials/<PR 编号>/。
"""
import json, logging, os, re, shutil, signal, socket, subprocess, sys, threading, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

from . import daemon, devpanel, origin, registry, runtime
from .peers import Server

log = logging.getLogger("ccim.console")
PORT = 8960                                   # 8977 往后的二十个是网页平台的备用端口
PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "console.html")
REFRESH = 60                                  # 隔多久问一次 GitHub
TRIAL_PORTS = range(9100, 9180)
TRIAL_MAX = 4                                 # 同时最多开几份（含原版），再开就关掉最早打开的
START_WAIT = 60
MAIN = "main"                                 # 「原版」的编号


class Problem(Exception):
    pass


def _dir():
    return os.path.join(registry.HOME, "console")


def _load(name, default):
    try:
        with open(os.path.join(_dir(), name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save(name, data):
    os.makedirs(_dir(), exist_ok=True)
    f = os.path.join(_dir(), name)
    with open(f + ".tmp", "w", encoding="utf-8") as fp:
        json.dump(data, fp, ensure_ascii=False)
    os.replace(f + ".tmp", f)


def _clean_env():
    """启动独立进程用的环境：去掉 Agent 会话带的变量，不然它做的操作会被当成 Agent 发起的。"""
    return {k: v for k, v in os.environ.items()
            if not k.startswith(("CCIM_", "CLAUDE")) and k not in ("PYTHONPATH", "PYTHONHOME")}


# ---------- PR 里写的验收重点 ----------

FOCUS = re.compile(r"^#*\s*\**(验收建议|验收重点|怎么验收|验收方法|重点看)\**\s*[:：]?\s*$")


def focus(body):
    """PR 描述里「验收建议」这一节的每一条，没写就是空的。"""
    out, on = [], False
    for raw in (body or "").splitlines():
        line = raw.strip()
        if FOCUS.match(line):
            on = True
            continue
        if not on or not line:
            continue
        m = re.match(r"(?:[-*]|\d+[.、)])\s+(?:\[[ xX]\]\s*)?(.+)", line)
        if not m and out and raw[:1].isspace():   # 上一条折行写的
            out[-1] += re.sub(r"[`*]", "", line)
            continue
        if not m:
            break                             # 到下一节了
        out.append(re.sub(r"[`*]", "", m.group(1)).strip())
    return out[:6]


# ---------- 试用环境 ----------

class Trials:
    def __init__(self):
        self.lock = threading.Lock()
        self.busy = {}                        # 编号 → 正在启动
        self.errors = {}                      # 编号 → 上次没启动成的原因

    @staticmethod
    def root():
        return os.path.join(registry.HOME, "trials")

    @classmethod
    def path(cls, tid):
        if not re.fullmatch(r"main|\d{1,7}", str(tid)):
            raise Problem("没有这个试用。")
        return os.path.join(cls.root(), str(tid))

    @classmethod
    def info(cls, tid):
        try:
            with open(os.path.join(cls.path(tid), "trial.json"), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    @classmethod
    def alive(cls, tid):
        """进程在，而且确实是这份试用的（编号可能被系统分给了别的进程）。"""
        pid = cls.info(tid).get("pid")
        if not pid:
            return False
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return os.path.realpath(cls.path(tid)) in (daemon._cmdline(pid) or "")

    def view(self, tid, head=None):
        i = self.info(tid)
        if tid in self.busy:
            return {"state": "starting"}
        if i and self.alive(tid):
            return {"state": "on", "url": f"http://127.0.0.1:{i['port']}/", "head": i.get("head"),
                    "old": bool(head and i.get("head") != head)}
        return {"state": "error", "error": self.errors[tid]} if tid in self.errors else {"state": "off"}

    def ids(self):
        try:
            return [d for d in os.listdir(self.root()) if re.fullmatch(r"main|\d{1,7}", d)]
        except OSError:
            return []

    def start(self, tid, head):
        """启动（已经在跑、又是同一次提交的就不动）。立即返回，页面看状态。"""
        self.path(tid)
        with self.lock:
            if tid in self.busy or (self.alive(tid) and self.info(tid).get("head") == head):
                return
            self.busy[tid] = time.time()
            self.errors.pop(tid, None)

        def go():
            try:
                self._start(tid, head)
            except Exception as e:
                log.warning("试用 %s 没启动", tid, exc_info=True)
                self.errors[tid] = str(e)
            finally:
                self.busy.pop(tid, None)
        threading.Thread(target=go, daemon=True).start()

    def _start(self, tid, head):
        self.stop(tid)
        others = sorted((i for i in self.ids() if i != tid and self.alive(i)), key=lambda i: self.info(i).get("at", 0))
        for i in others[:max(0, len(others) - TRIAL_MAX + 1)]:
            self.stop(i)
        d = os.path.realpath(self.path(tid))
        src = os.path.join(d, "src")
        self._checkout(head, src)
        port = _free_port()
        out = open(os.path.join(d, "trial.log"), "wb")
        args = [_python(), "-P", os.path.join(os.path.dirname(PAGE), "trialrun.py"), d, str(port)]
        p = subprocess.Popen(daemon.detach(args), stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True,
                             cwd=d, env=dict(_clean_env(), PYTHONPATH=src, PYTHONDONTWRITEBYTECODE="1"))
        out.close()
        with open(os.path.join(d, "trial.json"), "w", encoding="utf-8") as f:
            json.dump({"pid": p.pid, "port": port, "head": head, "at": time.time()}, f)
        end = time.time() + START_WAIT
        while time.time() < end:
            if p.poll() is not None:
                raise Problem("没启动起来：" + daemon._last_line(os.path.join(d, "trial.log")))
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as r:
                    r.read()
                    return
            except OSError:
                time.sleep(0.3)
        self.stop(tid)
        raise Problem(f"{START_WAIT} 秒还没启动好。")

    @staticmethod
    def _checkout(head, src):
        """取出那次提交的代码：不用工作目录里的，那里 Agent 可能正在改。"""
        if not re.fullmatch(r"[0-9a-f]{40}", head or ""):
            raise Problem("不知道要试哪次提交。")
        repo = runtime._repo()
        if devpanel._run(["git", "-C", repo, "cat-file", "-e", head + "^{commit}"]).returncode != 0:
            devpanel._run(["git", "-C", repo, "fetch", "-q", "origin", head], timeout=120)
        shutil.rmtree(src, ignore_errors=True)
        os.makedirs(src)
        a = subprocess.Popen(["git", "-C", repo, "archive", head, "ccim", "pyproject.toml"], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL)
        t = subprocess.run(["tar", "-x", "-C", src], stdin=a.stdout, capture_output=True, timeout=120)
        a.stdout.close()
        if a.wait() != 0 or t.returncode != 0:
            raise Problem("取不出这个需求的代码。")

    def stop(self, tid):
        if not self.alive(tid):
            return False
        pid = self.info(tid)["pid"]
        for sig, wait in ((signal.SIGTERM, 8), (signal.SIGKILL, 2)):
            try:
                os.killpg(pid, sig)           # start_new_session：连同它启动的 Agent 一起
            except OSError:
                pass
            end = time.time() + wait
            while time.time() < end:
                try:
                    os.waitpid(pid, os.WNOHANG)
                except OSError:
                    pass
                if not self.alive(tid):
                    return True
                time.sleep(0.1)
        return not self.alive(tid)

    def reset(self, tid):
        """关掉并删掉数据，下次是全新的样例。"""
        self.stop(tid)
        d = os.path.realpath(self.path(tid))
        if os.path.dirname(d) == os.path.realpath(self.root()):
            shutil.rmtree(d, ignore_errors=True)

    def sweep(self, keep):
        """上线了、关掉了的需求：试用环境删掉。"""
        for i in self.ids():
            if i != MAIN and i not in keep and i not in self.busy:
                self.reset(i)


def _python():
    return runtime.dev_python() or sys.executable


def _free_port():
    for p in TRIAL_PORTS:
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    raise Problem("没有空着的端口了，先关掉几个试用。")


# ---------- 验收台 ----------

class Console:
    def __init__(self):
        self.trials = Trials()
        self.lock = threading.Lock()
        self.kick = threading.Event()
        c = _load("cache.json", {})
        self.review, self.shipped, self.links = c.get("review") or [], c.get("shipped") or [], c.get("links") or {}
        self.main = c.get("main")
        self.error, self.at = None, 0
        self.dev, self.up = {}, None          # 网页平台那边的开发页数据；连不连得上
        self.started = runtime._git("rev-parse", "HEAD").stdout.strip()

    # ----- 取数据 -----

    def loop(self):
        while True:
            try:
                self.refresh()
            except Exception as e:
                log.warning("取需求出错", exc_info=True)
                self.error = str(e)
            self.kick.wait(REFRESH)
            self.kick.clear()

    def dev_loop(self):
        """上线的进度、已上线的列表：问网页平台。它在重启、没起来时留着上次的。"""
        while True:
            try:
                d = plat("/api/dev")
                self.dev, self.up = d, True
                if d.get("shipped"):
                    self.shipped = d["shipped"]
                for r in (d.get("review") or []) + (d.get("shipped") or []):
                    if r.get("chat") and r.get("issue"):
                        self.links[str(r["issue"])] = {k: r["chat"].get(k) for k in ("id", "title")}
            except Problem as e:
                self.up = daemon.running(home()) is not None and None   # 进程在、只是还没应答：算正在启动
                log.debug("网页平台没应答：%s", e)
            except Exception:
                log.warning("问网页平台出错", exc_info=True)
            time.sleep(2 if (self.dev.get("job") or {}).get("state") == "running" or not self.up else 6)

    def refresh(self):
        repo = devpanel._repo()
        if not repo:
            raise Problem("这个代码目录没有连到 GitHub。")
        runtime._git("fetch", "-q", "origin")
        r = devpanel._gh(repo, ["pr", "list", "--state", "open", "--limit", "50", "--json",
                                "number,title,headRefOid,url,isDraft,statusCheckRollup,closingIssuesReferences,updatedAt,body"])
        if r.returncode != 0:
            raise Problem("读不到 GitHub 上的需求：" + (r.stderr or r.stdout).strip()[-200:])
        out = []
        for p in json.loads(r.stdout or "[]"):
            if p.get("isDraft"):
                continue
            issues = [i["number"] for i in p.get("closingIssuesReferences") or []] or [n for n in [devpanel._num(p["title"])] if n]
            out.append({"pr": p["number"], "issue": issues[0] if issues else None, "title": runtime._change(p["title"]),
                        "url": p["url"], "head": p["headRefOid"], "checks": devpanel._checks(p.get("statusCheckRollup")),
                        "updated": p.get("updatedAt"), "focus": focus(p.get("body"))})
        self.review, self.error, self.at = out, None, time.time()
        self.main = runtime._git("rev-parse", "origin/main").stdout.strip() or self.main
        _save("cache.json", {"review": out, "shipped": self.shipped, "links": self.links, "main": self.main})
        self.trials.sweep({str(x["pr"]) for x in out})
        self._renew()

    def _renew(self):
        """验收台自己的代码更新了：原地换成新的（端口、正在试用的都不受影响）。"""
        new = runtime._git("rev-parse", "HEAD").stdout.strip()
        if not new or new == self.started or self.trials.busy:
            return
        r = runtime._git("diff", "--name-only", self.started, new, "--", "ccim/*.py")
        if r.returncode == 0 and not r.stdout.strip():
            self.started = new
            return
        log.info("代码更新了，换成新的")
        os.execv(sys.executable, sys.orig_argv)

    # ----- 给页面 -----

    def item(self, pr):
        it = next((x for x in self.review if x["pr"] == pr), None)
        if not it:
            raise Problem("这个需求已经不在等验收了。")
        return it

    def state(self):
        passed = _load("passed.json", {})
        rows = []
        for x in self.review:
            p = passed.get(str(x["pr"]))
            rows.append(dict(x, chat=self.links.get(str(x["issue"])), trial=self.trials.view(str(x["pr"]), x["head"]),
                             passed=None if not p else "ok" if p.get("head") == x["head"] else "changed"))
        d = self.dev
        return {"review": rows, "main": self.trials.view(MAIN, self.main), "error": self.error, "loaded": bool(self.at or rows),
                "up": self.up, "ccim": f"http://127.0.0.1:{registry.read_state(home()).get('port') or 8977}/",
                "job": self._job(d), "queue": self._queue() if self.up else None, "updating": bool(d.get("updating")), "phase": d.get("phase") or "",
                "behind": bool(d.get("merged") or d.get("stale")), "trouble": sum(1 for s in self.services() if s["state"] == "down")}

    @staticmethod
    def _job(d):
        j = d.get("job")
        if not j or (j.get("state") != "running" and time.time() - (j.get("at") or 0) > 3600):
            return None
        return {k: j.get(k) for k in ("kind", "state", "step", "note", "error", "names", "prs", "missed", "at")}

    @staticmethod
    def _queue():
        q = devpanel.load_queue()
        if not q:
            return None
        left = devpanel._still(q.get("wait") or {}, devpanel._busy_now())
        chats = [{"process": runtime.proc_label(p), "title": ((registry.read_state(p).get("chats") or {}).get(c) or {}).get("title") or "",
                  "id": c if (registry.get(p) or {}).get("kind") == "platform" else None, "since": s}
                 for p, cs in left.items() for c, s in cs.items()]
        return {"labels": q["labels"], "chats": chats}

    def services(self):
        out = []
        for p, e in registry.all_projects().items():
            if not os.path.isdir(p):
                continue
            st, run = registry.read_state(p), daemon.running(p)
            always = daemon.is_always(p)
            state = "on" if run and st.get("online") else "starting" if run else "down" if always else "off"
            out.append({"path": p, "name": runtime.proc_label(p), "main": e.get("kind") == "platform", "state": state,
                        "version": runtime.describe(st.get("python"), lazy=True) if run else "", "fallback": bool(st.get("fallback")) and bool(run),
                        "started": st.get("started"), "error": st.get("error") if not (run and st.get("online")) else None,
                        "busy": sum(1 for c in (st.get("chats") or {}).values() if isinstance(c, dict) and c.get("busy")) if run else 0})
        order = {"down": 0, "starting": 1, "on": 2, "off": 3}
        return sorted(out, key=lambda s: (not s["main"], order[s["state"]], s["name"]))

    def _service(self, path):
        if path not in registry.all_projects():
            raise Problem("找不到这个服务。")
        return path

    def logs(self, path):
        f = daemon.log_path(self._service(path))
        try:
            with open(f, "rb") as fp:
                fp.seek(0, 2)
                fp.seek(max(0, fp.tell() - 24000))
                lines = fp.read().decode("utf-8", "replace").splitlines()
        except OSError:
            lines = []
        return {"lines": [x[:400] for x in lines[-40:]]}

    def records(self):
        back = {x["key"]: x for x in (devpanel.load_notes() or {}).get("items") or []}
        out = []
        for x in self.shipped:
            key = str(x["issue"]) if x.get("issue") else f"pr{x['pr']}"
            n = back.get(key) or {}
            out.append(dict(x, chat=self.links.get(str(x.get("issue"))),
                            undo=key if n.get("state") == "ship" and not n.get("wait") and n.get("pr") == x["pr"] else None))
        return {"items": out, "up": self.up}

    # ----- 做 -----

    def trial(self, tid, reset=False):
        head = self.main if tid == MAIN else self.item(int(tid))["head"]
        if reset:
            self.trials.reset(tid)
        self.trials.start(tid, head)
        return {}

    def mark(self, pr, head, on):
        it = self.item(pr)
        if on and head != it["head"]:
            raise Problem("刚才又改了代码，看过新的再通过。")
        with self.lock:
            d = _load("passed.json", {})
            live = {str(x["pr"]) for x in self.review}
            d = {k: v for k, v in d.items() if k in live}
            if on:
                d[str(pr)] = {"head": head, "at": time.time()}
            else:
                d.pop(str(pr), None)
            _save("passed.json", d)
        return {}

    def feedback(self, pr, text):
        it, text = self.item(pr), (text or "").strip()
        if not text:
            raise Problem("先写哪里不对。")
        chat = self.links.get(str(it["issue"]))
        if not chat:
            raise Problem("找不到提这个需求的对话。")
        plat("/api/chat/send", {"id": chat["id"], "text": f"验收 #{it['issue'] or pr} 时发现的问题（试用的是 {it['head'][:7]}）：\n\n{text}"})
        if str(pr) in _load("passed.json", {}):
            self.mark(pr, it["head"], False)
        return {}

    def _ready(self, prs):
        """要上线的都通过了、而且通过的就是现在这次提交；合不合得了问网页平台。"""
        prs = [int(x) for x in prs or []]
        if not prs:
            raise Problem("先选要上线的需求。")
        passed = _load("passed.json", {})
        for n in prs:
            if (passed.get(str(n)) or {}).get("head") != self.item(n)["head"]:
                raise Problem(f"#{self.item(n)['issue'] or n} 还没通过验收。")
        items = plat("/api/dev/check", {"prs": prs}, timeout=180).get("items") or []
        for it in items:
            if not it["problem"] and (passed.get(str(it["pr"])) or {}).get("head") != it["head"]:
                it["problem"] = "通过后又改过，要重新看"
        return items

    def check(self, prs):
        return {"items": [{k: it.get(k) for k in ("pr", "issue", "title", "problem", "restart")} for it in self._ready(prs)]}

    def ship(self, prs):
        items = self._ready(prs)
        bad = [it for it in items if it["problem"]]
        if bad or not items:
            raise Problem("；".join(f"#{it['issue'] or it['pr']} {it['problem']}" for it in bad) or "没有能上线的。")
        plat("/api/dev/ship", {"prs": [it["pr"] for it in items]})
        return self._again()

    def _again(self):
        self.kick.set()
        try:
            self.dev = plat("/api/dev")
        except Problem:
            pass
        return {}

    def relay(self, path, body=None):
        plat(path, body or {})
        return self._again()

    def restart(self, path, stable=False):
        path = self._service(path)
        if stable and not runtime.stable_python():
            raise Problem("这台电脑上没有装稳定版。")
        if daemon.running(path) or daemon.is_always(path):    # 起不来会用稳定版顶上
            runtime.schedule_restart(path, delay=0, target="stable" if stable else None, notify=False, env={"CCIM_PROCESS": "", "CCIM_CHAT": ""})
            return {}
        e = registry.get(path)

        def go():
            try:
                daemon.start_background(path, e.get("channel") or "feishu", runtime.stable_python() if stable else None)
            except (SystemExit, Exception):
                log.warning("启动 %s 没成功", path, exc_info=True)
        threading.Thread(target=go, daemon=True).start()
        return {}


def home():
    return os.path.join(registry.HOME, "platform")


def plat(path, body=None, timeout=60):
    """调网页平台的接口。连不上、它说不行，都抛 Problem。"""
    port = registry.read_state(home()).get("port") or 8977
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method="GET" if body is None else "POST",
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"X-CCIM": "1", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            msg = json.load(e).get("error")
        except (ValueError, AttributeError):
            msg = None
        raise Problem(msg or f"ccim 出错了（{e.code}）。")
    except (OSError, ValueError):
        raise Problem("ccim 现在连不上，等它起来再试。")


# ---------- HTTP ----------

def _handler(c):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            for k, v in (("Content-Type", ctype), ("Content-Length", str(len(data))), ("Cache-Control", "no-store"),
                         ("Content-Security-Policy", "frame-ancestors 'none'")):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _ok(self, api=True):
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            if host in ("127.0.0.1", "localhost") and (not api or self.headers.get("X-CCIM") == "1"):
                return True
            self.close_connection = True
            self._send(403, {"error": "forbidden"})
            return False

        def _api(self, fn):
            try:
                self._send(200, fn())
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
            except (Problem, ValueError, TypeError) as e:
                self._send(400, {"error": str(e)})
            except Exception as e:
                log.exception("接口出错")
                self._send(500, {"error": f"出错了：{e}"})

        def do_GET(self):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.path == "/":
                if self._ok(api=False):
                    with open(PAGE, "rb") as f:
                        self._send(200, f.read(), "text/html; charset=utf-8")
                return
            if not self._ok():
                return
            routes = {"/api/state": c.state, "/api/services": lambda: {"items": c.services()},
                      "/api/logs": lambda: c.logs(q.get("path", "")), "/api/records": c.records}
            if u.path in routes:
                return self._api(routes[u.path])
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if not self._ok():
                return
            if origin.agent_request(self.client_address, self.server.server_address[1]):   # 验收、上线由人来点
                self.close_connection = True
                return self._send(403, {"error": "这个操作只能由用户在网页上做。"})
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            except ValueError:
                body = None
            if not isinstance(body, dict):
                return self._send(400, {"error": "请求不对。"})
            b = body.get
            routes = {"/api/trial": lambda: c.trial(str(b("id")), bool(b("reset"))),
                      "/api/trial/stop": lambda: {"ok": c.trials.stop(str(b("id")))},
                      "/api/pass": lambda: c.mark(int(b("pr")), b("head"), bool(b("on"))),
                      "/api/feedback": lambda: c.feedback(int(b("pr")), b("text")),
                      "/api/check": lambda: c.check(b("prs")),
                      "/api/ship": lambda: c.ship(b("prs")),
                      "/api/update": lambda: c.relay("/api/dev/update"),
                      "/api/undo": lambda: c.relay("/api/dev/revert", {"key": str(b("key") or "")}),
                      "/api/refresh": lambda: c.kick.set() or {},
                      "/api/service/restart": lambda: c.restart(str(b("path")), bool(b("stable")))}
            path = urlparse(self.path).path
            if path in routes:
                return self._api(routes[path])
            self._send(404, {"error": "not found"})
    return Handler


# ---------- 启动、关掉 ----------

def running():
    """在跑就返回 (进程号, 地址)。"""
    s = _load("run.json", {})
    pid = s.get("pid")
    if pid:
        try:
            os.kill(pid, 0)
        except OSError:
            return None
        if "console" in daemon._cmdline(pid):
            return pid, f"http://127.0.0.1:{s['port']}/"
    return None


def ensure(port=PORT):
    r = running()
    if r:
        return r[1]
    if not runtime.code_dir():
        raise SystemExit("这台电脑上没有 ccim 的代码目录，验收台要在开发用的电脑上用。")
    os.makedirs(_dir(), exist_ok=True)
    logf = os.path.join(_dir(), "console.log")
    env = _clean_env()
    if os.environ.get("PYTHONPATH"):          # 开发验收台自己时，跑的是工作目录里的代码
        env["PYTHONPATH"] = os.path.dirname(os.path.dirname(PAGE))
    with open(logf, "ab") as out:
        p = subprocess.Popen(daemon.detach([_python(), "-P", "-m", "ccim.cli", "console", "--serve", "--port", str(port)]),
                             stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True, cwd="/", env=env)
    for _ in range(100):
        time.sleep(0.2)
        r = running()
        if r:
            return r[1]
        if p.poll() is not None:
            break
    raise SystemExit(f"验收台没启动起来，日志：{logf}")


def stop():
    r = running()
    if not r:
        return False
    os.kill(r[0], signal.SIGTERM)
    return True


def serve(port=PORT):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    c = Console()
    server = None
    for p in range(port, port + 20):
        try:
            server = Server(("127.0.0.1", p), _handler(c))
            break
        except OSError:
            continue
    if not server:
        raise SystemExit(f"端口 {port}～{port + 19} 都被占用了，用 --port 换一个。")
    server.daemon_threads = True
    _save("run.json", {"pid": os.getpid(), "port": server.server_address[1]})
    threading.Thread(target=c.loop, daemon=True).start()
    threading.Thread(target=c.dev_loop, daemon=True).start()
    log.info("验收台：http://127.0.0.1:%d/", server.server_address[1])
    server.serve_forever()
