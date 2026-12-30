"""ccim 自己占了多少地方、哪些能清（#1024）：设置 → 电脑 → 这台 → ccim 占用。

- 统计在后台线程里跑（du + 逐个看临时文件夹和代码副本），结果存 storage.json；能不能清每次看的时候按当前的对话状态重新判断。
- 只清两类，都要用户勾选、确认；执行前每一项重新统计、重新查引用；一律移到废纸篓，记在 storage-history.json 里，能恢复：
  · 临时对话的文件夹（~/.ccim/scratch 下面那一层）：只属于一个对话、对话标了完成、闲置超过 IDLE_DAYS 天，而且没有下面任何一种情况：
    正在干活、置顶、几个对话共用、右下角助理共用、成了 Agent 的工作目录、定时任务还在用、找不到对应的对话、有程序开在里面、
    里面还有发给用户的文件（是不是唯一的一份确认不了，就当是）。对话记录、定时任务、Agent 设置读不到的，一律不清。
  · 代码副本（~/.ccim/worktrees 里的 git worktree）：没有未提交和没跟踪的改动、HEAD 已经在主分支里、没被对话或 Agent 当工作目录、
    不是正在试的那个、没上锁、闲置超过 TREE_IDLE_DAYS 天。整个目录移到废纸篓，git 里的登记和分支不动，搬回来就能接着用。
- 移到废纸篓不腾地方，清空废纸篓才腾；清空后就不能恢复了。网页上分开写「移到废纸篓的」和「清空后约能腾出的」。
- 废纸篓只认 macOS 的；别的系统上只统计，不清。
"""
import json, logging, os, re, shutil, subprocess, sys, threading, time, uuid

from . import registry

log = logging.getLogger("ccim.storage")

DAY = 86400
IDLE_DAYS = 30                      # 临时文件夹闲置多少天才算能清
TREE_IDLE_DAYS = 7                  # 代码副本
WALK_SECONDS = 60                   # 一个文件夹最多数这么久，数不完的不清
HISTORY_MAX = 200
TOP_FILES = 3

CATS = [("scratch", "临时对话的文件夹"), ("snapshots", "每轮改动的快照"), ("worktrees", "代码副本"),
        ("agents", "Agent 的工作目录"), ("projects", "对话记录和上传的文件")]
REASONS = {
    "busy": "正在干活", "pin": "置顶了", "shared": "几个对话共用", "pocket": "右下角助理共用",
    "agent": "是 Agent 的工作目录", "schedule": "定时任务还在用", "orphan": "找不到对应的对话",
    "sent": "里面有发给你的文件", "unfinished": "对话还没标完成", "noread": "读不到对话记录",
    "norefs": "读不到对话状态", "recent": "最近用过", "link": "是个链接", "partial": "文件太多，没数完",
    "dirty": "有没提交的改动", "unmerged": "分支还没合进主分支", "inuse": "有对话、Agent 或程序正在用", "trying": "正在试用",
    "locked": "上了锁", "norepo": "找不到原来的仓库", "gone": "已经不在了",
}


class Problem(Exception):
    pass


def _home():
    return os.path.realpath(registry.HOME)


def scratch_base():
    return os.path.join(_home(), "scratch")


def trees_base():
    return os.path.join(_home(), "worktrees")


def has_trash():
    return sys.platform == "darwin"


def trash_dir():
    return os.path.join(os.path.realpath(os.path.expanduser("~")), ".Trash")   # 现取：测试里换过主目录的，不会放进真的废纸篓


def _du(p, timeout=300):
    try:
        out = subprocess.run(["du", "-sk", p], capture_output=True, text=True, timeout=timeout).stdout
        return int(out.split()[0]) * 1024 if out.strip() else 0
    except (subprocess.TimeoutExpired, ValueError, IndexError, OSError):
        return 0


def _inside(root, p):
    return p == root or p.startswith(root + os.sep)


def walk(path, seconds=WALK_SECONDS, skip=()):
    """数一个文件夹：占用、清掉能腾出多少（有别的硬链接的文件清了也腾不出来）、最近的修改时间、最大的几个文件。"""
    size = free = files = 0
    newest = 0.0
    top = []
    partial = False
    deadline = time.monotonic() + seconds
    try:
        newest = os.lstat(path).st_mtime
    except OSError:
        pass
    for d, dirs, names in os.walk(path):
        if skip:
            dirs[:] = [x for x in dirs if x not in skip]
        for n in names + dirs:
            p = os.path.join(d, n)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            newest = max(newest, st.st_mtime)
            if n in dirs:
                continue
            used = st.st_blocks * 512
            files += 1
            size += used
            if st.st_nlink <= 1:
                free += used
            top.append((used, os.path.relpath(p, path)))
            if len(top) > TOP_FILES * 4:
                top = sorted(top, reverse=True)[:TOP_FILES]
        if time.monotonic() > deadline:
            partial = True
            break
    top = [[rel, used] for used, rel in sorted(top, reverse=True)[:TOP_FILES]]
    return {"size": size, "free": free, "files": files, "mtime": newest, "top": top, "partial": partial}


def _git(cwd, *args, timeout=30):
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    return subprocess.run(["git", "-C", cwd] + list(args), capture_output=True, text=True, timeout=timeout, env=env)


# ---------- 引用：哪些对话、Agent、定时任务在用哪个目录 ----------

def proc_cwds():
    """这台电脑上各个进程的当前目录里，在 ~/.ccim 下面的（终端里开着的 Claude Code、编辑器之类）。"""
    try:
        out = subprocess.run(["lsof", "-a", "-d", "cwd", "-F", "n"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    home = _home()
    return sorted({os.path.realpath(line[1:]) for line in out.splitlines() if line.startswith("n") and _inside(home, line[1:])})


def refs_of(pf):
    """从平台取判断要用的引用，只读。"""
    from . import agents, runtime
    chats = pf.chats_view()
    deleted = set(pf.store.deleted)
    sched = set()
    try:
        for s in (pf.schedules.all() or {}).values():
            t = s.get("target") or {}
            if s.get("on", True) and t.get("id"):
                sched.add(t["id"])
        af = agents._file()
        roster = registry.load_json(af) if os.path.exists(af) else {}   # 读坏了要报出来，不能当成没有 Agent
    except Exception as e:
        raise Problem("读不到定时任务或 Agent 的设置，先不清理。") from e
    adirs = [os.path.realpath(agents.cwd(dict(a, id=aid))) for aid, a in roster.items()]
    t = runtime.trying()
    return {"chats": {c: m for c, m in chats.items() if c not in deleted}, "agent_dirs": adirs, "sched": sched,
            "trying": os.path.realpath(t["src"]) if t else None, "logs": pf.channel.logs._f, "log_dir": pf.channel.logs.folder}


def chat_scratch(cid, m):
    """这个对话的临时文件夹（~/.ccim/scratch 下面那一层）；用户选的文件夹、Agent 的项目目录不算。和 Platform._scratch 一样算。"""
    base = scratch_base()
    t = m.get("temp") or {}
    p = m.get("cwd") if m.get("agent") else t.get("dir") or os.path.join(base, t.get("scratch") or cid)
    p = os.path.realpath(p) if p else ""
    return p if os.path.dirname(p) == base and os.path.basename(p) else None


def _owners(refs):
    out = {}
    for c, m in refs["chats"].items():
        p = chat_scratch(c, m)
        if p:
            out.setdefault(p, []).append(c)
    return out


def _last(m):
    """对话最后一次活动的时间；记录里没有、认不出来返回 None（当成刚用过）。"""
    try:
        return time.mktime(time.strptime((m.get("last_active") or "")[:19], "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return None


class Unreadable(Exception):
    pass


_IDX = {}                               # 对话记录文件 → (修改时间, 大小, 引用的文件, 有没有认不出的行, 认不出的行里提到的临时文件夹)
_IDX_LOCK = threading.Lock()


def _paths_in(r):
    """一条记录里引用的文件：发文件的记录（path，图片另有 orig 指原文件），以及带 files 列表的（上传、成员交回的文件）。
    发文件的记录缺路径、路径不是字符串，抛 ValueError（当认不出）。"""
    out = []
    if r.get("type") == "file":
        vals = [r.get(k) for k in ("path", "orig") if k in r]
        if not vals or not all(isinstance(v, str) and v for v in vals):
            raise ValueError("发文件的记录缺路径")
        out += vals
    files = r.get("files")
    if files is not None:
        if not isinstance(files, list):
            raise ValueError("files 不是列表")
        for x in files:
            if not isinstance(x, dict):
                raise ValueError("files 里有认不出的")
            out += [x[k] for k in ("path", "orig") if isinstance(x.get(k), str) and x.get(k)]
    return out


def _scan_log(path, base):
    refs, bad, bad_dirs = set(), False, set()
    pat = re.compile(re.escape(base + os.sep) + r'([^/"\\\s]+)')
    with open(path, "rb") as f:
        for raw in f:
            line = raw.decode("utf-8", "replace")
            if not line.strip():
                continue
            try:
                r = json.loads(line)
                if not isinstance(r, dict):
                    raise ValueError("不是一条记录")
                for p in _paths_in(r):
                    refs.add(os.path.realpath(p))
            except (ValueError, TypeError):
                bad = True                  # 截断、写坏、缺路径：认不出它指的是哪个文件
                bad_dirs.update(pat.findall(line))
    return refs, bad, bad_dirs


_KEEP_LOCK = threading.Lock()


def keep_file(log_dir):
    """删掉、改写对话记录前留下的保护标记：只有文件路径和时间，没有消息内容。和对话记录放在同一个项目目录里。"""
    return os.path.join(os.path.dirname(os.path.realpath(log_dir)), "storage-keep.json")


def _load_keep(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {"files": {}, "dirs": {}}
    except (OSError, ValueError) as e:
        raise Unreadable(path) from e
    if not isinstance(data, dict) or not isinstance(data.get("files", {}), dict) or not isinstance(data.get("dirs", {}), dict):
        raise Unreadable(path)
    out = {"files": data.get("files") or {}, "dirs": data.get("dirs") or {}}
    if data.get("broken"):
        out["broken"] = True
    return out


def paths_of_rows(rows):
    """一批记录里引用的文件（认不出的跳过）：{绝对路径}。"""
    out = set()
    for r in rows or []:
        try:
            out.update(os.path.realpath(p) for p in _paths_in(r)) if isinstance(r, dict) else None
        except (ValueError, TypeError):
            pass
    return out


def remember_log(log_path, log_dir, still=None):
    """一个对话的记录要删掉或改写（退回、删一条）之前：它引用过的临时文件夹里的文件、写坏的行里提到的临时文件夹，记进保护标记，
    之后判断「发过的文件」时照样算（别的对话代发的、记录先删的那个也一样）。still：改写后还留在记录里的引用，这些不用另记。
    记录不存在：没什么要记。读不了记录、写不进标记（磁盘满了等）：抛出去，调用的地方就不能删、不能改写这份记录。
    标记里已经都有了就不再写（磁盘满了时重试也能过）。"""
    base = scratch_base()
    try:
        refs, _, bad_dirs = _scan_log(log_path, base)
    except FileNotFoundError:
        return
    except OSError as e:
        raise Unreadable(log_path) from e
    files = {r for r in refs if r.startswith(base + os.sep) and os.path.dirname(r) != base} - set(still or ())
    if not files and not bad_dirs:
        return
    path, now = keep_file(log_dir), time.time()
    with _KEEP_LOCK:
        try:
            data = _load_keep(path)
        except Unreadable:
            data = {"files": {}, "dirs": {}, "broken": True}   # 标记本身坏了：另存，判断时仍按读不到拦下
            try:
                os.replace(path, path + f".bad-{int(now)}")
            except OSError:
                pass
        if not data.get("broken") and files <= set(data["files"]) and set(bad_dirs) <= set(data["dirs"]):
            return
        data["files"].update({p: now for p in files})
        data["dirs"].update({d: now for d in bad_dirs})
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        try:                              # 目录项也落盘：断电后标记还在
            fd = os.open(os.path.dirname(path), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass


def delivered_index(log_dir):
    """所有对话记录里引用到的临时文件夹里的文件（不只看这个文件夹自己的对话：定时任务、成员对话发的文件记在别的对话里）。
    返回 {"files": {文件夹名: {绝对路径}}, "bad_logs": {记录文件名}, "bad_dirs": {文件夹名}}。按修改时间缓存，只重读变了的。"""
    base = scratch_base()
    try:
        names = [n for n in os.listdir(log_dir) if n.endswith(".jsonl")]
    except OSError as e:
        raise Unreadable(log_dir) from e
    files, bad_logs, bad_dirs = {}, set(), set()
    with _IDX_LOCK:
        for n in names:
            p = os.path.join(log_dir, n)
            try:
                st = os.stat(p)
                key = (st.st_mtime_ns, st.st_size)
                hit = _IDX.get(p)
                if not hit or hit[0] != key:
                    hit = (key,) + _scan_log(p, base)
                    _IDX[p] = hit
            except OSError:
                bad_logs.add(n)
                continue
            _, refs, bad, bdirs = hit
            if bad:
                bad_logs.add(n)
            bad_dirs |= bdirs
            for r in refs:
                if os.path.dirname(r) != base and r.startswith(base + os.sep):
                    files.setdefault(os.path.relpath(r, base).split(os.sep)[0], set()).add(r)
    keep = _load_keep(keep_file(log_dir))   # 已经删掉、改写过的记录留下的标记；标记坏了抛 Unreadable
    if keep.get("broken"):
        raise Unreadable("保护标记")
    for p in keep["files"]:
        if isinstance(p, str) and p.startswith(base + os.sep) and os.path.dirname(p) != base:
            files.setdefault(os.path.relpath(p, base).split(os.sep)[0], set()).add(p)
    bad_dirs |= {d for d in keep["dirs"] if isinstance(d, str)}
    return {"files": files, "bad_logs": bad_logs, "bad_dirs": bad_dirs}


def sent_files(path, owners, refs):
    """对话里发给用户（或引用过）、现在还在这个文件夹里的文件：[相对路径]。是不是唯一的一份确认不了，只要还在就算。
    这几种当读不到（抛 Unreadable）：它自己的对话、显示它的文件的对话（定时任务的原对话）的记录读不到或有认不出的行，
    或者哪条认不出的记录里提到了这个文件夹。"""
    if "idx" in refs and refs["idx"] is None:
        raise Unreadable("对话记录")
    idx = refs.get("idx") or delivered_index(refs["log_dir"])
    name = os.path.basename(path)
    if name in idx["bad_dirs"]:
        raise Unreadable(name)
    related = set(owners)
    for c in owners:
        if refs["chats"].get(c, {}).get("shown_in"):
            related.add(refs["chats"][c]["shown_in"])
    for c in related:
        f = refs["logs"](c)
        if os.path.basename(f) in idx["bad_logs"] or (c in owners and not os.path.isfile(f)):
            raise Unreadable(c)
    return sorted({os.path.relpath(p, path) for p in idx["files"].get(name, ()) if os.path.lexists(p)})


def with_index(refs):
    """引用里带上对话记录的索引（只建一次）；建不出来记 None，判断时一律当读不到。"""
    try:
        return dict(refs, idx=delivered_index(refs["log_dir"]))
    except Unreadable:
        return dict(refs, idx=None)


def auto_keep(path, cid, refs, cwds=None, now=None):
    """已完成的对话到期自动清理时，它的临时文件夹要不要留着（不移到废纸篓）：返回原因，空字符串是可以移走。
    在删记录之前调用。只看文件还有没有用（发过的文件、别的对话或程序在用、最近改过），不改对话本身到期删除的规则。"""
    now = now or time.time()
    owners = [c for c in _owners(refs).get(path, []) if c != cid]
    if os.path.islink(path):
        return REASONS["link"]
    if os.path.basename(path) == "pocket":
        return REASONS["pocket"]
    if owners:
        return REASONS["shared"]
    if any(_inside(path, d) for d in refs["agent_dirs"]):
        return REASONS["agent"]
    if any(_inside(path, d) for d in (cwds if cwds is not None else proc_cwds())):
        return REASONS["inuse"]
    if cid in refs["sched"]:
        return REASONS["schedule"]
    info = walk(path)
    if info["partial"]:
        return REASONS["partial"]
    if not info["files"]:
        return ""                         # 空的：没什么要留
    if now - info["mtime"] < IDLE_DAYS * DAY:
        return REASONS["recent"]
    try:
        if sent_files(path, [cid], refs):
            return REASONS["sent"]
    except Unreadable:
        return REASONS["noread"]
    return ""


def judge_scratch(path, info, refs, owners=None, now=None):
    """一个临时文件夹能不能清：返回 (原因列表, 属于哪些对话)。原因为空就能清。"""
    now = now or time.time()
    owners = (_owners(refs) if owners is None else owners).get(path, [])
    why = []
    if os.path.islink(path):
        why.append("link")
    if os.path.basename(path) == "pocket" or any(refs["chats"][c].get("pocket") for c in owners):
        why.append("pocket")
    if any(_inside(path, d) for d in refs["agent_dirs"]):
        why.append("agent")
    if any(_inside(path, d) for d in refs.get("cwds") or []):
        why.append("inuse")
    if not owners:
        why.append("orphan")
    if any(refs["chats"][c].get("busy") for c in owners):
        why.append("busy")
    if any(refs["chats"][c].get("pin") is not None for c in owners):
        why.append("pin")
    if len(owners) > 1:
        why.append("shared")
    if any(c in refs["sched"] for c in owners):
        why.append("schedule")
    if owners and not all(refs["chats"][c].get("archived") for c in owners):
        why.append("unfinished")
    if info.get("partial"):
        why.append("partial")
    lasts = [_last(refs["chats"][c]) for c in owners]
    last = now if None in lasts else max([info.get("mtime") or 0] + lasts)
    if now - last < IDLE_DAYS * DAY:
        why.append("recent")
    if owners and not why:
        try:
            if sent_files(path, owners, refs):
                why.append("sent")
        except Unreadable:
            why.append("noread")
    return why, owners, last


# ---------- 代码副本 ----------

def find_trees(base=None):
    """~/.ccim/worktrees 里的 git worktree（目录里的 .git 是文件），最多往下找三层。"""
    base = base or trees_base()
    out = []

    def look(d, depth):
        try:
            names = os.listdir(d)
        except OSError:
            return
        for n in sorted(names):
            p = os.path.join(d, n)
            if os.path.islink(p) or not os.path.isdir(p):
                continue
            if os.path.isfile(os.path.join(p, ".git")):
                out.append(os.path.realpath(p))
            elif depth < 3:
                look(p, depth + 1)
    look(base, 1)
    return out


def _main_branch(wt):
    r = _git(wt, "rev-parse", "--abbrev-ref", "origin/HEAD")
    cands = [r.stdout.strip()] if r.returncode == 0 and r.stdout.strip() else []
    cands += ["origin/main", "origin/master", "main", "master"]
    return [c for c in dict.fromkeys(cands) if _git(wt, "rev-parse", "-q", "--verify", c + "^{commit}").returncode == 0]


def _patch_ids(cwd, *args):
    """git patch-id --stable 的结果：{patch-id}。"""
    log_ = subprocess.run(["git", "-C", cwd] + list(args), capture_output=True, timeout=120,
                          env=dict(os.environ, GIT_OPTIONAL_LOCKS="0", LC_ALL="C"))
    if log_.returncode != 0 or not log_.stdout:
        return set()
    r = subprocess.run(["git", "-C", cwd, "patch-id", "--stable"], input=log_.stdout, capture_output=True, timeout=120)
    return {line.split()[0] for line in r.stdout.decode(errors="replace").splitlines() if line.strip()}


def _squashed(wt, repo, main, cache=None):
    """压缩合并过的：分支从分出来到现在的整体改动，和主分支最近某个提交的改动一样（按 patch-id 比，上下文变了就比不上，当没合并）。"""
    mb = _git(wt, "merge-base", "HEAD", main).stdout.strip()
    if not mb:
        return False
    mine = _patch_ids(wt, "diff", mb, "HEAD")
    if not mine:
        return False
    key = (repo, main)
    if cache is None or key not in cache:
        ids = _patch_ids(wt, "log", "-p", "--no-merges", "-n", "2000", main)
        if cache is None:
            return bool(mine & ids)
        cache[key] = ids
    return bool(mine & cache[key])


def tree_info(wt, cache=None):
    """一个代码副本的情况：仓库、分支、有没有改动、合没合进主分支、上没上锁、闲置多久。"""
    info = {"path": wt, "size": _du(wt), "name": os.path.relpath(wt, trees_base())}
    r = _git(wt, "rev-parse", "--git-dir", "--git-common-dir")
    if r.returncode != 0:
        info["norepo"] = True
        return info
    gd, common = [os.path.realpath(os.path.join(wt, x)) for x in r.stdout.split()[:2]]
    info["repo"] = os.path.dirname(common) if os.path.basename(common) == ".git" else common
    info["gitdir"] = gd
    info["branch"] = _git(wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    st = _git(wt, "status", "--porcelain", "--untracked-files=normal")
    info["dirty"] = st.returncode != 0 or bool(st.stdout.strip())
    mains = _main_branch(wt)
    info["merged"] = any(_git(wt, "merge-base", "--is-ancestor", "HEAD", b).returncode == 0 for b in mains) or \
        any(_squashed(wt, info["repo"], b, cache) for b in mains[:1])
    info["locked"] = os.path.exists(os.path.join(gd, "locked"))
    w = walk(wt, seconds=5, skip={".git", "node_modules", ".venv", "venv", "__pycache__"})
    marks = [os.path.join(gd, x) for x in ("HEAD", "index", os.path.join("logs", "HEAD"))]
    info["mtime"] = max([w["mtime"]] + [os.path.getmtime(x) for x in marks if os.path.exists(x)])
    info["partial"] = w["partial"]
    return info


def judge_tree(info, refs, now=None):
    now = now or time.time()
    wt = info["path"]
    if not os.path.isdir(wt):
        return ["gone"]
    if info.get("norepo"):
        return ["norepo"]
    why = []
    if info.get("dirty"):
        why.append("dirty")
    if not info.get("merged"):
        why.append("unmerged")
    if info.get("locked"):
        why.append("locked")
    t = refs.get("trying")
    if t and (_inside(wt, t) or _inside(t, wt)):
        why.append("trying")
    used = [d for d in list(refs["agent_dirs"]) + list(refs.get("cwds") or []) if _inside(wt, d)]
    for m in refs["chats"].values():
        for k in ("cwd", "worktree"):
            v = m.get(k)
            if v and _inside(wt, os.path.realpath(v)):
                used.append(v)
        d = (m.get("temp") or {}).get("dir")
        if d and _inside(wt, os.path.realpath(d)):
            used.append(d)
    if used:
        why.append("inuse")
    if info.get("partial") or now - (info.get("mtime") or now) < TREE_IDLE_DAYS * DAY:
        why.append("recent")
    return why


# ---------- 统计、清理、恢复 ----------

class Store:
    """统计在后台线程里跑；清理、恢复在请求线程里做（和磁盘清理一样）。"""

    def __init__(self, pdir, refs):
        self.pdir = pdir
        self.refs = refs                  # 无参函数，返回引用（refs_of(pf)）
        self.file = os.path.join(pdir, "storage.json")
        self.hfile = os.path.join(pdir, "storage-history.json")
        self.lock = threading.Lock()
        self.op = threading.Lock()        # 清理和恢复一次只做一件
        self.job = {"state": "idle"}
        self.result = self._load(self.file, None)

    @staticmethod
    def _load(path, default):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return default

    @staticmethod
    def _save(path, data):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)

    def history(self):
        return self._load(self.hfile, [])

    # ----- 统计 -----

    def start(self):
        with self.lock:
            if self.job.get("state") != "running":
                self.job = {"state": "running", "step": "准备", "at": time.time()}
                threading.Thread(target=self._run, daemon=True).start()
        return self.view()

    def _step(self, s):
        with self.lock:
            self.job["step"] = s

    def _run(self):
        try:
            res = self.scan()
            with self.lock:
                self.result = res
                self.job = {"state": "done", "at": time.time()}
            self._save(self.file, res)
        except Exception as e:
            log.exception("统计 ccim 占用出错")
            with self.lock:
                self.job = {"state": "failed", "error": str(e), "at": time.time()}

    def scan(self):
        home = _home()
        self._step("各类占用")
        total = _du(home)
        cats = []
        for cid, name in CATS:
            p = os.path.join(home, cid)
            cats.append({"id": cid, "name": name, "size": _du(p) if os.path.isdir(p) else 0})
        cats.append({"id": "other", "name": "其他", "size": max(0, total - sum(c["size"] for c in cats))})
        self._step("临时对话的文件夹")
        scratch = {}
        base = scratch_base()
        for n in sorted(os.listdir(base)) if os.path.isdir(base) else []:
            p = os.path.join(base, n)
            if os.path.isdir(p) and not os.path.islink(p):
                scratch[n] = walk(p)
        self._step("对话记录")
        try:
            delivered_index(self.refs()["log_dir"])   # 先读一遍记录，之后看列表只重读变了的
        except (Problem, Unreadable, KeyError):
            pass
        self._step("代码副本")
        trees = []
        cache = {}
        for wt in find_trees():
            try:
                trees.append(tree_info(wt, cache))
            except (OSError, subprocess.SubprocessError):
                log.warning("看代码副本出错：%s", wt, exc_info=True)
        self._step("改动快照")
        return {"at": time.time(), "total": total, "cats": cats, "scratch": scratch, "trees": trees, "cwds": proc_cwds(),
                "snap": self._snap_preview()}

    # ----- 快照总量上限（每台电脑自己打开） -----

    @staticmethod
    def _snap_preview():
        from . import turnsnap
        try:
            return turnsnap.preview()
        except Exception:
            log.warning("算快照会删多少出错", exc_info=True)
            return None

    def snap_preview(self):
        p = self._snap_preview()
        if not p:
            raise Problem("没算出来，稍后再试。")
        return p

    def snap_limit(self, on):
        """打开、关掉快照总量上限。打开后马上在后台清一次。"""
        from . import turnsnap
        registry.set_global(snap_limit="on" if on else None)
        if on:
            threading.Thread(target=turnsnap.cleanup, daemon=True).start()
        with self.lock:
            if self.result and self.result.get("snap"):
                self.result["snap"]["on"] = bool(on)
        return {"on": bool(on)}

    # ----- 给网页看 -----

    def view(self):
        with self.lock:
            job, res = dict(self.job), self.result
        out = {"job": job, "trash": has_trash(), "idle_days": IDLE_DAYS, "tree_idle_days": TREE_IDLE_DAYS,
               "history": [dict(h, can=not h.get("restored") and os.path.isdir(h.get("trash") or ""))
                           for h in self.history()[:30]]}
        if not res:
            return out
        try:
            refs = with_index(dict(self.refs(), cwds=res.get("cwds") or []))
        except Problem:
            refs = None                       # 读不到对话状态：一个都不给勾
        owners = _owners(refs) if refs else {}
        base = scratch_base()
        rows = []
        for n, info in res.get("scratch", {}).items():
            p = os.path.join(base, n)
            if not os.path.isdir(p):
                continue
            why, own, last = judge_scratch(p, info, refs, owners) if refs else (["norefs"], [], info.get("mtime"))
            rows.append({"name": n, "size": info["size"], "free": info["free"], "files": info["files"], "last": last,
                         "top": info.get("top") or [], "why": [REASONS[w] for w in why],
                         "chats": [{"id": c, "title": refs["chats"][c].get("title") or "未命名对话"} for c in own]})
        trees = []
        for t in res.get("trees", []):
            if not os.path.isdir(t["path"]):
                continue
            why = judge_tree(t, refs) if refs else ["norefs"]
            trees.append({"path": t["path"], "name": t["name"], "size": t["size"], "branch": t.get("branch") or "",
                          "repo": os.path.basename(t.get("repo") or ""), "last": t.get("mtime"), "why": [REASONS[w] for w in why]})
        rows.sort(key=lambda r: -r["size"])
        trees.sort(key=lambda r: -r["size"])
        snap = res.get("snap")
        if snap:
            from . import turnsnap
            snap = dict(snap, on=turnsnap.limit_on())
        out.update(at=res["at"], total=res["total"], cats=res["cats"], scratch=rows, trees=trees, snap=snap)
        return out

    # ----- 清理 -----

    def clean(self, names=(), trees=()):
        """names：临时文件夹的名字；trees：代码副本的路径。每一项重新统计、重新判断，能清的移到废纸篓。"""
        if not has_trash():
            raise Problem("这台电脑上没有废纸篓，清不了。")
        done, skipped, moved, est = [], [], 0, 0
        with self.op:
            base = scratch_base()
            cwds = proc_cwds()
            for n in names or []:
                p = os.path.join(base, os.path.basename(str(n)))
                if os.path.basename(str(n)) != str(n) or not os.path.isdir(p) or os.path.islink(p):
                    skipped.append({"name": n, "why": REASONS["gone"]})
                    continue
                info = walk(p)
                refs = with_index(dict(self.refs(), cwds=cwds))   # 数文件可能要一会儿：数完再取一次，刚开始干活的、刚发的文件也能拦下
                owners = _owners(refs)
                why, own, _ = judge_scratch(p, info, refs, owners)
                if why:
                    skipped.append({"name": n, "why": REASONS[why[0]]})
                    continue
                titles = [refs["chats"][c].get("title") or "未命名对话" for c in own]
                to = self._trash(p, f"{titles[0] if titles else '临时文件夹'}（{n}）")
                done.append(self._record("scratch", p, to, info, titles=titles, chats=own))
                moved += info["size"]
                est += info["free"]
            for raw in trees or []:
                wt = os.path.realpath(str(raw))
                if wt not in find_trees():
                    skipped.append({"name": raw, "why": REASONS["gone"]})
                    continue
                info = tree_info(wt)
                why = judge_tree(info, dict(self.refs(), cwds=cwds))
                if why:
                    skipped.append({"name": info["name"], "why": REASONS[why[0]]})
                    continue
                to = self._trash(wt, f"代码副本 {info['name'].replace(os.sep, ' ')}")
                done.append(self._record("tree", wt, to, {"size": info["size"], "free": info["size"]},
                                         titles=[info.get("branch") or ""], repo=info.get("repo")))
                moved += info["size"]
                est += info["size"]
        if done:
            self._forget([d["path"] for d in done])
        return {"done": done, "skipped": skipped, "moved": moved, "est_free": est}

    def _trash(self, path, label):
        trash = trash_dir()
        os.makedirs(trash, exist_ok=True)
        name = "".join(" " if c in "/:\0" or ord(c) < 32 else c for c in label).strip()[:80] or os.path.basename(path)
        q, i = os.path.join(trash, name), 2
        while os.path.lexists(q):
            q = os.path.join(trash, f"{name} {i}")
            i += 1
        try:
            os.rename(path, q)
        except OSError:                   # 不在同一个卷上
            shutil.move(path, q)
        return q

    def _record(self, kind, path, to, info, **extra):
        h = {"id": uuid.uuid4().hex[:10], "kind": kind, "path": path, "trash": to, "at": time.time(),
             "size": info["size"], "free": info["free"], **extra}
        hist = [h] + self.history()
        self._save(self.hfile, hist[:HISTORY_MAX])
        log.info("清理 %s → %s", path, to)
        return h

    def _forget(self, paths):
        with self.lock:
            res = self.result
            if not res:
                return
            base = scratch_base()
            res["scratch"] = {n: v for n, v in res.get("scratch", {}).items() if os.path.join(base, n) not in paths}
            res["trees"] = [t for t in res.get("trees", []) if t["path"] not in paths]
            try:
                self._save(self.file, res)
            except OSError:
                pass

    # ----- 恢复 -----

    def restore(self, hid):
        """从废纸篓搬回原处。原处又建了空文件夹（对话又打开过）就先删掉它；原处已经有东西了，就把里面不重名的搬回去，重名的留在废纸篓。"""
        with self.op:
            hist = self.history()
            h = next((x for x in hist if x.get("id") == hid), None)
            if not h:
                raise Problem("找不到这条清理记录。")
            if h.get("restored"):
                raise Problem("已经恢复过了。")
            src, dest = h["trash"], h["path"]
            if not os.path.isdir(src) or os.path.islink(src) or os.path.dirname(os.path.realpath(src)) != os.path.realpath(trash_dir()):
                raise Problem("废纸篓里已经找不到它了。")
            left = []
            if os.path.isdir(dest):
                try:
                    os.rmdir(dest)
                except OSError:
                    pass
            if not os.path.lexists(dest):
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.move(src, dest)
            else:
                for n in os.listdir(src):
                    if os.path.lexists(os.path.join(dest, n)):
                        left.append(n)
                    else:
                        shutil.move(os.path.join(src, n), os.path.join(dest, n))
                if not left:
                    os.rmdir(src)
            h["restored"] = time.time()
            if left:
                h["left"] = left
            self._save(self.hfile, hist)
        return {"path": dest, "left": left}
