"""稳定版、开发版，安全重启，验收后升级。

- 开发版：ccim 代码目录（git 仓库）的 .venv，改了代码马上生效。只给 ccim 自己的测试机器人用。
- 稳定版：~/.ccim/stable/<版本>/，用 `ccim promote` 从某次提交装出来的独立环境，日常项目都跑它。
  ~/.ccim/stable/channel.json 记着 current（当前稳定版）、previous（上一个）、dev_python（开发版的 python）。
- 重启之前的等待和交接在 drain.py。
- 每个项目跑哪个：登记表里的 runtime（dev / stable，不写就是有稳定版用稳定版）；stable_version 可以钉在某个版本上。

安全重启（`ccim restart --safe`、飞书里的 /restart）：由独立进程执行，所以重启的是自己也不怕；
新版本 60 秒内没连上，就改用稳定版启动，保证还能从飞书联系上；结果都发飞书告诉主人。
这个独立进程优先用稳定版跑，新代码坏了也不影响它。
"""
import json, os, re, shutil, subprocess, sys, time

from . import drain, registry

def _stable():
    return os.path.join(registry.HOME, "stable")


def _channel_file():
    return os.path.join(_stable(), "channel.json")


def _rm(p):
    """只删稳定版目录里的东西。"""
    root = os.path.realpath(_stable())
    real = os.path.realpath(p)
    if not real.startswith(root + os.sep) or real == root:
        raise RuntimeError(f"拒绝删除 {p}")
    shutil.rmtree(real, ignore_errors=True)
SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # 开发版时就是代码目录


def _channel():
    try:
        with open(_channel_file(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_channel(**changes):
    import fcntl
    os.makedirs(_stable(), exist_ok=True)
    with open(os.path.join(_stable(), ".channel.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)      # 升级稳定版和切换试用会同时改：整个读改写都在锁里
        c = _channel()
        c.update(changes)
        with open(_channel_file() + ".tmp", "w", encoding="utf-8") as f:
            json.dump(c, f, ensure_ascii=False, indent=1)
        os.replace(_channel_file() + ".tmp", _channel_file())


def _is_dev_install():
    return os.path.exists(os.path.join(SRC, ".git"))       # 工作目录（git worktree）里的 .git 是文件


def code_dir():
    """ccim 的代码目录（git 仓库）。开发版就是自己；跑的是稳定版（比如开发版没起来、先用稳定版顶上）时，
    用 channel.json 记的 dev_src，没记的从 dev_python（<代码目录>/.venv/bin/python）推（#694）。这台电脑没有就是 None。"""
    if _is_dev_install():
        return SRC
    c = _channel()
    py = c.get("dev_python")
    for d in (c.get("dev_src"), os.path.dirname(os.path.dirname(os.path.dirname(py))) if py else None):
        if d and os.path.exists(os.path.join(d, ".git")) and os.path.isdir(os.path.join(d, "ccim")):
            return d
    return None


def _in_stable(python):
    return _env(python).startswith(os.path.realpath(_stable()) + os.sep)


def dev_python():
    # 稳定版的 Python 带着 PYTHONPATH 导入了代码目录里的代码时，_is_dev_install 也是真，但它不是开发版（#111）
    if _is_dev_install() and not _in_stable(sys.executable):
        return sys.executable
    p = _channel().get("dev_python")
    return p if p and os.path.exists(p) else None


def stable_python(version=None):
    v = version or _channel().get("current")
    p = os.path.join(_stable(), v, "bin", "python") if v else None
    return p if p and os.path.exists(p) else None


def which(path, entry=None, force=None):
    """这个项目该用哪个：返回 (python, 说明)。"""
    entry = entry if entry is not None else (registry.get(path) or {})
    rt = force or entry.get("runtime") or ("stable" if stable_python() else "dev")
    if rt == "stable":
        v = entry.get("stable_version") or _channel().get("current")
        p = stable_python(v)
        need = {"weixin": "weixin_hub.py", "platform": "platform.py"}.get(entry.get("kind"))   # 老稳定版没有的进程跑开发版
        if p and (not need or _has(p, need)):
            return p, f"稳定版 {v}"
    p = dev_python() or sys.executable
    return p, "开发版"


def _has(python, module):
    import glob
    return bool(glob.glob(os.path.join(os.path.dirname(os.path.dirname(python)), "lib", "python*", "site-packages", "ccim",
                                       module)))


def _env(python):
    """python 属于哪个环境（目录）。venv 里的 python 是指向系统 python 的软链，不能直接 realpath 比较。"""
    return os.path.realpath(os.path.dirname(python))


DESCRIBE_TTL = 10
_described = {}                               # python → Lazy：开发版要问 git，网页每次刷新都要列一遍
describe_changed = None                       # 平台启动时给：后台重查出来和上次不一样时叫一声（#805）


def describe(python, lazy=False):
    """正在运行的那个 python 是哪个版本，给 ccim show、list 用。
    lazy：只是在网页上显示（整体状态里 Agent 的渠道）：过期了不等 git，先用上次的，后台再问（#805）。"""
    if not python:
        return ""
    hit = _described.get(python)
    if hit is None:
        from .lazy import Lazy
        hit = _described.setdefault(python, Lazy(lambda: _describe(python), DESCRIBE_TTL,
                                                 changed=lambda: describe_changed and describe_changed()))
    return hit.get(wait=not lazy)


def _describe(python):
    real = _env(python)
    if _in_stable(python):
        return "稳定版 " + os.path.relpath(real, os.path.realpath(_stable())).split(os.sep)[0]
    t = trying()
    if t:                                     # 试用中：开发的人看，写需求编号
        return f"开发版（在试 {t['label']}）"
    v = code_version(_repo())
    return f"开发版 {v}" if v else "开发版"


def code_version(src):
    """代码目录的版本号：pyproject 里的版本 + 提交，和稳定版的写法一样（0.19.0-6f11bf9）。"""
    try:
        with open(os.path.join(src, "pyproject.toml"), encoding="utf-8") as f:
            ver = re.search(r'^version\s*=\s*"([^"]+)"', f.read(), re.M).group(1)
    except (OSError, AttributeError):
        return ""
    r = _run(["git", "-C", src, "rev-parse", "--short=7", "HEAD"], timeout=10)
    return f"{ver}-{r.stdout.strip()}" if r.returncode == 0 and r.stdout.strip() else ver


# ---------- 验收时试某个需求（#42） ----------
# 每个需求在自己的工作目录（git worktree）里开发，主目录不切分支。`ccim try 编号` 把跑开发版的进程切到那个工作目录上：
# 启动时把它放在 PYTHONPATH 最前面，导入的就是那里的代码（开发环境还是主目录的 .venv，依赖一样）。

def trying():
    """正在试的需求：{label, src, branch}，没有返回 None。"""
    t = _channel().get("try")
    return t if t and os.path.isdir(t.get("src") or "") else None


def launch_env(python):
    """启动这个 python 时额外的环境变量：开发版且正在试某个需求时指向那个工作目录。"""
    t = trying()
    if not t or not python or _in_stable(python):
        return {}
    return {"PYTHONPATH": t["src"]}


def worktrees():
    """[(目录, 分支)]"""
    r = _git("worktree", "list", "--porcelain")
    out, cur = [], {}
    for line in r.stdout.splitlines() + [""]:
        if not line.strip():
            if cur.get("worktree"):
                out.append((cur["worktree"], cur.get("branch", "").replace("refs/heads/", "")))
            cur = {}
            continue
        k, _, v = line.partition(" ")
        cur[k] = v
    return out


def find_worktree(what):
    """按需求编号、分支名或目录找工作目录。"""
    what = str(what).lstrip("#")
    for path, branch in worktrees()[1:]:      # 第一个是主目录
        if (what.isdigit() and re.match(rf"issue-{what}(-|$)", branch)) or branch == what or \
                os.path.realpath(path) == os.path.realpath(os.path.expanduser(what)):
            return path, branch
    return None


def dev_projects():
    """跑开发版的项目（试需求时要一起切换的）。"""
    return [p for p, e in registry.all_projects().items() if which(p, e)[1] == "开发版"]


def set_try(what, caller=None, label=None, steps=None, labels=(), now=False):
    """what 为 main / None 就切回主目录。返回 [说明]。真正切换在停掉网页平台之后做（_steps），等着的时候还是原来那一版（#1170）。
    caller：{process, chat}，由平台代为执行时（ccim ship，#282）发起的对话；label：重启后说明里的说法；
    steps、labels、now：见 drain.ask。跑稳定版的平台（开发版没起来顶上的）也能调用，按 code_dir 找代码目录（#694）。"""
    if not code_dir():
        raise SystemExit("要在 ccim 的代码目录（开发版）里运行。")
    text, nokeep = label, False
    if what in (None, "", "main"):
        t, label = None, "main"
    else:
        hit = find_worktree(what)
        if not hit:
            raise SystemExit(f"找不到 {what} 的工作目录。先让 Agent 建好（git worktree add …），或者写分支名、目录。")
        path, branch = hit
        m = re.match(r"issue-(\d+)", branch)
        label = f"#{m.group(1)}" if m else branch
        t = {"label": label, "src": path, "branch": branch}
        nokeep = not os.path.exists(os.path.join(path, "ccim", "keeper.py"))
    steps = dict(steps or {}, **{"try": t})
    # 一律交给独立进程重启（#70）：在平台里的 Agent 执行这条命令时，停平台会连带结束这条命令，在这里重启就没人再把它启动了
    from . import daemon
    paths = [p for p in dev_projects() if daemon.running(p)]
    if not paths:                             # 没有要重启的：现在就换
        from .launcher import Failed, step
        try:
            for x in _steps(steps):
                step(x)
        except (Failed, RuntimeError, OSError) as e:
            raise SystemExit(f"没切成：{e}")
        return label, ["现在没有跑开发版的项目，下次启动时生效。"]
    inner = bool(os.environ.get("CCIM_PROCESS"))
    if inner and not caller and os.environ.get("CCIM_CHAT"):
        caller = {"process": os.environ["CCIM_PROCESS"], "chat": os.environ["CCIM_CHAT"]}
    paths.sort(key=lambda p: (registry.get(p) or {}).get("kind") != "platform")
    asks = []                                 # 网页每次现读代码目录，所以代码由网页平台（第一个）换；别的机器人等它真的换好再重启，自己不换
    for p in paths:
        first = {"path": paths[0], "id": asks[0][1]["id"]} if asks else None
        asks.append((p, schedule_restart(
            p, delay=15 if inner else 0, notify=False, steps=None if first else steps, labels=() if first else labels, caller=caller, now=now,
            label=text or (f"切到 {label}" if label != "main" else "切回正式版本"), paths=paths, after=first, nokeep=nokeep)))
    names = "、".join(proc_label(p) for p in paths)
    if inner:                                 # 在 ccim 里调用：留时间把回复发出去
        return label, [f"{names} 等手头的对话都做完就重启，" + ("这一轮先收尾，" if caller else "") +
                       "重启好了在这里说一声；新版本起不来会用稳定版顶上。"]
    out = []                                  # 在终端里调用：等它们都重新连上再告诉结果
    for p, a in asks:
        st = follow(p, a["id"])
        out.append(st["msg"] if st else f"{proc_label(p)}还在等手头的对话做完，做完自动重启。")
    return label, out


def proc_label(path):
    """给人看的进程名（#140）：网页平台、飞书机器人「名字」、微信「名字」。"""
    from .channels import NAMES
    e = registry.get(path) or {}
    name = e.get("bot_name") or os.path.basename(path)
    if e.get("kind") == "platform":
        return "网页平台"
    if e.get("kind") == "weixin":
        return "微信" if name == "微信" else f"微信「{name}」"
    return f"{NAMES.get(e.get('channel'), '飞书')}机器人「{name}」"


def inside(path):
    """这条命令是不是在 path 这个 ccim 进程里面跑的（比如平台里的 Agent 执行的）。"""
    return os.environ.get("CCIM_PROCESS") == os.path.realpath(path)


# ---------- 安全重启 ----------

WAIT_IDLE = 180                               # 旧版本发起的重启：最多等手头的对话做完这么久（#136）


def _runner():
    """重启交给哪个 python 做：优先用稳定版，新代码坏了也不影响它；稳定版还没有新的等法（#1170）就用现在跑着的这份代码。
    返回 (python, 环境变量)。"""
    py = stable_python()
    if py and _has(py, "drain.py"):
        return py, {}
    return sys.executable, ({"PYTHONPATH": SRC} if _is_dev_install() else {})


def spawn_waiter(path):
    """另起一个脱离当前进程的进程去等、去重启，立即返回。已经有一个在等的，它自己会退出。"""
    py, extra = _runner()
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONPATH", "CCIM_PROCESS", "CCIM_CHAT")}   # 在试用某个需求的进程里调用时带着那个工作目录；要试哪个由 launch_env 决定（#111）
    from . import daemon
    with open(os.path.join(registry.pdir(path), "restart.log"), "ab") as log:
        subprocess.Popen(daemon.detach([py, "-P", "-m", "ccim.cli", "safe-restart-run", path, "--asked"]), stdin=subprocess.DEVNULL,
                         stdout=log, stderr=log, start_new_session=True, cwd="/", env=dict(env, **extra))


def schedule_restart(path, delay=15, target=None, notify=True, **kw):
    """要重启 path：记下来，由独立进程等到能停再做，立即返回请求（drain.ask，别的参数也见那里）。target：dev / stable / None（按项目设置）。
    notify=False：不在飞书、微信里通知结果。等着的时候又来一次，合到同一次里。"""
    if target and not kw.get("nokeep"):
        kw["nokeep"] = not _can_keep(which(path, None, target)[0])
    a = drain.ask(path, delay=delay, target=target, notify=notify, **kw)
    if not drain.owned(path):
        spawn_waiter(path)
    return a


def follow(path, aid):
    """在终端里等这次重启做完，等的对话变了就说一声。按 Ctrl+C 不等了（后台接着等），返回 None。"""
    def tell(rows):
        if rows:
            names = "、".join(f"「{r.get('title') or '没有标题的对话'}」" for r in rows[:5])
            print(f"{proc_label(path)}在等 {len(rows)} 个对话做完：{names}。不等了马上重启：ccim restart --now {os.path.basename(path)}", flush=True)
    try:
        return drain.result(path, aid, tell=tell)
    except KeyboardInterrupt:
        return None


def safe_restart(path, delay=0, target=None, notify=True, asked=False):
    """在独立进程里执行：等到没有会被打断的对话，再停、换代码、起（#1170）。返回结果（drain.finish），没轮到它做的返回 None。
    asked：请求已经记好了（schedule_restart）；不是的由这里记，旧版本的 ccim 发起的也走这里，发起的对话、说法在环境变量里。"""
    from . import agents, channels, daemon, launcher, upgrade    # noqa: F401  等的时间可能很长，中途代码目录会换：要用的先都导入
    aid = None
    if not asked:
        me, chat = os.environ.get("CCIM_PROCESS"), os.environ.get("CCIM_CHAT")
        try:
            paths = json.loads(os.environ.get("CCIM_RESTART_PATHS") or "[]") or None
        except ValueError:
            paths = None
        # 被重启的是旧版本、又是旧版本发起的：代码目录已经换过了，等久了就是新网页配旧后台，照旧最多等一会儿
        old = not drain.answers(path) and "CCIM_RESTART_PATHS" in os.environ
        aid = drain.ask(path, delay=delay, target=target, notify=notify, label=os.environ.get("CCIM_RESTART_LABEL"), paths=paths,
                        caller={"process": me, "chat": chat} if me and chat else None, limit=WAIT_IDLE if old else None)["id"]
    return restart_here(path, aid)


def restart_here(path, aid=None):
    """由当前这个进程等到能停、再重启。aid：要哪一次的结果；这边先做完的可能是前一个留下的，它自己的由别的进程接着做。"""
    r = drain.run(path, lambda d: _finish(path, d), prepare=lambda a: _plan(path, a))
    return drain.result(path, aid) if aid else r


# ----- 停掉之后怎么做：停之前就写好，交给启动器（launcher.py）-----

def _target_commit(want):
    """要换成的那次提交在本地有没有，没有就去取；取不到抛错，不能拿上次取到的凑数。"""
    main = _repo()
    has = lambda: _run(["git", "-C", main, "cat-file", "-e", f"{want}^{{commit}}"]).returncode == 0
    if not has():
        _run(["git", "-C", main, "fetch", "-q", "origin", "main"], timeout=20)
        if not has():
            raise RuntimeError(f"取不到要换上的代码（{want[:7]}），可能是断网了")
    return want


def _channel_step(t):
    return {"json": _channel_file(), "lock": os.path.join(_stable(), ".channel.lock"), "set": {"try": t}}


def _steps(steps):
    """换代码的几步（启动器照着做，重复做没关系）。一律写明是主目录：试用时正在跑的是另一个工作目录。"""
    out = []
    if steps.get("pull"):
        main = _repo()
        out.append({"cmd": ["git", "-C", main, "merge", "-q", "--ff-only", _target_commit(steps["pull"])], "cwd": main})
    if "try" in steps:
        os.makedirs(_stable(), exist_ok=True)
        out.append(_channel_step(steps["try"]))
    if steps.get("upgrade"):
        from . import upgrade
        out.append(upgrade.command())
    return out


def _keep_code(path):
    """留一份现在这份代码（只要 .py），给起旧版本之前收拾用：到那时代码目录可能正是换坏了的那版。"""
    import shutil
    dest = os.path.join(registry.pdir(path), "prep")
    shutil.copytree(os.path.join(SRC, "ccim"), os.path.join(dest, "ccim"), dirs_exist_ok=True,
                    ignore=lambda d, names: [n for n in names if not (n.endswith(".py") or n == "channels")])
    return dest


def _plan(path, a):
    """停掉之后：先换代码，再依次试该起的、稳定版、停之前那一版（代码也换回去）。停之前写好，做的时候不用再算。"""
    from . import daemon
    steps, entry, st, r = a.get("steps") or {}, registry.get(path), registry.read_state(path), daemon.running(path)
    always = daemon.is_always(path) or not r and not a.get("fg")
    mode, was = "always" if always else "bg", _channel().get("try")
    now = (drain._read(os.path.join(registry.pdir(path), "launch.json")) or {}).get("run") if daemon.launching(path) else None
    t = steps["try"] if "try" in steps else was

    def run(py, src, **more):
        x = dict(daemon.recipe(path, entry["channel"], mode, py, src), **more)
        # 换上的是不认识托管会话、交接记录的旧版本：起它之前先替它收拾好（prepare_old）
        lacks = [m for m in ("keeper.py", "drain.py") if not (_has(py, m) if _in_stable(py) else os.path.exists(os.path.join(src or code_dir() or SRC, "ccim", m)))]
        if lacks:
            x["pre"] = [{"cmd": [daemon.launcher()[0], "-P", "-S", "-c", "import sys; from ccim import runtime; runtime.prepare_old(sys.argv[1], sys.argv[2:])",
                                 path, *lacks], "env": {"PYTHONPATH": _keep_code(path)}}]
        return x
    py, desc = which(path, entry, a.get("target"))
    runs = [run(py, (t or {}).get("src") or "" if desc == "开发版" else "")]
    spare, safe = stable_python(a.get("old")) or stable_python(), None
    if spare and _run([spare, "-P", "-c", "import ccim.cli"], timeout=20).returncode == 0:
        safe = run(spare, "")                 # 换好以后，平时起不来也换它
        runs.append(safe)
    undo = []
    if steps.get("pull"):
        main = _repo()
        head = _run(["git", "-C", main, "rev-parse", "HEAD"]).stdout.strip()
        undo.append({"cmd": ["git", "-C", main, "reset", "-q", "--keep", head], "cwd": main, "want": head})
    if "try" in steps:
        undo.append(_channel_step(was))
    if now or st.get("python") and os.path.exists(st["python"]):
        old = now["argv"][0] if now else st["python"]
        src = (now["env"].get("PYTHONPATH") or "") if now else (was or {}).get("src") or "" if not _in_stable(old) else ""
        runs.append(run(old, src, undo=undo))
    plan, boss = {"steps": _steps(steps), "runs": runs, "spare": safe}, bool(daemon.launching(path))
    if not boss:                              # 现在跑着的还不归启动器管（旧版本、终端前台的），或者没在跑：先写好再停
        daemon.ready(path, {k: runs[-1][k] for k in ("argv", "env", "desc")})
    return {"plan": plan, "always": always, "boss": boss}


def note_callers(path):
    """刚起来：这次重启是哪些对话发起的，记进状态，结果出来了在那里说（after_restart_note）。"""
    d = drain.doing(path) or {}
    reps = [{"chat": c["chat"], "since": registry.now(), "paths": d.get("paths") or [path], "label": c.get("label") or d.get("label") or "重启", "id": d["id"]}
            for c in d.get("callers") or [] if c["process"] == os.path.realpath(path)]
    if reps:
        registry.write_state(path, restart_report=reps[-1], restart_reports=reps)


def note_cut(path, chats):
    """真的停了才记：被打断的对话，起来后接着做。上次打断的还没接着做完的也在里面。微信主动发的消息可能被丢，不接着做。"""
    if (registry.get(path) or {}).get("kind") == "weixin" or not chats:
        return
    left = (registry.read_state(path).get("restart_cut") or {}).get("chats") or []
    registry.write_state(path, restart_cut={"at": registry.now(), "chats": list(dict.fromkeys(left + list(chats)))})


def note_busy(path):
    """上一个进程因为重启停掉时，没做完的那几轮还记着 busy（session 退出时不清）：记成被打断的，起来后接着做。
    留给托管进程的（kept）新平台会接回来，不算。"""
    if (drain.doing(path) or {}).get("pid") and (registry.get(path) or {}).get("kind") != "weixin":
        note_cut(path, [cid for cid, c in drain._flat(path) if c.get("busy") and not c.get("kept")])


def prepare_old(path, lacks):
    """要起的是旧版本：它不认识的，改成它认识的。启动器在起它之前叫，只能用标准库。"""
    note_callers(path)
    note_busy(path)
    if "keeper.py" in lacks:
        _hand_back(path)
    if "drain.py" in lacks:
        _held_to_old(path)


RESULT_WAIT = 600                             # 停掉之后最多等启动器这么久给结果：几种跑法都试一遍也够


def _finish(path, d):
    """认领了：请它退出，停掉之后的事启动器会做，等结果，说给人听。返回 {ok, online, back, msg}。中途没了也不影响重启，只是没人说结果。"""
    from . import daemon
    entry, name, pid = registry.get(path), proc_label(path), d.get("pid")
    if pid and not d.get("stuck"):
        rows = [] if drain.answers(path) else [r["chat"] for r in drain.state_rows(path, d)]     # 旧版本不会自己记
        if not daemon.halt(path, pid):
            msg = f"{name}停不下来（进程 {pid} 还在），这次没有换版。确认它手头没有要紧的事，可以运行 ccim restart --kill {entry.get('bot_name') or path} 结束它，再用原来的版本起来。"
            res = dict(ok=False, online=True, back=False, msg=msg)
            with drain._locked(path):
                if (drain.doing(path) or {}).get("id") == d["id"]:
                    drain.finish(path, d, **res)
                    run = (drain._read(os.path.join(registry.pdir(path), "launch.json")) or {}).get("run")
                    if d.get("boss") and run:     # 启动器还守着：改成不换版，它退了就用原来的起来
                        drain._write(drain._f(path, drain.DOING), dict(d, stuck=True, plan={"steps": [], "runs": [run]}))
                    else:
                        drain._drop(drain._f(path, drain.DOING))
            _tell(path, entry, msg, True)
            return res
        note_cut(path, rows)
    mine = lambda: (drain.doing(path) or {}).get("id") == d["id"]
    end, gone, tries = time.monotonic() + RESULT_WAIT, time.monotonic() - (0 if d.get("boss") else 99), 0
    while mine() and time.monotonic() < end:
        if daemon.launching(path):
            gone = time.monotonic()
        # 还没有启动器（没在跑的、旧版本的、终端前台的），或者它中途没了：起一个，它看到这一次会接着做。常驻的系统 30 秒后会拉，先等它
        elif time.monotonic() - gone > (45 if d.get("always") else 3) and tries < 3:
            tries += 1
            try:
                (daemon.start_always if d.get("always") else daemon.start_background)(path, entry["channel"], ready=True)
            except (SystemExit, OSError) as e:    # 起来没有以启动器写的结果为准
                print(str(e), flush=True)
            gone = time.monotonic()
        time.sleep(0.3)
    r = drain.last(path) or {}
    if r.get("id") != d["id"]:
        r = dict(ok=False, online=bool(daemon.running(path)), back=False, err="一直没有结果")
    msg = drain.words(path, r)
    try:
        if r["back"] and d.get("old"):        # 升级稳定版：新的起不来，这个项目钉回上一个
            registry.update(path, stable_version=d["old"])
        registry.write_state(path, fallback=True if r["back"] and not d.get("old") else None)
    except OSError:
        pass
    _tell(path, entry, msg, d.get("notify") and entry.get("kind") != "platform" or not r["ok"])     # 网页平台没换成、没起来才在飞书说
    if r["ok"]:
        _after_swap(d.get("steps") or {})
        for c in d.get("callers") or []:      # 在别的进程里发起的：它没重启，在这里说一声（几个一起重启的只说一次）
            if not d.get("after") and c["process"] not in [os.path.realpath(p) for p in d.get("paths") or [path]]:
                post_note(c["process"], c["chat"], (f"已{c['label']}。" if c.get("label") else "") + msg)
    return dict(ok=r["ok"], online=r["online"], back=r["back"], msg=msg)


def kill(path):
    """结束一个停不下来的（ccim restart --kill）：核实过是它才动手，再用原来的版本起来。返回说给人听的结果。"""
    import signal, uuid
    from . import daemon
    r, entry, name = daemon.running(path), registry.get(path), proc_label(path)
    if not r or not daemon._is_mine(r[0], path):
        raise SystemExit(f"{name}没在运行，不用结束。启动它：ccim start --always {entry.get('bot_name') or path}")
    drain.cancel(path)
    if daemon.launching(path):                # 由启动器结束它的子进程，再起来
        with drain._locked(path):
            run = (drain._read(os.path.join(registry.pdir(path), "launch.json")) or {}).get("run")
            d = drain.doing(path) or {"id": uuid.uuid4().hex[:10], "plan": {"steps": [], "runs": [run]}}
            drain._write(drain._f(path, drain.DOING), dict(d, pid=r[0], kill=True))
        return drain.result(path, d["id"], RESULT_WAIT) or {"ok": False, "msg": f"{name}一直没有结果，日志：{daemon.log_path(path)}"}
    always = daemon.is_always(path)
    os.kill(r[0], signal.SIGKILL)
    daemon._gone(lambda: daemon._is_mine(r[0], path), 10)
    pid = (daemon.start_always if always else daemon.start_background)(path, entry["channel"])
    return {"ok": True, "msg": f"{name}已重新起来（进程 {pid}）。"}


def use_stable(path, ver):
    """以后用这个稳定版跑（ccim start --use）：先确认它在、能导入，再改设置。"""
    py = stable_python(ver)
    if not py:
        have = sorted(d for d in os.listdir(_stable()) if stable_python(d)) if os.path.isdir(_stable()) else []
        raise SystemExit(f"没有稳定版 {ver}。这台电脑上有：{'、'.join(have) or '无'}。")
    r = _run([py, "-P", "-c", "import ccim.cli"], timeout=60)
    if r.returncode != 0:
        raise SystemExit(f"稳定版 {ver} 用不了：{(r.stderr.strip().splitlines() or ['导入失败'])[-1]}")
    registry.update(path, runtime="stable", stable_version=ver)


def _after_swap(steps):
    """换回 main 之后，试用过的工作目录（已经合并的）可以清掉：等别的进程也换好了再清，重启也不影响。"""
    d = steps.get("drop")
    if not d or any((a.get("steps") or {}).get("drop") for a in drain.pending().values()):   # 还有进程跑着它，由最后换的那个清
        return
    main = _repo()
    # 直接问远端这个分支还在不在（#927）：本地记着的远端分支不会自己消失，照它看永远清不掉。问不到（断网）就当还在，不清
    r = _run(["git", "-C", main, "ls-remote", "--heads", "origin", d["branch"]], timeout=30)
    if r.returncode == 0 and not r.stdout.strip():
        from . import daemon
        subprocess.Popen(daemon.detach(["sh", "-c", 'sleep 300; git -C "$1" worktree remove "$2" && git -C "$1" branch -D "$3"', "sh",
                                        main, d["src"], d["branch"]]), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True, cwd="/")


def _tell(path, entry, text, notify):
    print(text, flush=True)
    if not notify or not entry:
        return
    if entry.get("kind") == "platform":       # 网页这时可能打不开：找一个认了主人的飞书机器人说
        from . import devpanel
        try:
            devpanel._tell_owner(text)
        except Exception as e:
            print(f"（没能在飞书里通知：{e}）", flush=True)
        return
    if not entry.get("owner_open_id"):
        return
    import asyncio
    from .channels import NAMES, send_once
    try:
        asyncio.run(send_once(path, entry, text))
    except BaseException as e:                # get_secret 失败是 SystemExit
        print(f"（没能在{NAMES.get(entry.get('channel'), '飞书')}里通知：{e}）", flush=True)


# ---------- 验收后升级 ----------

def _git(*args):
    return _run(["git", "-C", code_dir() or SRC, *args], timeout=60)


TIMEOUT_RC = -999                             # _run 超时时的返回码
INSTALL_TIMEOUT = 600
LOOSE = [False]                               # 这次装的时候依赖没能沿用原来的版本，按最新的装了


def _run(cmd, env=None, timeout=60):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, TIMEOUT_RC, "", "")
    except FileNotFoundError:                 # 服务器上常常没装 git（#522）
        return subprocess.CompletedProcess(cmd, 127, "", f"找不到 {cmd[0]}")


def _pins():
    """当前稳定版装的各依赖版本，写成 uv 的约束文件，返回路径；没有就 None。"""
    py = stable_python()
    if not py:
        return None
    r = _run(["uv", "pip", "freeze", "--python", py], timeout=60)
    lines = [l for l in r.stdout.splitlines() if "==" in l and not l.lower().startswith("ccim")]
    if r.returncode != 0 or not lines:
        return None
    import tempfile
    fd, path = tempfile.mkstemp(prefix="ccim-pins-", suffix=".txt")
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines) + "\n")
    return path


def _repo():
    """主目录：在试某个需求时代码在它的工作目录里，从那里装也一律装主仓库里的提交。"""
    r = _git("rev-parse", "--path-format=absolute", "--git-common-dir")
    d = r.stdout.strip()
    return os.path.dirname(d) if r.returncode == 0 and d.endswith("/.git") else (code_dir() or SRC)


def build_stable():
    """把代码目录当前的提交装成一个稳定版，返回版本名。"""
    if not _is_dev_install():
        raise SystemExit("要在 ccim 的代码目录（开发版）里运行。")
    # 一律按最新的 main 装（#42）：主目录可能正停在别的分支上，或者有别人没提交的改动
    if _git("fetch", "-q", "origin", "main").returncode == TIMEOUT_RC:
        print("取最新的 main 超时了，用本地已有的。", flush=True)
    ref = "origin/main" if _git("rev-parse", "--verify", "-q", "origin/main").returncode == 0 else "main"
    sha = _git("rev-parse", ref).stdout.strip()
    _git("branch", "-f", "ccim-promote", sha)   # uv 从本地仓库取代码时只认分支上的提交，origin/main 不在任何本地分支上
    import tomllib                            # 版本号读那次提交里的 pyproject
    ver = tomllib.loads(_git("show", f"{sha}:pyproject.toml").stdout)["project"]["version"]
    label = f"{ver}-{sha[:7]}"
    dest = os.path.join(_stable(), label)
    if not stable_python(label):
        _rm(dest)
        env = dict(os.environ)
        env.pop("PYTHONDONTWRITEBYTECODE", None)
        r = _run(["uv", "venv", "-q", "--python", sys.executable, dest], env, 120)
        if r.returncode == 0:
            # 依赖沿用当前稳定版装好的版本（#146）：不然每次都去拉最新的，大的依赖包在网络慢时要下很久；对不上再放开
            pins = _pins()
            install = ["uv", "pip", "install", "-q", "--compile-bytecode", "--python", os.path.join(dest, "bin", "python"),
                       f"git+file://{_repo()}@{sha}"]
            r = _run(install + (["-c", pins] if pins else []), env, INSTALL_TIMEOUT)
            if r.returncode not in (0, TIMEOUT_RC) and pins:
                r = _run(install, env, INSTALL_TIMEOUT)
                LOOSE[0] = r.returncode == 0
            if pins:
                os.unlink(pins)
        if r.returncode != 0:
            _rm(dest)
            if r.returncode == TIMEOUT_RC:
                raise SystemExit(f"装稳定版超时（{INSTALL_TIMEOUT // 60} 分钟没装完），多半是网络慢，下载依赖包卡住了。稍后再试。")
            raise SystemExit(f"装稳定版失败：{(r.stderr or r.stdout).strip()[-500:]}")
    r = subprocess.run([os.path.join(dest, "bin", "python"), "-P", "-c", "import ccim.cli, ccim.channels.feishu, ccim.channels.weixin, ccim.weixin_hub"],
                       capture_output=True, text=True, cwd="/")
    if r.returncode != 0:
        raise SystemExit(f"新稳定版有问题，没有启用：{r.stderr.strip()[-500:]}")
    return label


PROMOTE_WAIT = 150                            # 升级稳定版：说结果之前等各个进程重启这么久，还在等对话做完的照样会自己换上


def promote(wait=PROMOTE_WAIT, built=None):
    """装出新稳定版，跑稳定版的项目各自等手头的对话做完再重启，一个在忙不挡别的（#1170）；哪个起不来，就把它钉回上一个稳定版。
    built：都排好了叫一声（promote_run 用，后面只是等结果）。"""
    from . import daemon
    label = build_stable()
    old = _channel().get("current")
    if old == label:
        print(f"稳定版已经是 {label}。")
    else:
        _save_channel(current=label, previous=old, dev_python=sys.executable, dev_src=SRC)
        print(f"稳定版：{old or '无'} → {label}")
    results, asks = [], []
    chat = {"process": os.environ.get("CCIM_PROCESS"), "chat": os.environ.get("CCIM_CHAT")}
    for path, e in sorted(registry.all_projects().items()):
        name = proc_label(path)
        if which(path, e)[1] == "开发版":
            continue
        pinned = e.get("stable_version")
        if pinned:
            registry.update(path, stable_version=None)
        r = daemon.running(path)
        if not r:
            results.append(f"{name}没在运行，下次启动就用新版本")
            continue
        now = registry.read_state(path).get("python")
        if not pinned and now and _env(now) == _env(stable_python(label)) and not drain.load(path):
            results.append(f"{name}已经是新版本，没有重启")
            continue
        if r[1] == "fg":
            results.append(f"{name}在终端前台运行，要到那个终端里手动重启")
            continue
        # 在 ccim 的对话里跑的：最多等 wait 秒就返回，不会和等它做完的这边互相等
        caller = chat if all(chat.values()) and os.path.realpath(path) == chat["process"] else None
        asks.append((path, name, schedule_restart(path, delay=0, notify=False, old=old if old != label else None, caller=caller,
                                                  label=f"升级到 {label}")))
    if built:
        built()
    end = time.monotonic() + wait
    for path, name, a in asks:
        r = drain.result(path, a["id"], timeout=max(0, end - time.monotonic()))
        results.append(f"{name}还在等手头的对话做完，做完自动换上" if r is None else f"{name}已升级到 {label}" if r["ok"]
                       else f"{r['msg']}，日志：{daemon.log_path(path)}")
    _prune()
    return label, results


# ---------- 在对话里升级：先确认，后台做，做完回报（#146） ----------

# 改了也不用重启的（#228）：文档、仓库说明、插件里的 skill 和钩子、CI 和部署脚本。
# 网页和随包图标每次请求现读，只对直接从代码目录跑的进程（开发版）不用重启
NO_RESTART = ("docs/", ".github/", "deploy/", "skills/", "hooks/", ".claude-plugin/", "tests/", "LICENSE")
LIVE = ("ccim/web.html", "ccim/static/")


def needs_restart(a, b, live=False):
    """代码从提交 a 换到 b，在跑的进程要不要重启。比不出来（没有 a、提交找不到）算要。"""
    if not a or not b:
        return True
    if all(re.fullmatch(r"[0-9a-f]{7,40}", x) for x in (a, b)) and (b.startswith(a) or a.startswith(b)):
        return False                          # 同一个提交（一个是缩写）
    r = _git("diff", "--name-only", "-z", a, b)      # -z：中文文件名不加引号转义
    if r.returncode != 0:
        return True
    free = NO_RESTART + (LIVE if live else ())
    return any(not (f.endswith(".md") or f.startswith(free)) for f in r.stdout.split("\0") if f)


def _stale_stable(py=None):
    """跑稳定版、但不是当前稳定版的进程（钉了版本的也算）。"""
    from . import daemon
    py = py or stable_python()
    return [proc_label(p) for p, e in sorted(registry.all_projects().items())
            if which(p, e)[1] != "开发版" and daemon.running(p)
            and (e.get("stable_version") or not py or _env(registry.read_state(p).get("python") or "") != _env(py))]


def stable_behind(new=None):
    """要不要打新的稳定版、重启跑稳定版的进程：main 上有要重启的改动，或者还有进程在跑旧的稳定版。"""
    cur = (_channel().get("current") or "").rsplit("-", 1)[-1]
    new = new or _git("rev-parse", "origin/main").stdout.strip()
    web = any(e.get("kind") == "platform" and which(p, e)[1] != "开发版" for p, e in registry.all_projects().items())
    return needs_restart(cur, new, live=not web) or bool(_stale_stable())   # 跑稳定版的里没有网页平台：网页的改动用不上


def promote_plan():
    """确认卡片上写的：升级的是什么、这次改了什么、会重启哪些。不用升级（已是最新、也没有要重启的）返回 None。"""
    from . import daemon
    _git("fetch", "-q", "origin", "main")
    cur = (_channel().get("current") or "").rsplit("-", 1)[-1]
    ref = "origin/main" if _git("rev-parse", "--verify", "-q", "origin/main").returncode == 0 else "main"
    new = _git("rev-parse", ref).stdout.strip()
    stale = _stale_stable()
    same = bool(cur) and new.startswith(cur)
    if same and not stale:
        return None
    changes = []
    if cur and not same:
        changes = [_change(l) for l in _git("log", "--format=%s", f"{cur}..{new}").stdout.splitlines()]
    names = stale if same else [proc_label(p) for p, e in sorted(registry.all_projects().items())
                                if which(p, e)[1] != "开发版" and daemon.running(p)]
    parts = ["把 ccim（在网页、飞书、微信里和 Agent 聊天的这套程序）升级到最新版本。"
             if not same else "ccim 已经是最新版本，把还在跑旧版本的换上去。"]
    if changes:
        more = f"\n- 另外还有 {len(changes) - 8} 项" if len(changes) > 8 else ""
        parts.append("这次的改动：\n" + "\n".join(f"- {c}" for c in changes[:8]) + more)
    parts.append(f"升级后重启：{'、'.join(names)}（各自等手头的活做完再重启）。" if names else "现在没有要重启的。")
    parts.append("Claude Code、Claude SDK 等依赖沿用现在的版本，不跟着升级。在后台进行，这边接着做别的，做完在这个对话里说结果。")
    return "\n\n".join(parts)


def _change(line):
    """提交说明给人看的一句：冒号后面多是怎么改的，只留前面做了什么；前面太短（「开发流程：…」）就留整句。"""
    line = re.sub(r"\s*\(?#\d+\)?", "", line).strip()
    head = line.split("：")[0].strip()
    return head if len(head) >= 8 else line


def start_promote():
    """在 ccim 的对话里运行 ccim promote：交给独立进程，马上返回。装稳定版要用开发版的代码目录。"""
    py = dev_python() or sys.executable
    os.makedirs(_stable(), exist_ok=True)
    log = open(os.path.join(_stable(), "promote.log"), "ab")
    from . import daemon
    subprocess.Popen(daemon.detach([py, "-P", "-m", "ccim.cli", "promote-run"]), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                     start_new_session=True, cwd="/")


def promote_run():
    """独立进程里：升级，把结果交回发起的对话。"""
    import fcntl
    proc, chat = os.environ.pop("CCIM_PROCESS", None), os.environ.pop("CCIM_CHAT", None)   # 下面的重启不算这个对话发起的
    os.makedirs(_stable(), exist_ok=True)
    lock = open(os.path.join(_stable(), ".promote.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        text = "已经有一次升级在进行，这次没有再升级；那一次做完会说结果。"
    else:
        try:
            label, results = promote(built=lambda: fcntl.flock(lock, fcntl.LOCK_UN))   # 后面只是等结果：又要升级的不用等它
            text = (f"ccim 升级好了（{label}）：\n" + "\n".join(f"- {r}" for r in results or ["没有要重启的。"]) +
                    ("\n- 依赖没法沿用原来的版本，按新版本要求装了新的" if LOOSE[0] else ""))
        except SystemExit as e:
            text = f"ccim 升级没成功：{e}"
        except Exception as e:
            text = f"ccim 升级出错了：{e}"
    print(registry.now(), text, flush=True)
    try:
        with open(os.path.join(_stable(), "promote.json"), "w", encoding="utf-8") as f:
            json.dump({"at": time.time(), "text": text, "ok": text.startswith("ccim 升级好了")}, f, ensure_ascii=False)
    except OSError:
        pass
    if proc and chat:
        post_note(proc, chat, text)


def promoting():
    """后台升级（promote-run）还在做：它一直拿着 .promote.lock。"""
    import fcntl
    try:
        with open(os.path.join(_stable(), ".promote.lock"), "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(f, fcntl.LOCK_UN)
        return False
    except OSError:
        return True


def last_promote():
    """上一次在后台升级的结果（开发页显示）。"""
    try:
        with open(os.path.join(_stable(), "promote.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _notes(path):
    d = os.path.join(registry.pdir(path), "notes")
    os.makedirs(d, exist_ok=True)
    return d


OWNER = "owner"            # post_note 的 chat 写这个：发到主人的私聊（#463）


def post_note(path, chat, text):
    """让 path 这个 ccim 进程往 chat 里发一句话（它每秒取一次；没在运行就等下次启动）。"""
    import uuid
    f = os.path.join(_notes(path), uuid.uuid4().hex[:10] + ".json")
    with open(f + ".tmp", "w", encoding="utf-8") as fp:
        json.dump({"chat": chat, "text": text, "at": registry.now()}, fp, ensure_ascii=False)
    os.replace(f + ".tmp", f)


def take_notes(path):
    out = []
    d = os.path.join(registry.pdir(path), "notes")
    for name in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        if not name.endswith(".json"):
            continue
        f = os.path.join(d, name)
        try:
            with open(f, encoding="utf-8") as fp:
                n = json.load(fp)
            out.append((n["chat"], n["text"]))
        except (OSError, ValueError, KeyError):
            pass
        try:
            os.unlink(f)
        except OSError:
            pass
    return out


def _can_keep(python, module="keeper.py"):
    """要换上的版本会不会接回留给托管进程的会话（#1151）。试用老分支、退回老稳定版时不会。module：看别的本事，有没有这个模块。"""
    if _in_stable(python):
        return _has(python, module)
    src = launch_env(python).get("PYTHONPATH") or code_dir() or SRC
    return os.path.exists(os.path.join(src, "ccim", module))


def _hand_back(path):
    """换上的版本接不了：收掉托管进程，把它们手里的对话记成被打断的，起来后照老办法唤醒（#1151）。"""
    import signal
    from . import daemon
    d = os.path.join(registry.HOME, "run")
    for name in os.listdir(d) if os.path.isdir(d) else []:
        if not (name.startswith("keep-") and name.endswith(".json")):
            continue
        try:
            with open(os.path.join(d, name), encoding="utf-8") as f:
                card = json.load(f)
            if os.path.realpath(card.get("home") or "") == os.path.realpath(path) and "keeper.py" in daemon._cmdline(card["pid"]):
                os.kill(card["pid"], signal.SIGTERM)
        except (OSError, ValueError, KeyError, TypeError):
            pass
    st = registry.read_state(path)
    cut = (st.get("restart_cut") or {}).get("chats") or []
    left = [cid for cid, c in (st.get("chats") or {}).items() if c.get("busy") and c.get("kept") and cid not in cut]
    if left:
        registry.write_state(path, restart_cut={"at": registry.now(), "chats": cut + left})


NOT_DONE = "重启前的一条消息没有执行：换回的旧版本不能按原来说话人的权限做它。要做的话请再说一次。"


def _held_to_old(path):
    """换上的是不认识「交接时收下的消息」的旧版本（#1170）：改记成它认识的「退出时还没交给 Agent 的话」（#644）。
    指明了说话人的不能改：旧版本会当成对话主人说的，合成一轮做。留着不动，在对话里说明没有执行，换回新版本也不再补做。"""
    st = registry.read_state(path)
    chats, cut, notes = st.get("chats") or {}, (st.get("restart_cut") or {}).get("chats") or [], []
    if (registry.get(path) or {}).get("kind") == "weixin":   # 旧版本的微信起来后不接着做，留着等换回新版本
        return
    hit = False
    for cid, c in chats.items():
        rows = (c.get("handover") or []) if isinstance(c, dict) else []
        plain = [x for x in rows if "by" in x and x["by"] is None]
        for x in rows:
            if x not in plain and not x.get("told"):
                x["told"] = hit = True
                notes.append(cid)
        if plain:
            hit, u = True, c.get("unsent") or {}
            c["handover"] = [x for x in rows if x not in plain] or None
            c["unsent"] = {"now": u.get("now"), "later": (u.get("later") or []) + [x["text"] for x in plain]}
            cut = cut + [cid] if cid not in cut else cut
    if hit:
        registry.write_state(path, chats=chats, restart_cut={"at": registry.now(), "chats": cut} if cut else None)
    for cid in notes:                         # 网页对话的记录
        f = os.path.join(registry.pdir(path), "web", re.sub(r"[^\w-]", "_", cid) + ".jsonl")
        if os.path.exists(f):
            with open(f, "a", encoding="utf-8") as fp:
                fp.write(json.dumps({"type": "note", "text": NOT_DONE, "at": time.time()}, ensure_ascii=False) + "\n")


RESUME = ("[刚才这一轮被 ccim 重启打断了，现在重启好了，接着做原来的事。"
          "先看一眼刚才做到哪了（文件、命令的结果），不要从头重来；做完照常把结果写清楚]")


FRESH = "[ccim 刚才重启了，下面的话还没开始处理，现在开始]"
LATER = "[重启前用户还说了下面的话，一起处理]"
GIVEN = ("[刚才这一轮刚交给你、还没动静就被 ccim 重启打断了，现在重启好了。要做的是下面这句；前面要是已经有同样的一句，就是它，只做一遍]")


def resume_text(saved):
    """重启后唤醒一个对话时说的话（#644）。saved：它的状态；unsent 是退出时还没交给 Agent 的话（Chat._note_unsent）。"""
    u = saved.get("unsent") or {}
    now, later = u.get("now"), u.get("later") or []
    if not now:
        head = RESUME
    elif now.startswith(("/", RESUME, FRESH, GIVEN)):    # 命令要原样发；上次重启后还没开始又重启的，不再套一层
        head = now
    else:
        head = f"{GIVEN if u.get('given') else FRESH}\n\n{now}"
    return "\n\n".join([head, LATER, *later] if later and not head.startswith("/") else [head])


def after_restart_note(path, stop=None):
    """重启后的新进程调用：(被打断的对话, [(对话, 要说的话)])。被打断的由调用方唤醒，真的接着做了才从名单里划掉（drain.Gate.resumed，#644）；
    发起重启的那个对话：等各个进程都起来（最多 2 分钟）再说结果，没换成的照实说。
    在线程里等，stop() 为真（进程要退出了）就马上让开，不然会拖着进程退不掉；要说的留着，下次起来再说。"""
    st = registry.read_state(path)
    cut, rep = st.get("restart_cut") or {}, st.get("restart_report")
    reps = st.get("restart_reports") or ([rep] if rep else [])
    resume = list(cut.get("chats") or [])     # 发起重启的对话这一轮没做完也接着做（#1053），重启结果照样说
    if not reps:
        return resume, []
    out, rows, deadline = [], {}, time.monotonic() + 120
    from . import daemon
    for rep in reps:                          # 几个对话发起的合到了一次：各说一声
        while True:
            left = []
            for p in rep.get("paths") or [path]:
                s = registry.read_state(p)
                if (s.get("started") or "") >= rep["since"] and s.get("online") and daemon.running(p):
                    rows[p] = f"在线，运行的是{describe(s.get('python'))}{'（新版本没起来，先用它顶上）' if s.get('fallback') else ''}"
                elif p != path and drain.load(p) and time.monotonic() > deadline - 90:   # 闲着的马上就重启好了，先等它一会儿
                    rows[p] = "还在等手头的对话做完，做完自动重启"
                else:
                    rows[p] = "还没起来，用 ccim show 看看"
                    left.append(p)
            busy = rep.get("id") and (drain.doing(path) or {}).get("id") == rep["id"]      # 结果还没定（起来后要再看一会儿）
            if not left and not busy or time.monotonic() >= deadline:
                break
            if stop and stop():
                return resume, []
            time.sleep(1)
        res = drain.last(path) or {}
        if rep.get("id") and res.get("id") == rep["id"] and not res.get("ok"):
            out.append((rep["chat"], f"{rep.get('label') or '重启'}没有成功：{drain.words(path, res)}"))
            continue
        lines = [f"- {proc_label(p)}{rows[p]}" for p in rep.get("paths") or [path]]
        out.append((rep["chat"], f"已{rep.get('label') or '重启'}：\n" + "\n".join(lines)))
    registry.write_state(path, restart_report=None, restart_reports=None)
    return resume, out


def _prune():
    """只留当前、上一个、和被项目钉住的稳定版。"""
    from . import daemon
    if drain.pending():                       # 等着重启的那个进程可能就跑在旧的上面：下次升级再删
        return
    c = _channel()
    used = {os.path.relpath(_env(py), os.path.realpath(_stable())).split(os.sep)[0]        # 等着重启的还跑着更旧的：删了它就坏了（#1170）
            for p in registry.all_projects() if daemon.running(p) for py in [registry.read_state(p).get("python")] if py and _in_stable(py)}
    for p in registry.all_projects():         # 启动器记着的：平时跑的、起不来时换上的
        c2 = drain._read(os.path.join(registry.pdir(p), "launch.json")) or {}
        used |= {os.path.relpath(_env(x["argv"][0]), os.path.realpath(_stable())).split(os.sep)[0]
                 for x in (c2.get("run"), c2.get("spare")) if x and _in_stable(x["argv"][0])}
    keep = used | {c.get("current"), c.get("previous")} | {e.get("stable_version") for e in registry.all_projects().values()}
    for d in os.listdir(_stable()) if os.path.isdir(_stable()) else []:
        if d not in keep and os.path.isdir(os.path.join(_stable(), d)):
            _rm(os.path.join(_stable(), d))
