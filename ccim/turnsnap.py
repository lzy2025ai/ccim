"""每一轮的文件改动：开始前、答完后各给工作目录拍一次快照，用来对比和撤销这一轮的改动（#617）。

快照用 git 的树对象记：
- 工作目录在 git 仓库里：用一份临时 index（GIT_INDEX_FILE，先复制仓库的 index 借它的文件状态缓存）`add -A` 再 `write-tree`。
  只往仓库里写对象，不动分支、暂存区、提交记录、stash。只拍工作目录这一棵子树。
- 不在 git 仓库里：在 ~/.ccim/snapshots/<目录摘要>/ 下建一个外置的 git-dir，work-tree 指向工作目录，做同样的事。
主目录、根目录、文件太多或太大的目录不拍。快照记录存在 ~/.ccim/snapshots/turns/<对话>.json，按天数和轮数清理。
"""
import hashlib, json, os, shutil, subprocess, tempfile, threading, time, uuid

from . import registry

MAX_FILES = 20000                         # 不在 git 仓库里的目录：文件超过这么多不拍
MAX_BYTES = 500 << 20                     # 或者加起来超过这么大
SCAN_SECONDS = 2.0                        # 数文件最多花这么久，超时就当太大
GIT_TIMEOUT = 30                          # 一次 git 命令最多等这么久
KEEP_DAYS = 10                            # 快照记录留几天（外置 git-dir 里的对象也按这个清）
KEEP_TURNS = 60                           # 每个对话最多留几轮
MAX_DIFF = 400 << 10                      # 一个文件的对比超过这么大就不给内容
# 易变、没意义的文件：不拍
EXCLUDE = ["node_modules/", ".DS_Store", ".obsidian/workspace*.json", ".obsidian/cache", ".obsidian/plugins/*/data.json", ".trash/", "__pycache__/",
           ".venv/", "venv/", ".next/", ".cache/", ".pytest_cache/", ".idea/"]
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".next", ".cache", ".pytest_cache", ".trash"}

_lock = threading.Lock()


class Problem(Exception):
    pass


def _home():
    return os.path.join(registry.HOME, "snapshots")


def _git(args, cwd=None, env=None, git_dir=None, work_tree=None, inp=None, timeout=GIT_TIMEOUT, text=True):
    cmd = ["git", "-c", "gc.auto=0", "-c", "core.quotepath=off", "-c", "core.autocrlf=false"]
    if git_dir:
        cmd += ["--git-dir", git_dir]
    if work_tree:
        cmd += ["--work-tree", work_tree]
    e = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", LC_ALL="C")
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        e.pop(k, None)
    e.update(env or {})
    r = subprocess.run(cmd + args, cwd=cwd, env=e, input=inp, capture_output=True, text=text, timeout=timeout)
    if r.returncode != 0:
        raise Problem((r.stderr if text else r.stderr.decode("utf-8", "replace")).strip() or "git 出错")
    return r.stdout


def _toplevel(root):
    try:
        top = _git(["rev-parse", "--show-toplevel"], cwd=root, timeout=10).strip()
    except (Problem, OSError, subprocess.SubprocessError):
        return None
    return os.path.realpath(top) if top else None


def _too_big(root):
    """不在 git 仓库里的目录：文件太多、太大，或者数不完。"""
    n, size, deadline = 0, 0, time.monotonic() + SCAN_SECONDS
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
        n += len(files)
        for f in files:
            try:
                size += os.lstat(os.path.join(d, f)).st_size
            except OSError:
                pass
        if n > MAX_FILES or size > MAX_BYTES or time.monotonic() > deadline:
            return True
    return False


def where(root):
    """这个目录怎么拍：{kind: git|own, root, top, git_dir, prefix}；不拍返回 None。"""
    root = os.path.realpath(root)
    home, mine = os.path.realpath(os.path.expanduser("~")), os.path.realpath(registry.HOME)
    if not os.path.isdir(root) or root in (home, "/") or mine == root or mine.startswith(root + os.sep):
        return None                       # 主目录、根目录、装着 ccim 自己数据的目录不拍
    top = _toplevel(root)
    if top and top not in (home, "/"):
        try:
            gd = _git(["rev-parse", "--absolute-git-dir"], cwd=root, timeout=10).strip()
        except (Problem, OSError, subprocess.SubprocessError):
            return None
        prefix = os.path.relpath(root, top)
        return {"kind": "git", "root": root, "top": top, "git_dir": gd, "prefix": "" if prefix == "." else prefix}
    if _too_big(root):
        return None
    gd = os.path.join(_home(), hashlib.sha1(root.encode()).hexdigest()[:16], "git")
    if not os.path.isdir(gd):
        os.makedirs(os.path.dirname(gd), exist_ok=True)
        _git(["init", "-q", "--bare", gd])
        _git(["config", "gc.auto", "0"], git_dir=gd)
        with open(os.path.join(os.path.dirname(gd), "root"), "w") as f:
            f.write(root)
    os.makedirs(os.path.join(gd, "info"), exist_ok=True)
    with open(os.path.join(gd, "info", "exclude"), "w") as f:
        f.write("\n".join(EXCLUDE) + "\n")
    return {"kind": "own", "root": root, "top": root, "git_dir": gd, "prefix": ""}


def _pathspec(w):
    spec = [w["prefix"] or "."]
    if w["kind"] == "git":                # 仓库自己的 .gitignore 照常生效；再排除几种易变文件
        spec += [":(exclude,glob)" + (w["prefix"] + "/" if w["prefix"] else "") + "**/" + p.rstrip("/") + ("/**" if p.endswith("/") else "")
                 for p in EXCLUDE]
    return spec


def snap(w):
    """拍一次：返回树对象编号。"""
    fd, idx = tempfile.mkstemp(prefix="ccim-snap-", suffix=".index")
    os.close(fd)
    try:
        if w["kind"] == "git":
            real = os.path.join(w["git_dir"], "index")
            if os.path.isfile(real):
                shutil.copyfile(real, idx)          # 借仓库 index 里的文件状态缓存，大仓库也快；拷贝，不动原来的
            else:
                os.remove(idx)
            env, kw = {"GIT_INDEX_FILE": idx}, {"cwd": w["top"]}
        else:
            os.remove(idx)
            env, kw = {"GIT_INDEX_FILE": idx}, {"git_dir": w["git_dir"], "work_tree": w["root"], "cwd": w["root"]}
        _git(["add", "-A", "--ignore-errors", "--"] + _pathspec(w), env=env, **kw)
        return _git(["write-tree"], env=env, **kw).strip()
    finally:
        try:
            os.remove(idx)
        except OSError:
            pass


def _kw(w):
    return {"cwd": w["top"]} if w["kind"] == "git" else {"git_dir": w["git_dir"]}


def changes(w, a, b):
    """两次快照之间改了哪些文件：[{path, status: A/M/D}]，path 是绝对路径。只算工作目录里的。"""
    out = _git(["diff-tree", "-r", "--no-renames", "--name-status", "-z", a, b, "--"] + ([w["prefix"]] if w["prefix"] else []), **_kw(w))
    parts, rows = out.split("\0"), []
    for i in range(0, len(parts) - 1, 2):
        st, p = parts[i], parts[i + 1]
        if st[:1] in "AMDT":
            rows.append({"path": os.path.join(w["top"], p), "status": "M" if st[:1] == "T" else st[:1]})
    return rows


def _rel(w, path):
    p = os.path.realpath(path) if os.path.exists(path) else os.path.abspath(path)
    rel = os.path.relpath(p, w["top"])
    if rel.startswith(".."):
        raise Problem("这个文件不在工作目录里。")
    return rel


def _blob(w, tree, rel):
    try:
        return _git(["cat-file", "blob", f"{tree}:{rel}"], text=False, **_kw(w))
    except Problem:
        return None


def _hash(w, path):
    try:
        return _git(["hash-object", "--no-filters", "--", path], **_kw(w)).strip()
    except Problem:
        return None


def _tree_hash(w, tree, rel):
    try:
        return _git(["rev-parse", f"{tree}:{rel}"], **_kw(w)).strip()
    except Problem:
        return None


def _text(data):
    if data is None:
        return None
    if b"\0" in data[:8000]:
        return False                      # 二进制
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return False


# ---------- 每个对话的快照记录 ----------

def _file(chat):
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in str(chat))[:80]
    return os.path.join(_home(), "turns", safe + ".json")


def _load(chat):
    try:
        with open(_file(chat), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def _save(chat, rows):
    p = _file(chat)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    cut = time.time() - KEEP_DAYS * 86400
    rows = [r for r in rows if r.get("t1", r.get("t0", 0)) >= cut][-KEEP_TURNS:]
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False)
    os.replace(tmp, p)


def begin(root):
    """一轮开始前：拍「之前」。不拍的目录返回 None。"""
    w = where(root)
    if not w:
        return None
    return {"w": w, "before": snap(w), "t0": time.time()}


def finish(chat, pending, mixed=False):
    """一轮结束：拍「之后」，有改动就记下来，返回 {turn, files}；没改动返回 None。"""
    w = pending["w"]
    after = snap(w)
    if after == pending["before"]:
        return None
    files = changes(w, pending["before"], after)
    if not files:
        return None
    tid = uuid.uuid4().hex[:12]
    rec = {"turn": tid, "w": w, "before": pending["before"], "after": after, "t0": pending["t0"], "t1": time.time(),
           "files": files}
    if mixed:
        rec["mixed"] = True
    with _lock:
        rows = _load(chat)
        rows.append(rec)
        _save(chat, rows)
    return {"turn": tid, "files": files, "mixed": bool(mixed)}


def _get(chat, turn):
    for r in _load(chat):
        if r.get("turn") == turn:
            return r
    raise Problem("找不到这一轮的改动记录，可能已经过期。")


def diff(chat, turn):
    """这一轮改了什么：{files: [{path, status, before, after, binary, big}]}，before/after 是文本内容（新建的没有 before）。"""
    r = _get(chat, turn)
    w, out = r["w"], []
    for f in r["files"]:
        rel = os.path.relpath(f["path"], w["top"])
        a = _blob(w, r["before"], rel) if f["status"] != "A" else None
        b = _blob(w, r["after"], rel) if f["status"] != "D" else None
        row = {"path": f["path"], "status": f["status"]}
        if (a and len(a) > MAX_DIFF) or (b and len(b) > MAX_DIFF):
            row["big"] = True
        else:
            ta, tb = _text(a), _text(b)
            if ta is False or tb is False:
                row["binary"] = True
            else:
                row["before"], row["after"] = ta, tb
        out.append(row)
    return {"turn": turn, "files": out, "mixed": bool(r.get("mixed")), "root": w["root"]}


def revert(chat, turn, files=None, force=False, dry_run=False):
    """把这一轮改过的文件恢复到这一轮开始前。之后又被改过的算冲突，force 才覆盖。
    返回 {restore: [路径], conflicts: [路径], done: bool}。"""
    r = _get(chat, turn)
    w = r["w"]
    pick = {os.path.realpath(p) if os.path.exists(p) else os.path.abspath(p) for p in files} if files else None
    restore, conflicts = [], []
    for f in r["files"]:
        p = f["path"]
        if pick is not None and p not in pick and os.path.realpath(p) not in pick:
            continue
        rel = os.path.relpath(p, w["top"])
        want_after = _tree_hash(w, r["after"], rel) if f["status"] != "D" else None
        now = _hash(w, p) if os.path.isfile(p) else None
        if now != want_after:
            conflicts.append(p)
        restore.append(p)
    if dry_run or (conflicts and not force):
        return {"restore": restore, "conflicts": conflicts, "done": False}
    for p in restore:
        rel = os.path.relpath(p, w["top"])
        f = next(x for x in r["files"] if x["path"] == p)
        if f["status"] == "A":            # 这一轮新建的：删掉
            try:
                os.remove(p)
            except FileNotFoundError:
                pass
            continue
        data = _blob(w, r["before"], rel)
        if data is None:
            continue
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as fh:
            fh.write(data)
    with _lock:
        rows = _load(chat)
        for x in rows:
            if x.get("turn") == turn:
                x.setdefault("reverted", []).extend(restore)
        _save(chat, rows)
    return {"restore": restore, "conflicts": conflicts, "done": True}


def reverted(chat):
    """撤销过的轮次（改过的文件全都恢复了）。"""
    return {r["turn"] for r in _load(chat) if r.get("reverted") and
            {f["path"] for f in r.get("files") or []} <= set(r["reverted"])}


def cleanup():
    """清过期的：快照记录按天数、轮数（写的时候已经清），外置 git-dir 里没人用的对象、整个目录都没记录了的删掉。"""
    base = _home()
    if not os.path.isdir(base):
        return
    for name in os.listdir(base):
        gd = os.path.join(base, name, "git")
        if not os.path.isdir(gd):
            continue
        try:
            _git(["prune", f"--expire={KEEP_DAYS}.days.ago"], git_dir=gd, timeout=120)
        except (Problem, OSError, subprocess.SubprocessError):
            pass
