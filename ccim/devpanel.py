"""开发页（#156）：等验收的、正在体验的、已合并还没升级的需求；体验、合并、全部升级。只在跑开发版的电脑上有。
已上线的需求（#201）也列出来，按 issue 合并几轮 PR，能点回提需求的对话。

需求按 issue 列：等验收 = 开着的 PR（本机有它的工作目录才能体验）；已合并没升级 = 当前稳定版之后 main 上的提交。
每条能点回提需求的对话：对话 meta 的 issues（session._post_bash 在 Agent 建、重开 issue，开 PR 时记下）。
GitHub 上的数据用 gh 取，后台每 2 分钟刷新一次放在内存里，网页读缓存；合并、升级是后台任务，进度推送 type=dev。
"""
import json, logging, os, re, subprocess, sys, threading, time, uuid

from . import conflicts, livenote, registry, runtime

log = logging.getLogger("ccim.dev")

REFRESH = 120
QUEUE_TICK = 10                               # 排队等重启（#672）：隔多久看一次手头的对话做完没有
QUEUE_REMIND = 2 * 3600                       # 排了这么久还没重启，在飞书提醒一次
DEPLOY_GIVEUP = 30 * 60                       # 上线后服务器还没换上这一版（#701）：等这么久再提醒
DEPLOY_TICK = 60                              # 隔多久问一次服务器的版本
# Agent 自己上线（#862，ccim ship --auto）：小改动、不碰要人把关的部分、不改界面、带着测试的才放行
AUTO_LINES = 300                              # 改动的代码行数（加的 + 删的，测试和文档不算）上限
AUTO_RISKY = ("ccim/session.py", "ccim/codex.py", "ccim/acp.py", "ccim/bridge.py", "ccim/runtime.py", "ccim/upgrade.py",
              "ccim/daemon.py", "ccim/devpanel.py", "ccim/onboard.py", "ccim/join.sh", "ccim/peers.py", "ccim/hubserver.py",
              "ccim/share.py", "ccim/remote.py", "ccim/admin.py", "ccim/approval.py", "ccim/toolsock.py", "ccim/keep.py", "ccim/keeper.py", "ccim/registry.py",
              "pyproject.toml", "deploy/", ".github/", "hooks/", ".claude-plugin/")
CONFLICT = "和已经上线的改动有冲突"
NOTE_KEEP = 86400                             # 推送（#862）：已上线、撤回了的留一天
RESTART_HOLD = 600                            # 上线的更新要重启网页平台时（#1104）：先不接着合排着的，等重启；这么久还没重启就照常接着合
LINE_KEEP = 3600                              # 上线队列里做完的、没合上的留多久
CONFLICT_KEEP = 86400                         # 因为冲突没合上的留一天（#1117）：还要从那里交给 Agent 处理
RESTART_SHOW = 1800                           # 对话里的等待条（#1079）：排完队还没换上新版本的，最多显示这么久


def _trial_members(branch):
    """本地组合试用（#864）：既要在组合名称里，也要实际合进去了，不能只凭名字认。"""
    m = re.fullmatch(r"trial-([0-9]+(?:-[0-9]+)+)(?:-[a-zA-Z].*)?", branch or "")
    if not m:
        return set()
    ids = set(m[1].split("-"))
    r = runtime._git("branch", "-a", "--merged", branch, "--no-merged", "main",
                     "--format=%(refname:short)", "--list", "issue-*", "origin/issue-*")
    out = set()
    for name in r.stdout.splitlines():
        name = name.removeprefix("origin/")
        n = re.match(r"issue-(\d+)(?:-|$)", name)
        if n and n[1] in ids:
            out.add(name)
    return out


def enabled():
    return runtime.code_dir() is not None    # 跑稳定版顶上时也有开发页，照样能上线（#694）


def _run(cmd, timeout=60, cwd=None, env=None):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd, env=env)
    except (subprocess.TimeoutExpired, OSError) as e:
        return subprocess.CompletedProcess(cmd, -1, "", str(e))


def _repo():
    """GitHub 上的仓库（owner/name），从 origin 的地址认。"""
    url = runtime._git("remote", "get-url", "origin").stdout.strip()
    m = re.search(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?$", url)
    return m.group(1) if m else None


def _gh_env(repo):
    """用仓库主人的账号（本机登了好几个 GitHub 账号时，选中的那个不一定有权限合并）。"""
    env = dict(os.environ)
    if repo:
        r = _run(["gh", "auth", "token", "-u", repo.split("/")[0]], timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            env["GH_TOKEN"] = r.stdout.strip()
    return env


def _gh(repo, args, timeout=60):
    return _run(["gh", *args, "-R", repo], timeout=timeout, env=_gh_env(repo))


def _checks(rollup):
    states = [(c.get("conclusion") or c.get("state") or c.get("status") or "").upper() for c in rollup or []]
    if any(s in ("FAILURE", "ERROR", "CANCELLED", "TIMED_OUT") for s in states):
        return "fail"
    if any(s in ("", "PENDING", "QUEUED", "IN_PROGRESS", "EXPECTED") for s in states):
        return "running"
    return "ok"


LINK = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/(issues|pull)/(\d+)")
_scan = {}
PR_ISSUE = {}                                 # (仓库, PR 编号) → 它关掉的 issue（开发页刷新时记下）


def refs(logs, cid, meta, first=False):
    """这个对话在做的 issue：(仓库, 编号) → 最近一次（first：第一次）提到的时间。先看对话里记下的（Agent 建、重开 issue 时，#156）；
    这个功能之前的对话，从回答里贴过的 issue、PR 链接认。"""
    out = {}
    pick = min if first else max
    for (repo, kind, n), (a0, a1) in (_mentioned(logs, cid) if logs else {}).items():
        at = a0 if first else a1
        if kind == "pull":                    # 贴的是 PR 链接：换成它关掉的 issue
            n = PR_ISSUE.get((repo, n))
            if not n:
                continue
        out[(repo, n)] = pick(out[(repo, n)], at) if (repo, n) in out else at
    for x in meta.get("issues") or []:
        if x.get("kind") == "issue" and x.get("repo") and x.get("n"):
            k = (x["repo"], x["n"])
            out[k] = pick(out.get(k, x.get("at", 0)), x.get("at", 0))
    return out


def _outer(chats, cid):
    """子对话（群聊里 @ 的 Agent、侧边对话）算到最外层、用户能打开的那个对话；外层删掉了返回空。"""
    for _ in range(4):
        m = chats.get(cid)
        if m is None or m.get("helper"):
            return None
        up = m.get("mention_of") or m.get("side_of")
        if not up:
            return cid
        cid = up
    return None


def _mentioned(logs, cid):
    """回答里贴过的 issue、PR 链接：(仓库, issues / pull, 编号) → (第一次, 最后一次) 的时间。按文件大小和修改时间缓存。"""
    f = logs._f(cid)
    try:
        st = logs.stat(cid) if hasattr(logs, "stat") else os.stat(f)
    except OSError:
        return {}
    hit = _scan.get(cid)
    if hit and hit[0] == (st.st_size, st.st_mtime):
        return hit[1]
    found = {}
    with open(f, encoding="utf-8", errors="replace") as fp:
        for line in fp:
            if '"answer"' not in line or ("/issues/" not in line and "/pull/" not in line):
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            at = r.get("at") or 0
            for repo, kind, n in LINK.findall(r.get("text") or ""):
                k = (repo, kind, int(n))
                a0, a1 = found.get(k, (at, at))
                found[k] = (min(a0, at), max(a1, at))
    _scan[cid] = ((st.st_size, st.st_mtime), found)
    return found


class Titles:
    """issue 标题（任务面板用，#157）：存在平台状态里，没有的在后台用 gh 取。"""

    def __init__(self, pf):
        self.pf = pf
        self.known = dict(registry.read_state(pf.home).get("issue_titles") or {})
        self.want, self.lock, self.busy = set(), threading.Lock(), False

    def get(self, repo, n):
        k = f"{repo}#{n}"
        if k in self.known:
            return self.known[k]
        with self.lock:
            self.want.add((repo, n))
            if not self.busy:
                self.busy = True
                threading.Thread(target=self._fetch, daemon=True).start()
        return None

    def _fetch(self):
        time.sleep(1)                         # 一次列表会问到好几个，攒一下
        got = False
        while True:
            with self.lock:
                if not self.want:
                    self.busy = False
                    break
                repo, n = self.want.pop()
            r = _gh(repo, ["issue", "view", str(n), "--json", "title"], timeout=20)
            try:
                title = json.loads(r.stdout).get("title") if r.returncode == 0 else None
            except ValueError:
                title = None
            self.known[f"{repo}#{n}"] = runtime._change(title) if title else ""   # 取不到也记下，不反复问
            got = got or bool(title)
        registry.write_state(self.pf.home, issue_titles=self.known)
        if got:
            try:
                self.pf.channel.events.publish({"type": "dev", "chat": None})
            except Exception:
                pass


def issue_of(pf, cid, meta, since=0):
    """任务面板上这个对话的标题用哪个 issue：最近两轮里提到的、最近的那个，还有几个。
    只算这个对话记下过的（Agent 在这里建、重开、开 PR 的）；回答里贴链接只用来更新时间，只是提到别的对话在做的需求不算。"""
    made = refs(None, cid, meta)
    rs = made and {k: at for k, at in refs(getattr(pf.channel, "logs", None), cid, meta).items() if k in made}
    if not rs:
        return None
    (repo, n), at = max(rs.items(), key=lambda kv: kv[1])
    if at < since:                            # 最近两轮已经在聊别的了
        return None
    return {"repo": repo, "n": n, "title": pf.titles.get(repo, n) or "", "more": len(rs) - 1}


def _restarting():
    """排着等重启的开发版进程（safe-restart-run 还在：等手头的对话做完、重启、看新进程起没起来）。"""
    r = _run(["ps", "-axo", "command="], timeout=10)
    paths = set(runtime.dev_projects())
    out = []
    for line in (r.stdout or "").splitlines():
        if " ccim.cli safe-restart-run " in line:
            p = line.split(" safe-restart-run ", 1)[1].split(" --", 1)[0].strip()
            if p in paths:
                out.append(p)
    return out


def _phase():
    """这台 Mac 更新到哪一步了（#156）：装新版本 → 等手头的对话做完 → 重启。做完了返回空。
    网页平台自己也在重启的进程里，所以重启做完之前一律算「正在更新」。"""
    waiting = _restarting()
    if waiting:
        busy = any(c.get("busy") for p in waiting for c in (registry.read_state(p).get("chats") or {}).values())
        return f"等手头的对话做完就重启（最多 {runtime.WAIT_IDLE // 60} 分钟）" if busy else "正在重启，网页会断开十几秒"
    return "正在装新版本" if runtime.promoting() else ""


def _busy_now():
    """各个在跑的 ccim 进程里正在干活、重启会打断的对话：{进程: {对话: 这一轮开始的时间}}。
    用这一轮的开始时间认「是不是同一轮」：做完又起了新的一轮不算排队时在跑的那一轮（#672）。"""
    from . import daemon
    out = {}
    for p in registry.all_projects():
        if not daemon.running(p):
            continue
        cs = {cid: c.get("since") or "" for cid, c in (registry.read_state(p).get("chats") or {}).items()
              if c.get("busy") and not c.get("kept")}   # kept：重启不会断，不用等（#1151）
        if cs:
            out[p] = cs
    return out


def _still(waiting, now):
    """排队时记下的那几轮里还没做完的。"""
    return {p: {cid: s for cid, s in cs.items() if (now.get(p) or {}).get(cid) == s}
            for p, cs in waiting.items() if any((now.get(p) or {}).get(cid) == s for cid, s in cs.items())}


def _queue_file():
    return os.path.join(runtime._stable(), "restart-queue.json")


def load_queue():
    try:
        with open(_queue_file(), encoding="utf-8") as f:
            q = json.load(f)
        return q if isinstance(q, dict) and q.get("labels") else None
    except (OSError, ValueError):
        return None


def _save_queue(q):
    f = _queue_file()
    if not q:
        try:
            os.unlink(f)
        except OSError:
            pass
        return
    os.makedirs(runtime._stable(), exist_ok=True)
    with open(f + ".tmp", "w", encoding="utf-8") as fp:
        json.dump(q, fp, ensure_ascii=False)
    os.replace(f + ".tmp", f)


def _line_file():
    return os.path.join(runtime._stable(), "ship-line.json")


def load_line():
    """上线队列（#1104）：[{kind: ship / revert, req: 哪一次点的, pr, issue, title, url, chat, state, why, at, since, …}]，先来的在前。
    state：wait 排着 → sync 同步最新代码 → test 等检查 → merge 合并 → merged 合好了 / missed 没合上。"""
    try:
        with open(_line_file(), encoding="utf-8") as f:
            d = json.load(f)
        return [x for x in d if isinstance(x, dict) and x.get("state")] if isinstance(d, list) else []
    except (OSError, ValueError):
        return []


def _save_line(items):
    os.makedirs(runtime._stable(), exist_ok=True)
    f = _line_file()
    with open(f + ".tmp", "w", encoding="utf-8") as fp:
        json.dump(items, fp, ensure_ascii=False)
    os.replace(f + ".tmp", f)


def _left(items):
    """还没做完的：排着的和正在合的。"""
    return [x for x in items if x["state"] not in ("merged", "missed")]


def _conflicted(x):
    """因为冲突没合上的（#1117）：检查时发现的、合到一半对齐时发现的，说法不同，都写着「有冲突」。"""
    return x.get("kind") == "ship" and x.get("state") == "missed" and "有冲突" in (x.get("why") or "")


def _keep(x):
    return CONFLICT_KEEP if _conflicted(x) else LINE_KEEP


def _tag(x):
    return f"#{x.get('issue') or x.get('pr')}"


def _deploy_file():
    return os.path.join(runtime._stable(), "deploy-watch.json")


def load_deploy():
    try:
        with open(_deploy_file(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _save_deploy(d):
    f = _deploy_file()
    if not d:
        try:
            os.remove(f)
        except OSError:
            pass
        return
    os.makedirs(os.path.dirname(f), exist_ok=True)
    with open(f + ".tmp", "w", encoding="utf-8") as fp:
        json.dump(d, fp, ensure_ascii=False)
    os.replace(f + ".tmp", f)


def _remind(q, pf=None):
    """排了很久还没重启：在飞书提醒主人一次。"""
    return _tell_owner(f"{'、'.join(q.get('labels') or [])} 已经合并，这台 Mac 等手头的对话做完再重启，已经等了 {QUEUE_REMIND // 3600} 小时。"
                       "要马上生效，到网页「设置 → 开发」点「立即重启」；不急就不用管，对话都做完会自动重启。", q.get("caller"), pf)


def _tell_owner(text, caller=None, pf=None):
    """在飞书提醒主人：发起上线的对话是飞书里的就发到那个机器人，网页对话发到它的 Agent 接的飞书，
    都没有就找一个认了主人的飞书机器人。"""
    from . import agents, daemon
    feishu = lambda p: (registry.get(p) or {}).get("kind") not in ("platform", "weixin") and (registry.get(p) or {}).get("owner_open_id")
    c = caller or {}
    if c.get("process") and feishu(c["process"]):
        runtime.post_note(c["process"], runtime.OWNER, text)
        return True
    if pf and c.get("chat") and os.path.realpath(c.get("process") or "") == os.path.realpath(pf.home):
        try:
            aid = (pf.chats().get(c["chat"]) or {}).get("agent")
            if aid and any(st != "no_owner" for _, st in agents.notify_owner(aid, text, ["feishu"])):
                return True
        except Exception:
            log.debug("按对话找 Agent 的飞书没成功", exc_info=True)
    for p in registry.all_projects():
        if feishu(p) and daemon.running(p):
            runtime.post_note(p, runtime.OWNER, text)
            return True
    return False


def auto_scope(head, cwd=None):
    """能不能由 Agent 自己上线（#862）：看这个分支相对 main 改了什么。返回 {problems, tests, lines}；
    problems 为空才行，tests 是要跑的测试模块（PR 里新加、改过的）。"""
    main = cwd or runtime._repo()
    base = _run(["git", "-C", main, "merge-base", "origin/main", head], timeout=30).stdout.strip()
    r = _run(["git", "-C", main, "diff", "--numstat", "--no-renames", "-z", base, head], timeout=60) if base else None
    if not r or r.returncode != 0:
        return {"problems": ["比不出这个分支改了什么"], "tests": [], "lines": 0}
    files, lines = [], 0
    for ent in r.stdout.split("\0"):
        parts = ent.split("\t", 2)
        if len(parts) != 3:
            continue
        a, d, f = parts
        files.append(f)
        if not (f.startswith(("tests/", "docs/")) or f.endswith(".md")):
            lines += (int(a) if a.isdigit() else 0) + (int(d) if d.isdigit() else 0)
    problems = []
    risky = [f for f in files if f.startswith(AUTO_RISKY)]
    if risky:
        problems.append("改到了要人把关的部分：" + "、".join(risky))
    ui = [f for f in files if f.endswith(".html") or f.startswith("ccim/static/")]
    if ui:
        problems.append("改了界面（" + "、".join(ui) + "），截图给用户看过再上线")
    if lines > AUTO_LINES:
        problems.append(f"改了 {lines} 行代码，超过 {AUTO_LINES} 行")
    tests = sorted({f[:-3].replace("/", ".") for f in files
                    if f.startswith("tests/") and os.path.basename(f).startswith("test_") and f.endswith(".py")})
    if not tests:
        problems.append("没有新加或改过的测试")
    return {"problems": problems, "tests": tests, "lines": lines}


def run_tests(it, tests):
    """在 PR 最新的那次提交上跑这些测试（#862）。本机工作目录正好在那次提交上就用它，否则临时取出一份。返回 (通过没有, 输出最后几行)。"""
    main = runtime._repo()
    wt = dict((b, x) for x, b in runtime.worktrees()[1:]).get(it["branch"])
    tmp = None
    if not wt or _run(["git", "-C", wt, "rev-parse", "HEAD"], timeout=10).stdout.strip() != it["head"]:
        tmp = os.path.join(registry.HOME, "worktrees", f"auto-{it['pr']}")
        _run(["git", "-C", main, "worktree", "remove", "--force", tmp], timeout=60)
        r = _run(["git", "-C", main, "worktree", "add", "-q", "--detach", tmp, it["head"]], timeout=120)
        if r.returncode != 0:
            return False, "没法取出这个分支：" + (r.stderr or "").strip()[-200:]
        wt = tmp
    try:
        mods = [m for m in tests if os.path.exists(os.path.join(wt, m.replace(".", "/") + ".py"))]
        if not mods:
            return False, "PR 里的测试文件都删掉了，没有可跑的测试"
        py = os.path.join(main, ".venv", "bin", "python")
        py = py if os.path.exists(py) else sys.executable
        r = _run([py, "-m", "unittest", *mods], timeout=900, cwd=wt, env=dict(os.environ, PYTHONPATH=wt))
        return r.returncode == 0, "\n".join(((r.stderr or "") + (r.stdout or "")).strip().splitlines()[-15:])
    finally:
        if tmp:
            _run(["git", "-C", main, "worktree", "remove", "--force", tmp], timeout=60)


def _notes_file():
    return os.path.join(runtime._stable(), "notices.json")


def load_notes():
    """网页顶部的推送（#862）：{seen: 见过的 PR, items: [...]}。还没有这个文件返回 None。"""
    try:
        with open(_notes_file(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def _save_notes(d):
    os.makedirs(runtime._stable(), exist_ok=True)
    f = _notes_file()
    with open(f + ".tmp", "w", encoding="utf-8") as fp:
        json.dump(d, fp, ensure_ascii=False)
    os.replace(f + ".tmp", f)


def _num(text):
    m = re.search(r"#(\d+)", text or "")
    return int(m.group(1)) if m else None


def _body(cache):
    """开发页数据里除了「什么时候查的」以外的内容，用来看两次查到的一不一样。"""
    return {k: v for k, v in (cache or {}).items() if k != "at"}


class Dev:
    nlock = threading.Lock()                  # 推送（#862）：刷新和上线两个线程都会改
    llock = threading.RLock()                 # 上线队列（#1104）

    def __init__(self, pf):
        self.pf = pf
        self.cache, self.at, self.lock = None, 0, threading.Lock()
        self._refresh_started = 0
        self.job = None                       # 正在做的上线 / 更新：{kind, prs, names, state, step, note, error, at}
        self.started = runtime._git("rev-parse", "HEAD").stdout.strip() if runtime._is_dev_install() else None   # 这个进程启动时用的代码
        self.job = self._load_job()
        if runtime.inside(pf.home):           # 只在跑这个平台的进程里（#1053）：测试里建的平台线程会活过测试，接着动真实的排队记录、抢先重启
            threading.Thread(target=self._watch, daemon=True).start()

    # ----- 读 -----

    def overview(self, fresh=False):
        fresh_since = time.monotonic_ns() if fresh else None
        seen_at = self.at
        ttl = 5 if (self.cache or {}).get("updating") else REFRESH   # 后台升级还没做完：做完马上重算（#156 第三轮）
        if fresh or not self.cache:           # 明确要最新的、还没有任何数据：等这次查完
            self.refresh(if_unchanged=seen_at, fresh_since=fresh_since)
        elif time.time() - seen_at > ttl:     # 过期了：上一份先给出去，后台去查（#916）。请求不等 git 和 GitHub
            self._refresh_soon(seen_at)
        return dict(self.cache or {}, job=self.job, queue=self._queue_view(), line=self.line_view())   # 排队等重启的现算，不等缓存

    def _refresh_soon(self, seen_at):
        """后台查一次；查完内容变了，让开着的页面重新取。已经有一次在查就不再起。"""
        if self.lock.locked() or getattr(self, "_soon", False):
            return
        self._soon = True
        old = _body(self.cache)

        def go():
            try:
                self.refresh(if_unchanged=seen_at)
                if _body(self.cache) != old:
                    self._publish()
            finally:
                self._soon = False
        threading.Thread(target=go, daemon=True).start()

    def badge(self):
        """红点上的数：等验收的 + （有没升级的就算一个）。只读缓存，不现取。"""
        c = self.cache or {}
        return len(c.get("review") or []) + (1 if (c.get("merged") or c.get("stale")) and not c.get("updating") else 0)

    def refresh(self, if_unchanged=None, fresh_since=None):
        with self.lock:
            if if_unchanged is not None and self.at != if_unchanged:
                # 强制刷新可能紧跟在一次操作后，不能复用操作前就开始的后台查询。
                if fresh_since is None or self._refresh_started >= fresh_since:
                    return
            self._refresh_started = time.monotonic_ns()
            try:
                self.cache, self.at = self._build(), time.time()
            except Exception as e:
                log.warning("开发页数据出错", exc_info=True)
                self.cache, self.at = {"error": str(e)}, time.time()

    def _build(self):
        repo = _repo()
        if not repo:
            return {"error": "这个代码目录没有连到 GitHub。"}
        runtime._git("fetch", "-q", "origin", "main")
        wts = {b: p for p, b in runtime.worktrees()[1:]}
        trying = runtime.trying()
        r = _gh(repo, ["pr", "list", "--state", "open", "--limit", "50", "--json",
                       "number,title,headRefName,url,isDraft,mergeStateStatus,statusCheckRollup,closingIssuesReferences,updatedAt,"
                       "body,additions,deletions,changedFiles"])
        if r.returncode != 0:
            raise RuntimeError("读不到 GitHub 上的 PR：" + (r.stderr or r.stdout).strip()[-200:])
        prs = json.loads(r.stdout or "[]")
        for p in prs:
            issues = [i["number"] for i in p.get("closingIssuesReferences") or []] or [n for n in [_num(p["title"])] if n]
            if issues:
                PR_ISSUE[(repo, p["number"])] = issues[0]
        shipped = self._shipped(repo)
        cur = (runtime._channel().get("current") or "").rsplit("-", 1)[-1]
        log_out = runtime._git("log", "--format=%H%x09%s%x09%ct", f"{cur}..origin/main").stdout if cur else ""
        for line in log_out.splitlines():     # 合并进来的提交：「… #issue (#PR)」
            m = re.search(r"#(\d+)\D*\(#(\d+)\)\s*$", line.split("\t")[1] if "\t" in line else "")
            if m:
                PR_ISSUE[(repo, int(m.group(2)))] = int(m.group(1))
        links = self._links(repo)
        active = _trial_members(trying["branch"]) | {trying["branch"]} if trying else set()
        review = []
        for p in prs:
            issues = [i["number"] for i in p.get("closingIssuesReferences") or []] or [n for n in [_num(p["title"])] if n]
            n = issues[0] if issues else None
            review.append({"pr": p["number"], "url": p["url"], "issue": n, "title": runtime._change(p["title"]),
                           "branch": p["headRefName"], "local": p["headRefName"] in wts,
                           "trying": p["headRefName"] in active,
                           "checks": _checks(p.get("statusCheckRollup")), "behind": p.get("mergeStateStatus") == "BEHIND",
                           "draft": p.get("isDraft"), "updated": p.get("updatedAt"), "chat": links.get(n),
                           "summary": pr_summary(p.get("body")), "files": p.get("changedFiles"),
                           "additions": p.get("additions"), "deletions": p.get("deletions")})
        try:
            self._note_review(review)
        except Exception:
            log.warning("记等验收的推送出错", exc_info=True)
        merged = []
        if cur:
            for line in log_out.splitlines():
                sha, subj, ct = (line.split("\t") + ["", ""])[:3]
                n = _num(subj)
                merged.append({"commit": sha[:7], "issue": n, "title": runtime._change(subj), "at": int(ct or 0),
                               "chat": links.get(n)})
        for x in shipped:
            x["chat"] = links.get(x["issue"])
        main = runtime._git("rev-parse", "origin/main").stdout.strip()
        phase = _phase()                      # 更新做到一半时按旧版本算会说「有改动没用上」，这时不算
        updating = bool(phase)
        promote = bool(main) and runtime.stable_behind(main)
        restart = not trying and (not runtime._is_dev_install() or   # 跑着稳定版顶上的：「更新这台 Mac」换回开发版（#694）
                                  bool(main and self.started) and runtime.needs_restart(self.started, main, live=True))
        if main and not updating and not promote and not restart and not trying and not load_queue():
            # 只改了文档、网页这类不用重启的（#228）：代码目录直接跟上，不提示「更新这台 Mac」
            if not runtime._git("rev-parse", "HEAD").stdout.strip().startswith(main):
                _run(["git", "-C", runtime._repo(), "pull", "-q", "--ff-only"], timeout=120)
            merged = []
        return {"repo": repo, "review": review, "merged": [] if updating else merged, "updating": updating, "phase": phase,
                "shipped": shipped,
                "stable": runtime._channel().get("current"),
                "last": runtime.last_promote(),
                "local_url": f"http://127.0.0.1:{registry.read_state(self.pf.home).get('port') or 8977}/",
                "trying": trying and {"label": trying.get("label"), "branch": trying.get("branch")},
                "stale": restart and not updating,
                "restart": promote or restart,     # 「更新这台 Mac」会不会重启
                "at": time.time()}

    def _queue_view(self):
        q = load_queue()
        if not q:
            return None
        left = _still(q.get("wait") or {}, _busy_now())
        return {"labels": q["labels"], "at": q.get("at"), "chats": sum(len(cs) for cs in left.values())}

    def _shipped(self, repo):
        """已上线的需求（#201）：最近合并的 PR 按 issue 合起来，一个 issue 改过几轮只列一条（最后那次的标题和时间）。"""
        r = _gh(repo, ["pr", "list", "--state", "merged", "--limit", "200", "--json",
                       "number,title,url,mergedAt,closingIssuesReferences"])
        if r.returncode != 0:
            return []
        out = {}
        rows = json.loads(r.stdout or "[]")
        self.merged_prs = {p["number"] for p in rows}   # 上线确认卡片（#1073）打开对话时补最终状态
        for p in sorted(rows, key=lambda p: p.get("mergedAt") or ""):
            issues = [i["number"] for i in p.get("closingIssuesReferences") or []] or [n for n in [_num(p["title"])] if n]
            n = issues[0] if issues else None
            if n:
                PR_ISSUE[(repo, p["number"])] = n
            k = n or f"pr{p['number']}"
            rounds = out[k]["rounds"] + 1 if k in out else 1
            out[k] = {"issue": n, "pr": p["number"], "url": p["url"], "title": re.sub(r"\s*\(?#\d+\)?", "", p["title"]).strip(),
                      "merged": p.get("mergedAt"), "rounds": rounds}
        return sorted(out.values(), key=lambda x: x["merged"] or "", reverse=True)

    def _links(self, repo):
        """issue 编号 → 提这个需求的对话（网页对话）：最早记下在做它的那个。群聊里 @ 的 Agent、侧边对话记在它们自己的子对话上，
        算外层的对话。一个都没记下的（老对话、别处建的）才用最早贴过它链接的：只是提到它的对话不能盖过真正在做的。"""
        made, said = {}, {}
        chats, logs = self.pf.chats(), getattr(self.pf.channel, "logs", None)

        def add(out, n, cid, m, at):
            if n not in out or at < out[n]["at"]:
                out[n] = {"id": cid, "title": m.get("title") or "", "agent": m.get("agent"), "at": at}

        known = set()                         # 记下过的：对话删掉了也不拿只是提到它的顶上
        for cid, m in chats.items():
            if m.get("helper"):
                continue
            top, sub = _outer(chats, cid), bool(m.get("mention_of") or m.get("side_of"))
            for x in m.get("issues") or []:
                if x.get("kind") == "issue" and x.get("repo") == repo and x.get("n"):
                    known.add(x["n"])
                    if top:
                        add(made, x["n"], top, chats[top], x.get("at") or 0)
            if not sub:
                for (r, n), at in refs(logs, cid, {}, first=True).items():
                    if r == repo:
                        add(said, n, cid, m, at)
        return {**{n: v for n, v in said.items() if n not in known}, **made}

    # ----- 网页顶部的推送（#862）-----

    def _edit_notes(self, fn):
        """改推送：fn(d) 改 d，返回 True 才存。存了就推一下网页。"""
        with self.nlock:
            d = load_notes() or {"seen": [], "items": []}
            if not fn(d):
                return
            _save_notes(d)
        self._publish()

    def _note(self, key, **kw):
        """按需求（issue，没有就按 PR）记一条：同一个需求从等验收、准备上线到已上线一直是这一条，变了就重新显示。"""
        def go(d):
            old = next((x for x in d["items"] if x["key"] == key), None)
            it = dict(old or {}, key=key, at=time.time(), hide=False, **kw)
            d["items"] = [x for x in d["items"] if x["key"] != key] + [it]
            d["items"] = d["items"][-50:]
            return True
        self._edit_notes(go)

    def _note_review(self, review):
        """新开的 PR：推一条「做完了，等你验收」。头一回（还没有记录）只记下现有的，不推；PR 关了、合了，这条也去掉。"""
        def go(d):
            if not d.get("seen") and not d.get("items") and load_notes() is None:
                d["seen"] = [p["pr"] for p in review]
                return True
            seen, live, changed = set(d.get("seen") or []), {p["pr"] for p in review}, False
            for p in review:
                if p["pr"] in seen or p.get("draft"):
                    continue
                seen.add(p["pr"])
                key = str(p["issue"]) if p.get("issue") else f"pr{p['pr']}"
                old = next((x for x in d["items"] if x["key"] == key), None)
                if old and old["state"] in ("ship", "reverting") and old.get("wait"):
                    continue
                d["items"] = [x for x in d["items"] if x["key"] != key] + [
                    {"key": key, "state": "review", "issue": p.get("issue"), "pr": p["pr"], "title": p["title"], "url": p["url"],
                     "chat": p.get("chat"), "at": time.time(), "hide": False}]
                changed = True
            gone = [x for x in d["items"] if x["state"] == "review" and x["pr"] not in live]
            if gone:
                d["items"] = [x for x in d["items"] if x not in gone]
                changed = True
            if seen != set(d.get("seen") or []):
                d["seen"] = sorted(seen)[-300:]
                changed = True
            return changed
        self._edit_notes(go)

    def notices(self):
        """网页顶部显示的推送：没关掉的，已上线、撤回了的只留一天；新的在前，最多 5 条。"""
        d = load_notes() or {}
        now = time.time()
        out = [x for x in d.get("items") or [] if not x.get("hide")
               and not (x["state"] in ("ship", "revert", "failed") and not x.get("wait") and now - x.get("at", 0) > NOTE_KEEP)]
        return [{k: x.get(k) for k in ("key", "state", "wait", "issue", "pr", "title", "url", "chat", "at", "auto", "error")}
                for x in sorted(out, key=lambda x: -x.get("at", 0))[:5]]

    def restart_wait(self):
        """上线后等重启（#1079），给对话里的等待条：phase 是 queue（排队等对话做完）或 restart（正在重启、还没换上）；
        chats 是要显示的对话（发起上线的、需求所在的），left 是还在等的对话数。没有在等的返回 None。
        后面还有在合的（#1104）phase 是 line，more 是还有几个。
        关掉的推送也算；排完队超过 RESTART_SHOW 还没换上的不再显示，免得一直挂着。"""
        q, now = load_queue(), time.time()
        notes = [x for x in (load_notes() or {}).get("items") or [] if x.get("wait") and x.get("state") in ("ship", "revert")]
        if not q:
            notes = [x for x in notes if now - x.get("at", 0) < RESTART_SHOW]
            if not notes:
                return None
        chats = {(x.get("chat") or {}).get("id") for x in notes} | {((q or {}).get("caller") or {}).get("chat")}
        labels = (q or {}).get("labels") or ["#" + str(x.get("issue") or x.get("pr")) for x in notes]
        out = {"phase": "queue" if q else "restart", "labels": labels, "chats": sorted(c for c in chats if c)}
        # 标题取自等待中的推送，包含已关闭和排在前五条之外的需求。保留 labels 兼容旧网页。
        out["items"] = [{"number": x.get("issue") or x.get("pr"), "title": x.get("title") or "",
                         "chat": (x.get("chat") or {}).get("id"), "revert": x["state"] == "revert"}
                        for x in notes if x.get("issue") or x.get("pr")]
        more = len(_left(load_line())) if self._shipping() else 0
        if more:                              # 全部合好才一起重启
            return dict(out, phase="line", more=more)
        if q:
            out["left"] = sum(len(cs) for cs in _still(q.get("wait") or {}, _busy_now()).values())
        return out

    def pr_states(self):
        """上线确认卡片（#1073）：PR 编号 → 状态（open 等你确认 / trying 试用中 / line 排队上线 / going 正在上线 / wait 已合并等重启 /
        live 已上线 / revert 已撤回）。读缓存和推送记录，跟着整体状态给网页；开发页有变化时整体状态会重取。"""
        out = {}
        for p in (self.cache or {}).get("review") or []:
            out[p["pr"]] = "trying" if p.get("trying") else "open"
        for x in (load_notes() or {}).get("items") or []:   # 关掉的推送也算：状态还是那个状态
            if x.get("pr") and x.get("state") in ("ship", "revert", "reverting", "failed"):
                out[x["pr"]] = "wait" if x["state"] == "ship" and x.get("wait") else "revert" if x["state"] == "revert" else "live"
        for x in _left(load_line()):
            if x["kind"] == "ship":
                out[x["pr"]] = "line" if x["state"] == "wait" else "going"
        return {str(k): v for k, v in out.items()}

    def pr_final(self, pr, at=0):
        """不在开着的、也没有推送记录的 PR（老卡片）：合并过的算已上线，其余算关掉了。
        还没查过 GitHub、或者上次查是在卡片放出来之前（刚开的 PR 还不在缓存里）时不知道。"""
        if not self.cache or "review" not in self.cache or self.at < (at or 0) + 3:
            return None
        if pr in getattr(self, "merged_prs", ()):
            return "live"
        if any(p["pr"] == pr for p in self.cache["review"]):
            return None
        return "closed"

    def ships(self):
        """开着的 PR 和提它的对话（任务面板「待上线」，#1073）：只读缓存。"""
        return [{"pr": p["pr"], "issue": p.get("issue"), "title": p.get("title"), "url": p.get("url"),
                 "local": p.get("local"), "draft": p.get("draft"), "checks": p.get("checks"),
                 "chat": (p.get("chat") or {}).get("id"), "chat_title": (p.get("chat") or {}).get("title"),
                 "agent": (p.get("chat") or {}).get("agent")}
                for p in (self.cache or {}).get("review") or []]

    def dismiss(self, key):
        def go(d):
            hit = [x for x in d["items"] if x["key"] == key and not x.get("hide")]
            for x in hit:
                x["hide"] = True
            return bool(hit)
        self._edit_notes(go)
        return {"ok": True}

    def _live_tick(self):
        """准备上线、撤回的那几条：这个进程跑的代码已经包含（或者不用重启就用上了）就改成已上线。"""
        d = load_notes()
        waiting = [x for x in (d or {}).get("items") or [] if x.get("wait") and x.get("sha")]
        if not waiting or load_queue() or not self.started:
            return
        done = [x["key"] for x in waiting
                if runtime._git("merge-base", "--is-ancestor", x["sha"], self.started).returncode == 0
                or not runtime.needs_restart(self.started, x["sha"], live=True)]
        if done:
            def go(d):
                for x in d["items"]:
                    if x["key"] in done:
                        x.update(wait=False, at=time.time(), hide=False)
                return True
            self._edit_notes(go)
            self._tell_live(done)

    def _tell_live(self, keys):
        """几个对话的上线合到一次重启里（#1104）：重启的说明只发给最后那个对话，其余的在这里各说一声。"""
        with self.llock:
            items = load_line()
            hit = [x for x in items if x.get("tell") and x.get("key") in keys]
            for x in hit:
                x["tell"] = False
            if hit:
                _save_line(items)
        by = {}
        for x in hit:
            c = x["caller"]
            by.setdefault((c["process"], c["chat"]), []).append(_tag(x))
        for (p, c), tags in by.items():
            live = livenote.build(tags)
            runtime.post_note(p, c, livenote.text(live), live)

    # ----- 做 -----

    def _publish(self):
        try:
            self.pf.channel.events.publish({"type": "dev", "chat": None})
        except Exception:
            pass

    def _start(self, kind, fn, **extra):
        with self.llock:
            if self.job and self.job.get("state") == "running":
                raise ValueError("正在上线，全部合好后会一起更新。" if self._shipping() else "正在更新，等它做完。")
            self.job = {"kind": kind, "state": "running", "step": "", "error": None, "at": time.time(), **extra}
        self._publish()

        def go():
            job = self.job                    # 做完的那一刻可能又起了新的一件，别改到它
            try:
                res = dict(state="done", step="", note=fn())
            except Exception as e:
                log.warning("开发页 %s 出错", kind, exc_info=True)
                res = dict(state="failed", error=str(e))
            job.update(res, at=time.time())
            self._save_job(job)
            self._kick()                      # 收尾时又点了上线的：接着做
            self.refresh()
            self._publish()
        threading.Thread(target=go, daemon=True).start()
        return {"ok": True}

    def _step(self, text):
        self.job["step"] = text
        self._publish()

    def try_(self, what):
        """体验某个需求（PR 编号对应的分支），或切回正式版本（main）。会重启本机跑开发版的进程，网页平台也在里面。"""
        if what != "main":
            p = next((x for x in (self.cache or {}).get("review") or [] if str(x["pr"]) == str(what)), None)
            if not p or not p["local"]:
                raise ValueError("这台电脑上没有这个需求的工作目录。")
            what = p["branch"]
        label, results = runtime.set_try(what)
        self.refresh()
        return {"label": label, "results": results}

    def check(self, prs):
        """上线前先看一遍（#207）：哪些能合、哪些合不了（为什么），叠在一起的按什么顺序合。不改任何东西。"""
        repo, main = _repo(), runtime._repo()
        if not repo:
            raise ValueError("这个代码目录没有连到 GitHub。")
        info = {}
        for n in dict.fromkeys(int(x) for x in prs or []):
            r = _gh(repo, ["pr", "view", str(n), "--json", "number,title,state,isDraft,mergeStateStatus,statusCheckRollup,"
                                                           "headRefName,headRefOid,closingIssuesReferences"])
            if r.returncode != 0:
                raise RuntimeError(f"读不到 PR #{n}：" + (r.stderr or r.stdout).strip()[-200:])
            info[n] = json.loads(r.stdout or "{}")
        heads = [x["headRefName"] for x in info.values() if x.get("state") == "OPEN"]
        _run(["git", "-C", main, "fetch", "-q", "origin", "main", *heads], timeout=120)

        def has(a, b):                        # b 的分支里包含 a 的最新提交：b 叠在 a 后面
            return _run(["git", "-C", main, "merge-base", "--is-ancestor", info[a]["headRefOid"], info[b]["headRefOid"]],
                        timeout=30).returncode == 0
        live = [n for n, x in info.items() if x.get("state") == "OPEN"]
        below = {n: [m for m in live if m != n and has(m, n)] for n in live}
        order = sorted(live, key=lambda n: (len(below[n]), n))   # 叠得越少越先合
        items = []
        for n in order:
            x = info[n]
            issues = [i["number"] for i in x.get("closingIssuesReferences") or []] or [k for k in [_num(x["title"])] if k]
            it = {"pr": n, "issue": issues[0] if issues else None, "title": runtime._change(x["title"]),
                  "branch": x["headRefName"], "head": x["headRefOid"],
                  "after": [m for m in below[n] if not any(m in below[k] for k in below[n])],   # 直接叠在谁后面
                  "problem": None}
            if x.get("isDraft"):
                it["problem"] = "还是草稿"
            elif _checks(x.get("statusCheckRollup")) == "fail":
                it["problem"] = "检查没通过"
            elif _run(["git", "-C", main, "merge-tree", "--write-tree", "origin/main", x["headRefOid"]],
                      timeout=60).returncode != 0:
                it["problem"] = CONFLICT
            items.append(it)
        bad = {it["pr"] for it in items if it["problem"]}
        for it in items:                      # 叠在合不了的后面的，也合不了
            if not it["problem"] and any(m in bad for m in below[it["pr"]]):
                it["problem"] = "叠在合不了的 " + "、".join(f"#{m}" for m in below[it["pr"]] if m in bad) + " 后面"
                bad.add(it["pr"])
        for it in items:                      # 合进去之后这台 Mac 要不要重启（#228）：只改了文档这类的不用
            base = _run(["git", "-C", main, "merge-base", "origin/main", it["head"]], timeout=30).stdout.strip()
            it["restart"] = runtime.needs_restart(base, it["head"])
        return {"items": items, "merged": [n for n, x in info.items() if x.get("state") == "MERGED"],
                "pending": bool((getattr(self, "cache", None) or {}).get("restart"))}   # 之前合进去、还没用上的要重启

    # ----- 上线队列（#1104）：一次只合一个，正在上线时再点的排到后面，全部合好后只更新、重启一次 -----

    def _shipping(self):
        j = self.job or {}
        return j.get("state") == "running" and j.get("kind") in ("ship", "revert")

    def line_view(self):
        """网页、桌面助理显示的上线队列：排着的、正在合的、合好了还没生效的、没合上的。做完很久的不给。"""
        now, waiting = time.time(), {x["key"] for x in (load_notes() or {}).get("items") or [] if x.get("wait")}
        out = []
        for x in load_line():
            if x["state"] in ("merged", "missed") and now - x.get("since", 0) > _keep(x) and x.get("key") not in waiting:
                continue
            row = dict({k: x.get(k) for k in ("kind", "pr", "issue", "title", "url", "chat", "state", "why", "at", "since")},
                       live=x["state"] == "merged" and x.get("key") not in waiting)
            if _conflicted(x):                # 能交给 Agent 处理的（#1117）；PR 后来合了、关了就不用再处理
                if self.at > x.get("since", 0) and not any(p["pr"] == x["pr"] for p in (self.cache or {}).get("review") or [x]):
                    continue
                row.update(conflict=True, fix=conflicts.view(self.pf, x.get("fix")))
            out.append(row)
        return out

    def resolve(self, prs):
        """因为冲突没合上的几个，一次交给负责这个代码目录的 Agent（#1117）。"""
        return conflicts.hand_over(self, prs)

    def mark_fix(self, prs, cid):
        with self.llock:
            items = load_line()
            for x in items:
                if x["pr"] in prs and _conflicted(x):
                    x["fix"] = {"id": cid, "at": time.time()}
            _save_line(items)
        self._publish()

    def _set(self, x, **kw):
        """改队列里的一项（x 是取出来的那份，一起改）。换了状态就从现在起重新计时。"""
        if kw.get("state") not in (None, x.get("state")):
            kw["since"] = time.time()
        x.update(kw)
        with self.llock:
            items = load_line()
            for y in items:
                if (y.get("req"), y.get("kind"), y.get("pr")) == (x.get("req"), x.get("kind"), x.get("pr")):
                    y.update(kw)
            _save_line(items)
        self._publish()

    def _begin(self, x):
        """轮到它了：还在队列里就标成正在做，之后不能再取消；已经取消的返回 False。"""
        with self.llock:
            if not any(y["req"] == x["req"] and y["pr"] == x["pr"] for y in load_line()):
                return False
            self._set(x, state="sync")
            return True

    def _add(self, new):
        """排进队列，没有在做的就马上开始。返回前面还有几个。已经在队列里、还没做完的不重复排。"""
        now = time.time()
        with self.llock:
            items = load_line()
            left = _left(items)
            has = {(x["kind"], x["pr"]) for x in left}
            new = [dict(x, state="wait", at=now, since=now) for x in new if (x["kind"], x["pr"]) not in has]
            again = {x["pr"] for x in new}
            keep = [x for x in items if x in left or (x["pr"] not in again and (now - x.get("since", 0) < _keep(x) or x.get("tell")))]
            _save_line(keep + new)
        self._kick()
        self._publish()
        return len(left)

    def _kick(self):
        """队列里有没做完的、现在没有在做的就开始。更新要重启网页平台时先等重启，起来后 _tick 接着做。"""
        with self.llock:
            left = _left(load_line())
            if not left or (self.job or {}).get("state") == "running" or time.time() < getattr(self, "hold", 0):
                return
            self._start(left[0]["kind"], self._run_line, prs=[x["pr"] for x in left if x["kind"] == "ship"], names=[_tag(x) for x in left])

    def ship(self, prs, caller=None, auto=False):
        """上线（#156 第二轮、#207、#1104）：排进队列。轮到时先检查，这一次点的有合不了的就都不合；逐个合并，中途某个合不上就跳过它和叠在它后面的，
        其余接着合（#207 第二轮）。
        caller：在对话里运行 ccim ship 时发起的那个对话（#282），重启好了在那里说明各进程的版本。"""
        caller = caller if isinstance(caller, dict) and caller.get("chat") and caller.get("process") else None
        prs = list(dict.fromkeys(int(n) for n in prs or []))
        if not prs:
            raise ValueError("先选要上线的需求。")
        if auto and len(prs) != 1:
            raise ValueError("Agent 自己上线一次只上一个。")
        info, req = {x["pr"]: x for x in (self.cache or {}).get("review") or []}, uuid.uuid4().hex[:8]
        new, fix = [], {x["pr"]: x["fix"] for x in load_line() if x.get("fix")}   # 处理过又撞上了的：还是原来那个对话接着处理（#1117）
        for n in prs:
            r = info.get(n) or {}
            new.append({"kind": "ship", "req": req, "pr": n, "issue": r.get("issue"), "title": r.get("title") or "", "url": r.get("url"),
                        "chat": r.get("chat"), "key": str(r["issue"]) if r.get("issue") else f"pr{n}", "caller": caller, "auto": bool(auto),
                        **({"fix": fix[n]} if n in fix else {})})
        return {"ok": True, "ahead": self._add(new)}

    def revert(self, key):
        """撤回已上线的需求（#862）：把它的 PR 的改动反过来，开一个撤回的 PR，照上线的流程合并、更新这台 Mac。"""
        it = next((x for x in (load_notes() or {}).get("items") or [] if x["key"] == key and x["state"] in ("ship", "failed")), None)
        if not it or not it.get("pr"):
            raise ValueError("找不到这次上线。")
        new = dict({k: it.get(k) for k in ("pr", "issue", "title", "url", "chat", "key")}, kind="revert", req=uuid.uuid4().hex[:8])
        return {"ok": True, "ahead": self._add([new])}

    def unship(self, pr):
        """取消还在排队的。轮到了的停不下来：可能已经合进去了。"""
        with self.llock:
            items = load_line()
            hit = [x for x in items if x["pr"] == int(pr or 0) and x["state"] == "wait"]
            if not hit:
                raise ValueError("已经轮到它了，取消不了。")
            _save_line([x for x in items if x not in hit])
        self._publish()
        return {"ok": True}

    def _take(self):
        """轮到的那一次点的几个。上次做到一半平台重启了的（状态不是 wait）从头检查：已经合进去的会认出来。"""
        with self.llock:
            left = _left(load_line())
            items = [x for x in left if x["req"] == left[0]["req"]] if left else []
            for x in items:
                x["again"] = x["state"] != "wait"
                x["state"] = "wait"
            if items:
                self.job.update(kind=items[0]["kind"], names=[_tag(x) for x in left], prs=[x["pr"] for x in left if x["kind"] == "ship"])
                for x in items:
                    self._set(x, state="sync")
        return items

    def _run_line(self):
        """一次一次地做，做完一次再看有没有新排进来的；都做完了才更新这台 Mac，几次上线只重启一次。"""
        done, missed, last = [], [], None
        # 前几次合进去的也算（重启前合的、上一轮合的）：后点的可能叠在它们后面
        run = {"heads": {x["pr"]: x["head"] for x in load_line() if x["state"] == "merged" and x.get("head")}, "failed": {}}
        self.job.update(done=done, missed=missed)
        mine = []
        while True:
            items = self._take()
            if not items:
                break
            mine += items
            n = len(done)
            try:
                if items[0]["kind"] == "revert":
                    self._revert(items[0])
                    done.append(f"撤回 {_tag(items[0])}")
                else:
                    self._ship(items, run, done)
            except Exception as e:
                log.warning("上线 %s 出错", "、".join(_tag(x) for x in items), exc_info=True)
                for x in _left(items):
                    self._set(x, state="missed", why=str(e))
            missed += [{"tag": _tag(x), "pr": x["pr"], "why": x.get("why") or ""} for x in items if x["state"] == "missed"]
            if len(done) > n:
                last = items[0].get("caller") or last
                try:
                    self._watch_deploy(done[n:], items[0].get("caller"))
                except Exception:
                    log.warning("记下要盯的服务器版本出错", exc_info=True)
        mine = [x for x in mine if x["state"] in ("merged", "missed")]
        if not mine:                          # 都取消了
            return ""
        self.job.update(names=[_tag(x) for x in mine], prs=[x["pr"] for x in mine if x["kind"] == "ship"])
        if not done:
            if len(mine) == 1:
                raise RuntimeError(missed[0]["why"])
            raise RuntimeError("一个都没合上：" + "；".join(f"{m['tag']} {m['why']}" for m in missed))
        self.caller = last
        quiet = self._enqueue(done)
        for x in mine:                        # 重启的说明只发给最后发起的那个对话，其余的等生效了再说（_tell_live）；不用重启的没有说明，先回来的都要说
            if x["state"] == "merged" and x.get("caller") and (x["caller"] != last or quiet and x["req"] != mine[-1]["req"]):
                self._set(x, tell=True)
        if quiet:
            self._live_tick()
        ups, backs = [t for t in done if t.startswith("#")], [t[3:] for t in done if not t.startswith("#")]
        text = "，".join(([f"{'、'.join(ups)} 已上线"] if ups else []) + ([f"已撤回 {'、'.join(backs)}"] if backs else []))
        if quiet is None:
            self.job["queued"] = True
            return text + "，这台 Mac 等手头的对话做完再重启生效"
        return text + ("，不用重启" if quiet else "")

    def _revert(self, note):
        repo, main, pr = _repo(), runtime._repo(), note["pr"]
        tag = _tag(note)
        if note.get("again"):                 # 上次做到一半平台重启了：不知道撤到哪一步，不自动重做
            self._note(note["key"], state="failed", wait=False, error="撤回到一半时重启了，再撤回一次")
            raise RuntimeError("撤回到一半时重启了，再撤回一次")
        self._note(note["key"], state="reverting", wait=True, error=None)
        try:
            self._step(f"撤回 {tag}")
            r = _gh(repo, ["pr", "view", str(pr), "--json", "state,mergeCommit"])
            info = json.loads(r.stdout or "{}") if r.returncode == 0 else {}
            sha = (info.get("mergeCommit") or {}).get("oid")
            if info.get("state") != "MERGED" or not sha:
                raise RuntimeError("这个需求的 PR 没有合并，不用撤回")
            branch, tmp = f"revert-{pr}", os.path.join(registry.HOME, "worktrees", f"revert-{pr}")
            title = f"撤回：{note.get('title') or ''} {tag}".replace("  ", " ")
            _run(["git", "-C", main, "fetch", "-q", "origin", "main"], timeout=120)
            _run(["git", "-C", main, "worktree", "remove", "--force", tmp], timeout=60)
            r = _run(["git", "-C", main, "worktree", "add", "-q", "--detach", tmp, "origin/main"], timeout=120)
            if r.returncode != 0:
                raise RuntimeError("没法取出最新的代码：" + (r.stderr or "").strip()[-200:])
            try:
                r = _run(["git", "-C", tmp, "revert", "--no-edit", sha], timeout=120)
                if r.returncode != 0:
                    _run(["git", "-C", tmp, "revert", "--abort"], timeout=30)
                    raise RuntimeError("后来上线的改动用到了它，没法自动撤回，回到提这个需求的对话让 Agent 处理")
                _run(["git", "-C", tmp, "commit", "-q", "--amend", "-m", title], timeout=30)
                head = _run(["git", "-C", tmp, "rev-parse", "HEAD"], timeout=10).stdout.strip()
                r = _run(["git", "-C", tmp, "push", "-q", "-f", "origin", f"HEAD:refs/heads/{branch}"], timeout=120)
                if r.returncode != 0:
                    raise RuntimeError("推送失败：" + (r.stderr or "").strip()[-200:])
            finally:
                _run(["git", "-C", main, "worktree", "remove", "--force", tmp], timeout=60)
            r = _gh(repo, ["pr", "create", "--base", "main", "--head", branch, "--title", title,
                           "--body", f"撤回 #{pr} 的改动。"], timeout=120)
            m = re.search(r"/pull/(\d+)", r.stdout or "")
            if not m:
                raise RuntimeError("开撤回的 PR 没成功：" + (r.stderr or r.stdout).strip()[-200:])
            self._merge({"pr": int(m.group(1)), "branch": branch, "head": head, "after": []}, f"撤回 {tag}", line=note)
            if note.get("issue"):             # 需求回到没做完：issue 重新打开
                _gh(repo, ["issue", "reopen", str(note["issue"]), "-c", f"上线后撤回了（#{m.group(1)}）。"])
        except Exception as e:
            self._note(note["key"], state="failed", wait=False, error=str(e))
            raise
        self._note(note["key"], state="revert", wait=True, sha=runtime._git("rev-parse", "origin/main").stdout.strip())
        self._set(note, state="merged")

    def update(self):
        """已经合并了（比如 Agent 在对话里合的）、这台 Mac 还没用上：只做更新。排着队等重启的（#672）就是「立即重启」：
        照旧最多等 3 分钟，没做完的对话重启后接着做。"""
        if (self.job or {}).get("state") == "running" and self.job.get("kind") == "update":
            return {"ok": True}
        return self._start("update", self._run_queue)

    # ----- 上线后排队等重启（#672）-----

    def _enqueue(self, done):
        """合并完：要重启的先不重启，排到上线这一刻正在干活的对话都做完。返回 None 表示排上了；
        不用重启的直接更新（True / False 同 _update）。排着时又上线了别的，合到同一次。"""
        runtime._git("fetch", "-q", "origin", "main")
        new = runtime._git("rev-parse", "origin/main").stdout.strip()
        q = load_queue()
        if not q and not runtime.stable_behind(new) and not self._dev_restart(new):
            caller, self.caller = getattr(self, "caller", None), None
            return self._update(label="上线 " + "、".join(done), caller=caller)
        q = q or {"at": time.time(), "labels": [], "wait": {}}
        q["labels"] = q["labels"] + [t for t in done if t not in q["labels"]]
        now = _busy_now()
        for p, cs in now.items():
            q["wait"].setdefault(p, {}).update(cs)
        caller, self.caller = getattr(self, "caller", None), None
        if caller:
            q["caller"] = caller              # 重启好了在最后一次发起上线的对话里说版本
        if not now:                           # 都空着：不用排，直接更新
            _save_queue(None)
            return self._update(label="上线 " + "、".join(q["labels"]), caller=q.get("caller"))
        _save_queue(q)
        return None

    def _dev_restart(self, new):
        """本机跑开发版的进程要不要重启：试用的需求已经合并（或删了）要切回 main；没在试用就看代码有没有要重启的改动。
        正在试用还没合并的需求：它跑的是那个工作目录，main 的改动等换回来时再用上（#672）。"""
        t = runtime.trying()
        if t:
            branch = t.get("branch")
            members = _trial_members(branch)
            if members:
                # 组合只在本机，查它包含的需求。网络出错时保留试用，避免误清理。
                r = _run(["git", "-C", runtime._repo(), "ls-remote", "--heads", "origin", *sorted(members)], timeout=30)
                return r.returncode == 0 and not r.stdout.strip()
            return not self._branch_open(branch)
        if not runtime._is_dev_install():     # 设成开发版、却跑着稳定版（没起来顶上的）：上线时换回开发版（#694）
            return True
        return bool(self.started) and runtime.needs_restart(self.started, new, live=True)

    def _branch_open(self, branch):
        if not branch:
            return False
        r = _run(["git", "-C", runtime._repo(), "ls-remote", "--heads", "origin", branch], timeout=30)
        return r.returncode == 0 and bool(r.stdout.strip())

    def _watch(self):
        while True:
            time.sleep(QUEUE_TICK)
            try:
                self._tick()
            except Exception:
                log.warning("排队重启出错", exc_info=True)

    def _tick(self):
        if time.time() - getattr(self, "deploy_at", 0) >= DEPLOY_TICK:
            self.deploy_at = time.time()
            try:
                self._deploy_tick()
            except Exception:
                log.warning("看服务器版本出错", exc_info=True)
        try:
            if not self._shipping():          # 后面还有在合的：全部合好才一起算生效（#1104）
                self._live_tick()
        except Exception:
            log.warning("看上线推送出错", exc_info=True)
        self._kick()                          # 平台重启前没上完的、等过重启的，接着上线
        q = load_queue()
        if not q or (self.job and self.job.get("state") == "running"):
            return
        now = _busy_now()
        left = _still(q.get("wait") or {}, now)
        if left:                              # 还有排队时在跑的那几轮没做完（有它们在，整台电脑也就不空闲）
            changed = left != q.get("wait")
            if not q.get("reminded") and time.time() - q.get("at", time.time()) > QUEUE_REMIND:
                _remind(q, self.pf)
                q["reminded"] = changed = True
            if changed:
                q["wait"] = left
                _save_queue(q)
                self._publish()
            return
        self._start("update", self._run_queue)

    # ----- 上线后盯着服务器换上新版本（#701）-----

    def _watch_deploy(self, done, caller=None):
        """合并完记下这一版，之后 _deploy_tick 看服务器有没有换上。又上线了就换成更新的那一版（包含之前的）。"""
        from . import peers
        if not peers._load("hub.json", None):
            return
        runtime._git("fetch", "-q", "origin", "main")
        sha = runtime._git("rev-parse", "origin/main").stdout.strip()
        old = load_deploy() or {}
        _save_deploy({"sha": sha, "at": time.time(), "labels": (old.get("labels") or []) + [t for t in done if t not in (old.get("labels") or [])],
                      "caller": caller or old.get("caller")})

    def _deploy_tick(self):
        d = load_deploy()
        if not d:
            return
        from . import upgrade
        try:
            have = (upgrade._hub_version() or {}).get("commit") or ""
        except Exception:
            have = ""                         # 一时连不上服务器：下次再问
        if have:
            runtime._git("fetch", "-q", "origin", "main")
            if runtime._git("merge-base", "--is-ancestor", d["sha"], have).returncode == 0:
                _save_deploy(None)            # 服务器已经是这一版或更新的
                return
        repo = _repo()
        if not d.get("rerun") and repo:       # 部署失败了：自动重跑一次
            r = _gh(repo, ["run", "list", "-c", d["sha"], "-w", "deploy.yml", "--json", "databaseId,status,conclusion", "-L", "1"])
            runs = json.loads(r.stdout or "[]") if r.returncode == 0 else []
            if runs and runs[0].get("status") == "completed" and runs[0].get("conclusion") == "failure":
                log.info("服务器部署失败，重跑一次：%s", d["sha"][:7])
                _gh(repo, ["run", "rerun", str(runs[0]["databaseId"]), "--failed"])
                d.update(rerun=True, at=time.time())   # 重跑的从现在重新计时
                _save_deploy(d)
                return
        if time.time() - d.get("at", 0) < DEPLOY_GIVEUP:
            return
        _save_deploy(None)
        text = (f"{'、'.join(d.get('labels') or [])} 已经合并，但服务器过了 {DEPLOY_GIVEUP // 60} 分钟还没换上这一版，"
                "通过服务器打开的网页还是旧的。到 GitHub 的「检查和部署」里看看最近一次部署，重跑一次。")
        c = d.get("caller") or {}
        if c.get("process") and c.get("chat"):
            runtime.post_note(c["process"], c["chat"], text)
        _tell_owner(text, c, self.pf)

    def _run_queue(self):
        q = load_queue()
        _save_queue(None)                     # 先清掉：重启之后不再来一遍
        caller = (q or {}).get("caller")
        label = "上线 " + "、".join(q["labels"]) if q else None
        trying = runtime.trying()
        runtime._git("fetch", "-q", "origin", "main")
        dev = self._dev_restart(runtime._git("rev-parse", "origin/main").stdout.strip())
        quiet = self._update(label=label, caller=caller)
        if not dev and caller and label:      # 本机跑开发版的进程没重启（set_try 那条路不会回报）：发起上线的对话还在等结果
            shas = {_tag(x): x.get("sha") for x in (load_notes() or {}).get("items") or []}
            has = lambda sha: bool(sha and self.started) and runtime._git("merge-base", "--is-ancestor", sha, self.started).returncode == 0
            inside = all(has(shas.get("#" + t.split("#")[-1])) for t in q["labels"])   # 试用的分支可能是从这次上线之后拉的，已经有了
            live = livenote.build(q["labels"], later=f"这台 Mac 正在试用 {trying.get('label')}，换回正式版本后生效" if trying and not inside else None)
            runtime.post_note(caller["process"], caller["chat"], livenote.text(live), live)
        return "这台 Mac 已更新，不用重启" if quiet else ""

    def _ship(self, line, run, done):
        """上线一次点的几个（line 是队列里的那几项）。run 在几次之间共用：heads 合进去的 PR → 它合之前的最后一次提交，failed 没合上的。
        后点的可能叠在先点的后面，要照这个对齐，或者跟着跳过。合好的编号加进 done。"""
        self._step("检查能不能合并")
        by = {x["pr"]: x for x in line}
        c = self.check(list(by))
        main = runtime._repo()

        def has(old, it):                     # 它的分支里包含 old 这次提交
            return old != it["head"] and _run(["git", "-C", main, "merge-base", "--is-ancestor", old, it["head"]], timeout=30).returncode == 0
        for it in c["items"]:
            x = by[it["pr"]]
            self._set(x, issue=it["issue"], title=it["title"], key=str(it["issue"]) if it["issue"] else f"pr{it['pr']}")
            onto, off = [m for m, h in run["heads"].items() if has(h, it)], [m for m, h in run["failed"].items() if has(h, it)]
            if off:
                it["problem"] = "叠在没合上的 " + "、".join(f"#{m}" for m in off) + " 后面"
            elif onto and not it["after"]:    # 叠在刚合进去的后面：直接和 main 比会显得有冲突，对齐时只搬自己的提交
                it["after"] = onto[-1:]
                if it["problem"] == CONFLICT:
                    it["problem"] = None
        if line[0].get("auto"):               # Agent 自己上线的（#862）：再看一遍范围，测试由 ccim ship --auto 跑过
            for it in c["items"]:
                pb = auto_scope(it["head"])["problems"]
                if pb:
                    raise RuntimeError("不能直接上线：" + "；".join(pb))
        bad = [it for it in c["items"] if it["problem"]]
        if bad:                               # 网页上线前已经问过；这里是兜底，这一次点的一个都不动
            for it in c["items"]:
                run["failed"][it["pr"]] = it["head"]
                self._set(by[it["pr"]], state="missed", why=it["problem"] or "一起上线的 " + "、".join(_tag(b) for b in bad) + " 合不了")
        found = {it["pr"] for it in c["items"]}
        for x in line:
            if x["pr"] in found:
                continue
            if x["pr"] in c["merged"]:        # 已经合进去了（上次合完平台就重启了，或者在别处合的）
                self._merged(x)
                done.append(_tag(x))
            else:
                self._set(x, state="missed", why="PR 已经关掉了")
        if bad:
            return
        # 检查时是逐个和 main 比的，前面的合进去后，后面的才可能冲突：跳过它和叠在它后面的，其余接着合
        n = len(c["items"])
        for it in c["items"][1:]:
            self._set(by[it["pr"]], state="wait")
        for i, it in enumerate(c["items"]):
            x, tag = by[it["pr"]], _tag(it)
            if not self._begin(x):            # 排着时取消了：叠在它后面的也不合
                run["failed"][it["pr"]] = it["head"]
                continue
            stuck = [m for m in it["after"] if m in run["failed"]]
            try:
                if stuck:
                    raise RuntimeError("叠在没合上的 " + "、".join(_tag(by.get(m) or {"pr": m}) for m in stuck) + " 后面")
                self._merge(it, f"{tag}{f'（{i + 1}/{n}）' if n > 1 else ''}", run["heads"], line=x)
            except Exception as e:
                log.warning("上线 %s 没合上：%s", tag, e, exc_info=not stuck)
                run["failed"][it["pr"]] = it["head"]
                self._set(x, state="missed", why=str(e))
                continue
            run["heads"][it["pr"]] = it["head"]
            self._set(x, head=it["head"])
            self._merged(x)
            done.append(tag)

    def _merged(self, x):
        """合好一个：记推送（准备上线，重启好了 _live_tick 改成已上线）。"""
        chat = x.get("chat")
        if not chat and x.get("issue"):
            try:
                chat = self._links(_repo()).get(x["issue"])
            except Exception:
                chat = None
        self._note(x["key"], state="ship", wait=True, sha=runtime._git("rev-parse", "origin/main").stdout.strip(), auto=bool(x.get("auto")),
                   issue=x.get("issue"), pr=x["pr"], title=x.get("title"), url=f"https://github.com/{_repo()}/pull/{x['pr']}", chat=chat, error=None)
        self._set(x, state="merged", chat=chat)

    def _sync(self, it, onto_from=None):
        """把分支对齐到最新的 main 并强推。onto_from：它叠在后面、刚合进去的那个分支原来的最后一次提交，只搬自己的提交（#207）。"""
        main = runtime._repo()
        wt = dict((b, x) for x, b in runtime.worktrees()[1:]).get(it["branch"])
        tmp = None
        if not wt:                            # 本机没有它的工作目录：临时开一个
            tmp = os.path.join(registry.HOME, "worktrees", f"ship-{it['pr']}")
            _run(["git", "-C", main, "worktree", "remove", "--force", tmp], timeout=60)
            r = _run(["git", "-C", main, "worktree", "add", "-q", "--detach", tmp, f"origin/{it['branch']}"], timeout=120)
            if r.returncode != 0:
                raise RuntimeError("没法取出这个分支：" + (r.stderr or "").strip()[-200:])
            wt = tmp
        try:
            _run(["git", "-C", wt, "fetch", "-q", "origin"], timeout=60)
            cmd = ["rebase", "-q", "--onto", "origin/main", onto_from] if onto_from else ["rebase", "-q", "origin/main"]
            r = _run(["git", "-C", wt, *cmd], timeout=120)
            if r.returncode != 0:
                _run(["git", "-C", wt, "rebase", "--abort"], timeout=30)
                raise RuntimeError("和别的改动有冲突，回到提这个需求的对话让 Agent 处理")
            r = _run(["git", "-C", wt, "push", "-q", "-f", "origin", f"HEAD:{it['branch']}"], timeout=120)
            if r.returncode != 0:
                raise RuntimeError("推送失败：" + (r.stderr or "").strip()[-200:])
        finally:
            if tmp:
                _run(["git", "-C", main, "worktree", "remove", "--force", tmp], timeout=60)

    def _merge(self, p, tag, heads=None, line=None):
        repo = _repo()
        stage = lambda st: self._set(line, state=st) if line else None
        wt = dict((b, x) for x, b in runtime.worktrees()[1:]).get(p["branch"])
        synced, deadline = 0, time.time() + 900
        base = next((heads[m] for m in p.get("after") or [] if m in (heads or {})), None)
        if base:                              # 叠在刚合进去的那个后面：只把自己的提交搬到最新的 main 上
            self._step(f"{tag} 对齐到最新代码")
            stage("sync")
            self._sync(p, onto_from=base)
            synced = 1
            time.sleep(15)
        self._step(f"{tag} 等检查通过")
        stage("test")
        while True:                           # 前一个合进去后，后面的会落后：每次现问
            r = _gh(repo, ["pr", "view", str(p["pr"]), "--json", "state,statusCheckRollup,mergeStateStatus"])
            info = json.loads(r.stdout or "{}") if r.returncode == 0 else {}
            if info.get("state") == "MERGED":
                break
            ms, st = info.get("mergeStateStatus"), _checks(info.get("statusCheckRollup"))
            if ms in ("BEHIND", "DIRTY") or (st == "fail" and not synced):
                if synced >= 2:
                    raise RuntimeError("和别的改动有冲突，回到提这个需求的对话让 Agent 处理" if ms == "DIRTY"
                                       else "落后于最新代码，没法自动同步")
                self._step(f"{tag} 同步最新代码")
                stage("sync")
                self._sync(p)
                synced += 1
                self._step(f"{tag} 等检查通过")
                stage("test")
                time.sleep(15)
                continue
            if st == "fail":
                raise RuntimeError("检查没通过，回到提这个需求的对话让 Agent 看看")
            if st == "ok" and ms not in ("UNKNOWN", None):
                self._step(f"{tag} 合并")
                stage("merge")
                r = _gh(repo, ["pr", "merge", str(p["pr"]), "--squash", "--delete-branch"], timeout=120)
                if r.returncode == 0 or "already merged" in (r.stderr or ""):
                    break
                if "not up to date" not in (r.stderr or "") and "behind" not in (r.stderr or "").lower() \
                        and "not mergeable" not in (r.stderr or ""):
                    raise RuntimeError("合并失败：" + (r.stderr or r.stdout).strip()[-200:])
            if time.time() > deadline:
                raise RuntimeError("检查 15 分钟还没跑完")
            time.sleep(10)
        main = runtime._repo()
        _run(["git", "-C", main, "fetch", "-q", "--prune", "origin"], timeout=60)   # 顺带清掉远端已经没有的分支记录（#927）
        _run(["git", "-C", main, "pull", "-q", "--ff-only"], timeout=120)
        trying = runtime.trying()
        if wt and not (trying and trying.get("branch") == p["branch"]):   # 正在试用它的：工作目录还在用，更新时切回 main 后再清
            _run(["git", "-C", main, "worktree", "remove", wt], timeout=60)
            _run(["git", "-C", main, "branch", "-D", p["branch"]], timeout=30)

    def _update(self, label=None, caller=None):
        """拉最新代码；有要重启的改动才打稳定版、重启（#228）。什么都没重启返回 True。"""
        main = runtime._repo()
        self._step("更新这台 Mac")
        _run(["git", "-C", main, "pull", "-q", "--ff-only"], timeout=120)
        new = runtime._git("rev-parse", "HEAD").stdout.strip()
        trying = runtime.trying()
        promote = runtime.stable_behind(new)
        if promote:
            runtime.start_promote()           # 独立进程：装新版本、等各项目手头的活做完再重启
        if not self._dev_restart(new):
            return not promote
        if trying:                            # 切回 main 后，试用的工作目录（已合并的）可以清掉
            merged = trying.get("branch")
            # 直接问远端这个分支还在不在（#927）：本地记着的远端分支不会自己消失，照它看永远清不掉。问不到（断网）就当还在，不清
            r = _run(["git", "-C", main, "ls-remote", "--heads", "origin", merged], timeout=30)
            if r.returncode == 0 and not r.stdout.strip():   # 分支已经合并删掉了：等平台重启好（不再用这个目录）再清，平台重启也不影响
                from . import daemon
                subprocess.Popen(daemon.detach(["sh", "-c", 'sleep 300; git -C "$1" worktree remove "$2" && git -C "$1" branch -D "$3"', "sh",
                                  main, trying["src"], merged]), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True, cwd="/")
        self.hold = time.time() + RESTART_HOLD   # 平台自己也要重启：这时再点的上线先排着，起来后接着做（#1104）
        runtime.set_try("main", caller=caller, label=label)   # 本机跑开发版的进程（网页平台也是）用上最新代码；平台会重启，网页断开一会儿
        return False

    # 平台重启后还能看到上一次上线的结果
    def _job_file(self):
        return os.path.join(runtime._stable(), "dev-job.json")

    def _save_job(self, job):
        try:
            os.makedirs(runtime._stable(), exist_ok=True)
            with open(self._job_file(), "w", encoding="utf-8") as f:
                json.dump(dict(job, state="done" if job.get("state") == "running" else job.get("state")), f, ensure_ascii=False)
        except OSError:
            pass

    def _load_job(self):
        try:
            with open(self._job_file(), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None


_SUMMARY_SKIP = ("验证", "测试", "超出需求", "替你拍板", "截图")
_SUMMARY_FIRST = ("你要的", "改了什么")


def pr_summary(body, n=4, width=90):
    """PR 说明里的要点（#1095，桌面组件的需求卡片）：「你要的」「改了什么」下面勾上的条目；没有这两节就取别的节里的条目。
    验证、测试、超出需求、替你拍板这几节不算，没勾的、写「无」的、缩进的子条目不算。每条过长截断，最多 n 条。"""
    first, rest, sec = [], [], ""
    for line in (body or "").splitlines():
        s = line.strip()
        if s.startswith("#"):
            sec = s.lstrip("#").strip()
            continue
        m = re.match(r"[-*]\s+(\[([ xX])\]\s+)?(.*)$", s)
        if not m or line[:1] in (" ", "\t") or m.group(2) == " " or any(k in sec for k in _SUMMARY_SKIP):
            continue
        t = re.sub(r"\*\*(.+?)\*\*", r"\1", m.group(3)).strip()
        if t and t.rstrip("。.") != "无":
            (first if any(k in sec for k in _SUMMARY_FIRST) else rest).append(t)
    return [t if len(t) <= width else t[:width].rstrip() + "…" for t in (first or rest)[:n]]
