"""每一轮的文件改动：开始前、答完后各给工作目录拍一次快照，用来对比和撤销这一轮的改动（#617）。

快照用 git 的树对象记：
- 工作目录在 git 仓库里：用一份临时 index（GIT_INDEX_FILE，先复制仓库的 index 借它的文件状态缓存）`add -A` 再 `write-tree`。
  拍完这份 index 留着，下一轮校验通过就接着用（#837）。
  只往仓库里写对象，不动分支、暂存区、提交记录、stash。只拍工作目录这一棵子树。
- 不在 git 仓库里：在 ~/.ccim/snapshots/<目录摘要>/ 下建一个外置的 git-dir，work-tree 指向工作目录，做同样的事。
主目录、根目录、文件太多或太大的目录不拍。快照记录存在 ~/.ccim/snapshots/turns/<对话>.json，按天数和轮数清理。
外置 git-dir 里单个超过 BIG_FILE 的文件不拍（视频、压缩包之类，#1024），这些文件这一轮的改动不能撤销。
用户在这台电脑上打开「快照总量上限」后（全局设置 snap_limit），~/.ccim/snapshots 加起来超过 MAX_TOTAL 时从最旧的记录开始删，
最近 MIN_KEEP_DAYS 天的留着；拍的目录确实已经删掉的外置 git-dir 也整份删掉。没打开就只按天数、轮数清。
"""
import hashlib, json, os, shutil, subprocess, tempfile, threading, time, uuid

from . import registry

MAX_FILES = 20000                         # 不在 git 仓库里的目录：文件超过这么多不拍
MAX_BYTES = 500 << 20                     # 或者加起来超过这么大
SCAN_SECONDS = 2.0                        # 数文件最多花这么久，超时就当太大
GIT_TIMEOUT = 30                          # 一次 git 命令最多等这么久
KEEP_DAYS = 10                            # 快照记录留几天（外置 git-dir 里的对象也按这个清）
KEEP_TURNS = 60                           # 每个对话最多留几轮
KEEP_INDEX_DAYS = 2                       # 留着接着用的 index 多久没用就删
MAX_DIFF = 400 << 10                      # 一个文件的对比超过这么大就不给内容
BIG_FILE = 20 << 20                       # 不在 git 仓库里的目录：单个文件超过这么大不拍，也不算进 MAX_BYTES（#1024）
MAX_TOTAL = 2 << 30                       # ~/.ccim/snapshots 加起来最多这么大
MIN_KEEP_DAYS = 1                         # 超了也留着最近这么多天的记录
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


def _scan(root):
    """不在 git 仓库里的目录：(太多、太大或数不完, [超过 BIG_FILE 的文件的相对路径])。大文件不算进总大小。"""
    n, size, deadline, big = 0, 0, time.monotonic() + SCAN_SECONDS, []
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
        n += len(files)
        for f in files:
            try:
                st = os.lstat(os.path.join(d, f))
            except OSError:
                continue
            if st.st_size > BIG_FILE:
                big.append(os.path.relpath(os.path.join(d, f), root))
            else:
                size += st.st_size
        if n > MAX_FILES or size > MAX_BYTES or time.monotonic() > deadline:
            return True, big
    return False, big


def _too_big(root):
    return _scan(root)[0]


def _glob_escape(rel):
    """相对路径写成排除规则里的一行：只认这一个文件。"""
    out = "".join("\\" + c if c in "*?[]\\!#" else c for c in rel.replace(os.sep, "/"))
    if out.endswith(" "):
        out = out[:-1] + "\\ "
    return "/" + out


def _write_exclude(gd, big=()):
    """外置 git-dir 的排除规则：易变文件加上这次数到的大文件。内容没变不重写。"""
    os.makedirs(os.path.join(gd, "info"), exist_ok=True)
    text = "\n".join(EXCLUDE + [_glob_escape(b) for b in sorted(big)]) + "\n"
    p = os.path.join(gd, "info", "exclude")
    try:
        with open(p, encoding="utf-8") as f:
            if f.read() == text:
                return
    except OSError:
        pass
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)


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
    too, big = _scan(root)
    if too:
        return None
    gd = os.path.join(_home(), hashlib.sha1(root.encode()).hexdigest()[:16], "git")
    if not os.path.isdir(gd):
        os.makedirs(os.path.dirname(gd), exist_ok=True)
        _git(["init", "-q", "--bare", gd])
        _git(["config", "gc.auto", "0"], git_dir=gd)
        with open(os.path.join(os.path.dirname(gd), "root"), "w") as f:
            f.write(root)
    _write_exclude(gd, big)
    return {"kind": "own", "root": root, "top": root, "git_dir": gd, "prefix": "", "_big": big}


def _pathspec(w):
    spec = [w["prefix"] or "."]
    if w["kind"] == "git":                # 仓库自己的 .gitignore 照常生效；再排除几种易变文件
        spec += [":(exclude,glob)" + (w["prefix"] + "/" if w["prefix"] else "") + "**/" + p.rstrip("/") + ("/**" if p.endswith("/") else "")
                 for p in EXCLUDE]
    return spec


def _fresh(w, idx):
    """现在的做法：仓库 index 复制一份（外置 git-dir 从空的开始）。"""
    real = os.path.join(w["git_dir"], "index") if w["kind"] == "git" else None
    if real and os.path.isfile(real):
        shutil.copy2(real, idx)           # 借仓库 index 里的文件状态缓存；连修改时间一起拷，git 判断「刚改过、不能信」的文件要用
    elif os.path.exists(idx):
        os.remove(idx)


def _env(w, idx):
    if w["kind"] == "git":
        return {"GIT_INDEX_FILE": idx}, {"cwd": w["top"]}
    return {"GIT_INDEX_FILE": idx}, {"git_dir": w["git_dir"], "work_tree": w["root"], "cwd": w["root"]}


def _keep_dir(w):
    key = (w["kind"] + "\0" + w["git_dir"] + "\0" + w["root"]).encode()
    return os.path.join(_home(), "index", hashlib.sha1(key).hexdigest()[:16])


def _digest(*parts):
    h = hashlib.sha1()
    for p in parts:
        h.update(p if isinstance(p, bytes) else str(p).encode())
        h.update(b"\0")
    return h.hexdigest()


def _key(w, prev=None):
    """留着的 index 能不能接着用，看这些有没有变：HEAD、仓库 index 的内容、git 配置、排除规则。
    仓库 index 先看文件状态，没变就不用再读内容（git status 会刷新它，内容没变的话照样能用）。"""
    run = (lambda a: _git(a, git_dir=w["git_dir"], text=False)) if w["kind"] == "own" else \
          (lambda a: _git(a, cwd=w["top"], text=False))
    k = {"v": 1, "kind": w["kind"], "root": w["root"], "top": w["top"], "git_dir": w["git_dir"], "prefix": w["prefix"],
         "exclude": EXCLUDE, "config": _digest(run(["config", "-l", "-z"]))}
    if w["kind"] == "git":
        try:
            k["head"] = run(["rev-parse", "-q", "--verify", "HEAD"]).decode().strip()
        except Problem:
            k["head"] = ""
        real = os.path.join(w["git_dir"], "index")
        try:
            st = os.stat(real)
            k["istat"] = [st.st_mtime_ns, st.st_size, st.st_ino]
        except FileNotFoundError:
            k["istat"] = None
        if prev and prev.get("istat") == k["istat"] and prev.get("index"):
            k["index"] = prev["index"]
        else:
            k["index"] = _digest(run(["ls-files", "-s", "-z"])) if k["istat"] else ""
    return k


def _meta_key(meta):
    return {k: v for k, v in meta.items() if k not in ("id", "tree")}


def _same(a, b):
    return {x: y for x, y in a.items() if x != "istat"} == {x: y for x, y in b.items() if x != "istat"}


def _claim(w, idx):
    """把留着的 index 拿过来（改名，同一时间只有一个人拿得到）。拿到且还能用返回它的记录，否则 None。"""
    d = _keep_dir(w)
    mine = os.path.join(d, "meta." + uuid.uuid4().hex)
    try:
        os.rename(os.path.join(d, "meta.json"), mine)
    except OSError:
        return None                       # 没有，或者被别的对话先拿走了
    try:
        with open(mine, encoding="utf-8") as f:
            meta = json.load(f)
        os.rename(os.path.join(d, "index." + meta["id"]), idx)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    finally:
        try:
            os.remove(mine)
        except OSError:
            pass
    return meta


def _drop_ignored(w, env, kw):
    """上一轮加进来、现在被忽略了的文件：git add -A 不会去掉已经在 index 里的，要先删，结果才和重新拍一样。
    仓库 index 里本来就有的（被忽略也照样跟踪）留着。"""
    spec = _pathspec(w)
    ign = _git(["ls-files", "-c", "-i", "--exclude-standard", "-z", "--"] + spec, env=env, **kw)
    ign = [p for p in ign.split("\0") if p]
    if not ign:
        return
    if w["kind"] == "git":
        own = set(p for p in _git(["ls-files", "-c", "-i", "--exclude-standard", "-z", "--"] + spec, cwd=w["top"]).split("\0") if p)
        ign = [p for p in ign if p not in own]
    if ign:
        _git(["update-index", "--force-remove", "-z", "--stdin"], env=env, inp="\0".join(ign) + "\0", **kw)


def _keep(w, idx, key, tree):
    d = _keep_dir(w)
    try:
        os.makedirs(d, exist_ok=True)
        i = uuid.uuid4().hex
        os.rename(idx, os.path.join(d, "index." + i))
        tmp = os.path.join(d, "meta.tmp." + i)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(dict(key, id=i, tree=tree), f)
        os.replace(tmp, os.path.join(d, "meta.json"))   # 两个对话同时放回来，后放的留下
        cut = time.time() - 60
        for n in os.listdir(d):           # 没人认的 index 删掉；正在拍的临时 index 叫 tmp.*，不在这里删
            if n.startswith(("index.", "meta.")) and n not in ("index." + i, "meta.json"):
                p = os.path.join(d, n)
                try:
                    if os.path.getmtime(p) < cut:
                        os.remove(p)
                except OSError:
                    pass
    except OSError:
        pass


def _add(w, env, kw):
    _git(["add", "-A", "--ignore-errors", "--"] + _pathspec(w), env=env, **kw)
    return _git(["write-tree"], env=env, **kw).strip()


def snap(w, reuse=True, scan=True):
    """拍一次：返回树对象编号。
    上一轮拍完的 index 留着（~/.ccim/snapshots/index/），这一轮校验通过就接着用：git 按大小和修改时间跳过没改的文件，
    没被 git 跟踪的文件（不在仓库 index 里）也不用每次重读。校验不过、用的时候出错，就照原来的做法重新拍。
    外置 git-dir 拍之前重新数一遍大文件（这一轮里新做出来的也不拍）；scan=False 是刚数过（where 里）。"""
    if scan and w["kind"] == "own":
        _write_exclude(w["git_dir"], _scan(w["root"])[1])
    d = _keep_dir(w)                      # 临时 index 和留着的放一起，改名不跨磁盘
    try:
        os.makedirs(d, exist_ok=True)
        fd, idx = tempfile.mkstemp(prefix="tmp.", suffix=".index", dir=d)
    except OSError:
        fd, idx = tempfile.mkstemp(prefix="ccim-snap-", suffix=".index")
    os.close(fd)
    env, kw = _env(w, idx)
    try:
        key = meta = None
        if reuse:
            meta = _claim(w, idx)
            try:
                key = _key(w, meta)
            except (Problem, OSError, subprocess.SubprocessError):
                key = None
        tree = None
        if meta and key and _same(_meta_key(meta), key):
            try:
                _drop_ignored(w, env, kw)
                tree = _add(w, env, kw)
            except (Problem, OSError, subprocess.SubprocessError):
                tree = None               # 这份 index 坏了：重新拍
        if tree is None:
            _fresh(w, idx)
            tree = _add(w, env, kw)
        if key:
            _keep(w, idx, key, tree)
        return tree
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
        if st[:1] == "D" and w["kind"] == "own" and _big_now(os.path.join(w["top"], p)):
            continue                      # 变成大文件、不拍了的：不算删掉，撤销时也不去动它
        if st[:1] in "AMDT":
            rows.append({"path": os.path.join(w["top"], p), "status": "M" if st[:1] == "T" else st[:1]})
    return rows


def _big_now(path):
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return st.st_size > BIG_FILE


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


def _has(w, tree, rel):
    try:
        _git(["cat-file", "-e", f"{tree}:{rel}"], **_kw(w))
        return True
    except Problem:
        return False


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


def _trim(rows):
    """没过期的记录：按天数和轮数。读、写、清理都按这个算（#918）。"""
    cut = time.time() - KEEP_DAYS * 86400
    return [r for r in rows if r.get("t1", r.get("t0", 0)) >= cut][-KEEP_TURNS:]


def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return _trim(json.load(f))
    except (OSError, ValueError, TypeError, AttributeError):
        return []


def _load(chat):
    return _read(_file(chat))


def _save(chat, rows):
    p = _file(chat)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(_trim(rows), f, ensure_ascii=False)
    os.replace(tmp, p)


def begin(root):
    """一轮开始前：拍「之前」。不拍的目录返回 None。"""
    w = where(root)
    if not w:
        return None
    big = w.pop("_big", None)
    return {"w": w, "before": snap(w, scan=False), "t0": time.time(), "big": big or []}


def finish(chat, pending, mixed=False):
    """一轮结束：拍「之后」，有改动就记下来，返回 {turn, files}；没改动返回 None。"""
    w = pending["w"]
    after = snap(w)
    if after == pending["before"]:
        return None
    files = changes(w, pending["before"], after)
    if pending.get("big"):                # 开始前是大文件（没拍）、这一轮变小了的：不算新建，撤销时不能把它删掉
        was = {os.path.join(w["top"], b) for b in pending["big"]}
        files = [f for f in files if not (f["status"] == "A" and f["path"] in was)]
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
    restore, conflicts, lost = [], [], []
    for f in r["files"]:
        p = f["path"]
        if pick is not None and p not in pick and os.path.realpath(p) not in pick:
            continue
        rel = os.path.relpath(p, w["top"])
        if f["status"] != "A" and not _has(w, r["before"], rel):
            lost.append(p)
        want_after = _tree_hash(w, r["after"], rel) if f["status"] != "D" else None
        now = _hash(w, p) if os.path.isfile(p) else None
        if now != want_after:
            conflicts.append(p)
        restore.append(p)
    if lost:                              # 开始前的内容读不到了（#918）：一个文件都不动，也不记成撤销过
        raise Problem(_lost(lost))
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
            raise Problem(_lost([p]))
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


def _lost(paths):
    names = "、".join(os.path.basename(p) for p in paths[:3]) + (f" 等 {len(paths)} 个文件" if len(paths) > 3 else "")
    return f"这一轮开始前的内容已经不在了，没法撤销：{names}"


def reverted(chat):
    """撤销过的轮次（改过的文件全都恢复了）。"""
    return {r["turn"] for r in _load(chat) if r.get("reverted") and
            {f["path"] for f in r.get("files") or []} <= set(r["reverted"])}


def _live():
    """还在用的树：外置 git-dir → {树}。没过期的快照记录引用的，加上每个目录最近一次拍的（正在做的那一轮的「之前」还没进记录）。"""
    live, base = {}, _home()

    def files(sub, name=None):
        d = os.path.join(base, sub)
        for n in os.listdir(d) if os.path.isdir(d) else []:
            yield os.path.join(d, n, name) if name else os.path.join(d, n)

    for path in files("turns"):
        for r in _read(path):
            w = r.get("w") or {}
            if w.get("kind") == "own" and w.get("git_dir"):
                live.setdefault(os.path.realpath(w["git_dir"]), set()).update(t for t in (r.get("before"), r.get("after")) if t)
    for path in files("index", "meta.json"):
        try:
            with open(path, encoding="utf-8") as f:
                m = json.load(f)
            if m.get("kind") == "own" and m.get("git_dir") and m.get("tree"):
                live.setdefault(os.path.realpath(m["git_dir"]), set()).add(m["tree"])
        except (OSError, ValueError, AttributeError):
            pass
    return live


def _pin(gd, trees):
    """还在用的树挂上引用（refs/keep/<树>），不再用的摘掉：prune 只清没有引用的，不看它存了多久（#918）。"""
    have = {r.rsplit("/", 1)[-1] for r in _git(["for-each-ref", "--format=%(refname)", "refs/keep/"], git_dir=gd).split()}
    new = sorted(trees - have)
    if new:                               # 已经不在的挂不上，整批会失败：先筛一遍
        out = _git(["cat-file", "--batch-check=%(objectname) %(objecttype)"], git_dir=gd, inp="\n".join(new) + "\n")
        new = [x.split()[0] for x in out.splitlines() if x.endswith(" tree")]
    cmds = [f"create refs/keep/{t} {t}" for t in new] + [f"delete refs/keep/{t}" for t in sorted(have - trees)]
    if cmds:
        _git(["update-ref", "--stdin"], git_dir=gd, inp="\n".join(cmds) + "\n")


def _drop_tmp(gd):
    """写对象写到一半被打断留下的临时文件（tmp_obj_*）：超过一小时的删掉。"""
    cut, objs = time.time() - 3600, os.path.join(gd, "objects")
    for sub in os.listdir(objs) if os.path.isdir(objs) else []:
        d = os.path.join(objs, sub)
        for n in os.listdir(d) if os.path.isdir(d) else []:
            p = os.path.join(d, n)
            try:
                if n.startswith("tmp_") and os.path.getmtime(p) < cut:
                    os.remove(p)
            except OSError:
                pass


def cleanup():
    """清过期的：外置 git-dir 里没有记录在用、又放了够久的对象，中断留下的临时文件，很久没用的 index；
    拍的目录已经不在、也没有记录在用的外置 git-dir 整个删掉；加起来还超过 MAX_TOTAL 就从最旧的记录开始删（#1024）。
    快照记录本身按天数、轮数算，过期的读的时候就不算了。"""
    base = _home()
    if not os.path.isdir(base):
        return
    on = limit_on()
    live = _live()
    for name in os.listdir(base):
        gd = os.path.join(base, name, "git")
        if not os.path.isdir(gd):
            continue
        trees = live.get(os.path.realpath(gd), set())
        if not trees and on and _root_gone(os.path.dirname(gd)):
            shutil.rmtree(os.path.dirname(gd), ignore_errors=True)
            continue
        try:
            _pin(gd, trees)
            _git(["prune", f"--expire={KEEP_DAYS}.days.ago"], git_dir=gd, timeout=120)
        except (Problem, OSError, subprocess.SubprocessError):
            pass
        _drop_tmp(gd)
    idx = os.path.join(base, "index")
    cut = time.time() - KEEP_INDEX_DAYS * 86400
    for name in os.listdir(idx) if os.path.isdir(idx) else []:
        d = os.path.join(idx, name)
        try:
            if max([os.path.getmtime(os.path.join(d, n)) for n in os.listdir(d)] or [0]) < cut:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass
    if on:
        _shrink()


def limit_on():
    """这台电脑打开了快照总量上限（网页「ccim 占用」里打开）。"""
    return registry.global_config().get("snap_limit") == "on"


def _root_of(d):
    try:
        with open(os.path.join(d, "root"), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _root_gone(d):
    """拍的目录确实删掉了。认不出拍的是哪儿、外接盘没接上、上一级也不在、没权限看，都当还在。"""
    root = _root_of(d)
    if not root or not os.path.isabs(root):
        return False
    parts = root.split(os.sep)
    if len(parts) > 2 and parts[1] == "Volumes" and not os.path.ismount(os.sep.join(parts[:3])):
        return False
    parent = os.path.dirname(root)
    if not os.path.isdir(parent) or not os.access(parent, os.R_OK | os.X_OK):
        return False
    try:
        os.lstat(root)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def size():
    """~/.ccim/snapshots 占了多少（字节）。"""
    total = 0
    for d, _, files in os.walk(_home()):
        for f in files:
            try:
                total += os.lstat(os.path.join(d, f)).st_blocks * 512
            except OSError:
                pass
    return total


def _shrink(limit=None):
    """加起来超过上限：外置 git-dir 的记录从旧往新删（最近 MIN_KEEP_DAYS 天的留着），删一批清一次，降到上限以下为止。
    在仓库里的目录对象存在仓库自己的 .git 里，不占这里，记录不动。正在拍的对象不到一小时，不会被清。"""
    limit = MAX_TOTAL if limit is None else limit
    if size() <= limit:
        return
    base = _home()
    turns = os.path.join(base, "turns")
    for days in [d for d in (7, 5, 3, 2) if d < KEEP_DAYS and d > MIN_KEEP_DAYS] + [MIN_KEEP_DAYS]:
        cut = time.time() - days * 86400
        with _lock:
            for n in os.listdir(turns) if os.path.isdir(turns) else []:
                p = os.path.join(turns, n)
                rows = _read(p)
                keep = [r for r in rows if (r.get("w") or {}).get("kind") != "own" or r.get("t1", r.get("t0", 0)) >= cut]
                if len(keep) != len(rows):
                    tmp = p + ".tmp"
                    try:
                        with open(tmp, "w", encoding="utf-8") as f:
                            json.dump(keep, f, ensure_ascii=False)
                        os.replace(tmp, p)
                    except OSError:
                        pass
        live = _live()
        for name in os.listdir(base):
            gd = os.path.join(base, name, "git")
            if not os.path.isdir(gd):
                continue
            try:
                _pin(gd, live.get(os.path.realpath(gd), set()))
                _git(["prune", "--expire=1.hour.ago"], git_dir=gd, timeout=300)
            except (Problem, OSError, subprocess.SubprocessError):
                pass
        if size() <= limit:
            return


def preview():
    """打开总量上限会动到什么（给网页确认用）：现在多大、上限、超没超；超了最多删多少轮（最近 MIN_KEEP_DAYS 天的不删）、涉及几个对话；
    拍的目录已经删掉、会整份删掉的有几份、多大。"""
    base = _home()
    total = size() if os.path.isdir(base) else 0
    cut = time.time() - MIN_KEEP_DAYS * 86400
    turns, chats, oldest = 0, set(), None
    tdir = os.path.join(base, "turns")
    for n in os.listdir(tdir) if os.path.isdir(tdir) else []:
        for r in _read(os.path.join(tdir, n)):
            if (r.get("w") or {}).get("kind") == "own" and r.get("t1", r.get("t0", 0)) < cut:
                turns += 1
                chats.add(n)
                t = r.get("t1", r.get("t0", 0))
                oldest = t if oldest is None else min(oldest, t)
    live = _live()
    gone, gone_size = 0, 0
    for name in os.listdir(base) if os.path.isdir(base) else []:
        d = os.path.join(base, name)
        gd = os.path.join(d, "git")
        if os.path.isdir(gd) and not live.get(os.path.realpath(gd)) and _root_gone(d):
            gone += 1
            for x, _, files in os.walk(d):
                for f in files:
                    try:
                        gone_size += os.lstat(os.path.join(x, f)).st_blocks * 512
                    except OSError:
                        pass
    over = total > MAX_TOTAL
    return {"on": limit_on(), "size": total, "limit": MAX_TOTAL, "keep_hours": MIN_KEEP_DAYS * 24, "over": over,
            "turns": turns if over else 0, "chats": len(chats) if over else 0, "oldest": oldest if over else None,
            "gone": gone, "gone_size": gone_size}
