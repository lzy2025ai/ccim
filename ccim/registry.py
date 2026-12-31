"""已配对项目的登记表。

~/.ccim/registry.json：{项目绝对路径: {channel, app_id, bot_name, owner_open_id, domain, group, paired_at, ...}}
~/.ccim/projects/<key>/：这个项目的运行状态（pid、日志、各聊天的会话编号）
App Secret 存进 macOS 钥匙串（服务名 ccim，账户名 app_id），不落盘。
"""
import contextlib, fcntl, hashlib, json, marshal, os, subprocess, tempfile, threading, time

HOME = os.path.expanduser("~/.ccim")
ACP_BASES = ("kimi", "agy", "hermes", "pi", "openclaw")   # 走 ACP 的（acp.py，#703）
BASES = ("claude", "codex", "dsh") + ACP_BASES   # Agent 能用的底座
BASE_NAMES = {"claude": "Claude Code", "codex": "Codex", "dsh": "DeepSeek Harness", "kimi": "Kimi Code",
              "agy": "Antigravity", "hermes": "Hermes", "pi": "Pi", "openclaw": "OpenClaw"}


def base_name(base):
    return BASE_NAMES.get(base or "claude", "Claude Code")


def sid_key(base):
    """状态里存这个底座对话编号的键（和 Chat.SID_KEY 一致）。"""
    if base in ACP_BASES:
        return f"{base}_session_id"
    return {"codex": "codex_session_id", "dsh": "dsh_session_id"}.get(base, "session_id")


REG = os.path.join(HOME, "registry.json")
KEYCHAIN_SERVICE = "ccim"


def key(path):
    keys = getattr(_snap, "keys", None)       # 一次请求里同一个路径只解析一遍（#440）
    if keys is None:
        return hashlib.sha1(os.path.realpath(path).encode()).hexdigest()[:12]
    if path not in keys:
        keys[path] = hashlib.sha1(os.path.realpath(path).encode()).hexdigest()[:12]
    return keys[path]


def pdir(path):
    d = os.path.join(HOME, "projects", key(path))
    if not os.path.isdir(d):                  # 生成整体状态时要调几百次：先看一眼，比每次都去建目录便宜（#264）
        os.makedirs(d, exist_ok=True)
    return d


@contextlib.contextmanager
def _locked():
    os.makedirs(HOME, exist_ok=True)
    with open(os.path.join(HOME, ".lock"), "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


# ---------- 一次请求里同一个文件只读一遍 ----------
# /api/state 要为每个对话、每个 Agent 查好几遍 state.json、agents.json 这些文件，每次都从头读、从头解析，
# 对话一多就要好几秒。在 snapshot() 里，文件没变（修改时间、大小、inode 都一样）就用这次请求里已经读过的。
# 读出来的东西在这次请求里共用，所以只给不改数据的接口用；要改了再写回去的地方照旧现读（_read、write_state、set_global）。

_snap = threading.local()


@contextlib.contextmanager
def snapshot():
    outer = getattr(_snap, "files", None) is not None
    if not outer:
        _snap.files, _snap.keys, _snap.peek = {}, {}, {}
    try:
        yield
    finally:
        if not outer:
            _snap.files = _snap.keys = _snap.peek = None


def _json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_json(path):
    """读一个 JSON 文件，读不了抛 OSError / ValueError。在 snapshot() 里同一个文件没变就不重读。"""
    return load_file(path, _json)


def load_file(path, parse):
    """parse(path) 读出来的内容；在 snapshot() 里同一个文件没变就不重读（JSON 以外的配置文件也用，#264）。"""
    files = getattr(_snap, "files", None)
    if files is None:
        return parse(path)
    st = os.stat(path)
    stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
    hit = files.get(path)
    if hit and hit[0] == stamp:
        return hit[1]
    data = parse(path)
    files[path] = (stamp, data)
    return data


def _load(path):
    try:
        return load_json(path)
    except (OSError, ValueError):
        return {}


def _read():
    try:
        with open(REG, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _write(data):
    os.makedirs(HOME, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=HOME, prefix=".registry.", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, REG)


def all_projects():
    return _load(REG)


def get(path):
    return _load(REG).get(os.path.realpath(path))


def put(path, entry):
    with _locked():
        data = _read()
        data[os.path.realpath(path)] = entry
        _write(data)


def update(path, **changes):
    with _locked():
        data = _read()
        p = os.path.realpath(path)
        if p not in data:
            raise KeyError(path)
        data[p].update(changes)
        _write(data)
        return data[p]


def mutate(path, fn):
    """在锁里改一条登记：fn(条目) 原地修改。几个进程同时改同一个微信号的 projects 时不会互相覆盖。"""
    with _locked():
        data = _read()
        p = os.path.realpath(path)
        if p not in data:
            raise KeyError(path)
        fn(data[p])
        _write(data)
        return data[p]


def remove(path):
    with _locked():
        data = _read()
        entry = data.pop(os.path.realpath(path), None)
        _write(data)
        return entry


def find(name_or_path):
    """按路径、项目名（目录名）或机器人名找已配对的项目，返回 (路径, 条目)。"""
    data = _read()
    if name_or_path is None:
        p = os.path.realpath(os.getcwd())
        return (p, data[p]) if p in data else (p, None)
    p = os.path.realpath(os.path.expanduser(name_or_path))
    if p in data:
        return p, data[p]
    hits = [(k, v) for k, v in data.items() if os.path.basename(k) == name_or_path and v.get("kind") != "weixin"]
    if not hits:
        hits = [(k, v) for k, v in data.items() if v.get("bot_name") == name_or_path]
    if not hits and name_or_path in ("智能体平台", "平台", "网页", "web"):
        hits = [(k, v) for k, v in data.items() if v.get("kind") == "platform"]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        raise SystemExit(f"有 {len(hits)} 个项目都叫 {name_or_path}，请写完整路径：\n" + "\n".join(k for k, _ in hits))
    return p, None


# ---------- 钥匙串 ----------

def set_secret(app_id, secret):
    subprocess.run(["security", "add-generic-password", "-U", "-s", KEYCHAIN_SERVICE, "-a", app_id, "-w", secret],
                   check=True, capture_output=True)


def get_secret(app_id):
    r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", app_id, "-w"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"钥匙串里找不到 {app_id} 的密钥，请重新配对：ccim unpair 后再运行 ccim")
    return r.stdout.strip()


def del_secret(app_id):
    subprocess.run(["security", "delete-generic-password", "-s", KEYCHAIN_SERVICE, "-a", app_id], capture_output=True)


# ---------- 每个项目的运行状态 ----------

def state_path(path):
    return os.path.join(pdir(path), "state.json")


# ---------- 状态文件按版本缓存（#821） ----------
# 对话上千个时 state.json 有八九百 KB，整份解析一次约 20 毫秒，主循环和请求线程一小时要读上千次。
# 解析好的按文件版本（修改时间、大小、inode）留在进程里：文件没变就不重新解析。
# read_state 照旧给一份独立的副本（marshal 复制比解析 JSON 快一倍多），拿去改不影响别人；
# peek_state 直接给缓存里那份，省掉复制，只给保证不改的地方用。

_STATE = {}                                   # 文件路径 → (版本, 解析好的, marshal 编码)
_STATE_LOCK = threading.Lock()
_WRITES = {}                                  # 项目路径 → 本进程写过几次：一次请求里没写过就不用再看文件（#1093）


def _stamp(st):
    return st.st_mtime_ns, st.st_size, st.st_ino


def _state_entry(path):
    """(版本, 解析好的, 编码)；读不了、解析不了抛 OSError / ValueError。版本按打开的那个文件取，换文件的瞬间也对得上。"""
    with open(path, "rb") as f:
        stamp = _stamp(os.fstat(f.fileno()))
        hit = _STATE.get(path)
        if hit and hit[0] == stamp:
            if hit[1] is None:                # 刚写的：要只读的那份时再展开
                hit = (stamp, marshal.loads(hit[2]), hit[2])
                with _STATE_LOCK:
                    if _STATE.get(path) and _STATE[path][0] == stamp:
                        _STATE[path] = hit
            return hit
        raw = f.read()
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("state is not an object")
    entry = (stamp, data, marshal.dumps(data))
    with _STATE_LOCK:
        _STATE[path] = entry
    return entry


def _state_copy(path):
    return marshal.loads(_state_blob(path))


def _state_blob(path):
    """只要编码时不展开只读的那份。"""
    with open(path, "rb") as f:
        stamp = _stamp(os.fstat(f.fileno()))
    hit = _STATE.get(path)
    if hit and hit[0] == stamp:
        return hit[2]
    return _state_entry(path)[2]


def read_state(path):
    """状态文件的一份副本，可以随便改。在 snapshot() 里同一次请求共用一份。"""
    try:
        return load_file(state_path(path), _state_copy)
    except (OSError, ValueError):
        return {}


def peek_state(path):
    """状态文件缓存里的那份，不复制：只读，绝不能改（改了会带给之后所有读的人，直到文件再被写）。
    在 snapshot() 里，本进程没再写过就直接用这次请求里取到的那份：生成列表时每一行都要查，几百行各打开一次文件，
    请求一多，每次打开都要和别的线程排队，一份列表能拖到好几秒（#1093）。别的进程这期间写的，下一次请求看到。"""
    seen, ver = getattr(_snap, "peek", None), _WRITES.get(path, 0)
    hit = seen.get(path) if seen is not None else None
    if hit and hit[0] == ver:
        return hit[1]
    try:
        data = _state_entry(state_path(path))[1]
    except (OSError, ValueError):
        return {}
    if seen is not None:
        seen[path] = (ver, data)
    return data


@contextlib.contextmanager
def _state_locked(path):
    """这个状态文件的写锁（#920）。flock 按「打开的那一次」算，同一个进程里的几个线程、别的进程都要排队；进程没了锁自己就放了。"""
    with open(os.path.join(pdir(path), ".state.lock"), "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def write_state(path, **changes):
    # 写的不止主循环：后台线程、请求线程、负责重启的另一个进程也会写别的字段。
    # 拿到锁再取底稿：不然两处撞在一起，后写的拿着旧的整份内容，会把先写的改动盖回去。
    with _state_locked(path):
        try:
            s = marshal.loads(_state_blob(state_path(path)))   # 文件没变就用缓存当底稿，不重新解析
        except (OSError, ValueError):
            s = {}
        s.update(changes)
        # 在建临时文件之前一次编码，避免在主循环里为每个标点做一次 write。
        data = json.dumps(s, ensure_ascii=False, separators=(",", ":"))
        fd, tmp = tempfile.mkstemp(dir=pdir(path), prefix=".state.", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            stamp = _stamp(os.fstat(f.fileno()))
        dest = state_path(path)
        blob = marshal.dumps(s)               # s 会还给调用的人接着改：缓存里放另一份
        os.replace(tmp, dest)
        with _STATE_LOCK:
            _STATE[dest] = (stamp, None, blob)
            _WRITES[path] = _WRITES.get(path, 0) + 1
    return s


def global_config():
    """ccim config --global 设的全局默认：model / effort 给 Claude Code，codex_model / codex_effort 给 Codex；
    Agent（项目）自己设了的以它为准。"""
    return _load(os.path.join(HOME, "config.json"))


def set_global(**changes):
    with _locked():
        try:
            with open(os.path.join(HOME, "config.json"), encoding="utf-8") as f:
                c = json.load(f)
        except (OSError, ValueError):
            c = {}
        c.update(changes)
        c = {k: v for k, v in c.items() if v}
        fd, tmp = tempfile.mkstemp(dir=HOME, prefix=".config.", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(c, f, ensure_ascii=False, indent=1)
        os.replace(tmp, os.path.join(HOME, "config.json"))
        return c


def all_chats(path):
    """这个项目在各个渠道里的对话：[(在哪, 地址, 记录)]。飞书的记在项目自己的状态里，
    微信的记在各个微信号的状态里（一个微信号管好几个项目）。"""
    path = os.path.realpath(path)
    projects = all_projects()
    entry = projects.get(path) or {}
    where = {"feishu": "飞书"}.get(entry.get("channel"), "飞书")
    out = [(where, k, c) for k, c in (read_state(path).get("chats") or {}).items()]
    for hub, e in projects.items():
        if e.get("kind") == "weixin" and path in (e.get("projects") or {}):
            chats = (read_state(hub).get("chats") or {}).get(path) or {}
            where = "微信" if e.get("bot_name") == "微信" else f"微信「{e.get('bot_name')}」"
            out += [(where, k, c) for k, c in chats.items()]
    return out


# ---------- Claude Code 自己的设置 ----------

# 模型简称 → 具体型号。只在还没从本机 claude 取到时用：型号会出新版本，以它报的为准（aliases()）。
ALIASES = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5",
           "fable": "claude-fable-5-2"}


def aliases():
    """模型简称现在各指向哪个型号（#936）：本机 claude 报的（models.py 每天取一次存在 models.json），没取到的用内置的。
    不同版本的 claude 里同一个简称指向的型号不一样，所以不能写死。"""
    out = dict(ALIASES)
    try:
        for m in load_json(os.path.join(HOME, "models.json")).get("claude") or []:
            if m.get("value") in out and m.get("resolvedModel"):
                out[m["value"]] = m["resolvedModel"].split("[")[0]
    except (OSError, ValueError, AttributeError):
        pass
    return out


def claude_defaults(path):
    """没在 ccim 里单独设置时，Claude Code 会用的模型和思考深度：项目本地设置 > 项目设置 > 全局设置。
    ccim 不传这两个参数，交给 Claude Code 自己按这个顺序取；这里只是读出来给 /status、ccim show 显示。"""
    model = effort = None
    per_model = {}
    for f in (os.path.join(path, ".claude/settings.local.json"), os.path.join(path, ".claude/settings.json"),
              os.path.expanduser("~/.claude/settings.json")):
        try:
            s = load_json(f)
        except (OSError, ValueError):
            continue
        model = model or s.get("model")
        effort = effort or s.get("effortLevel")
        for k, v in (s.get("modelSettings") or {}).items():
            per_model.setdefault(k, (v or {}).get("effortLevel"))
    return model, effort, per_model


def effective(path, model=None, effort=None):
    """实际在用的 (模型, 思考深度, 模型是否单独设置, 思考深度是否单独设置)。"""
    d_model, d_effort, per_model = claude_defaults(path)
    m = model or d_model or "默认"
    base = (m.split("[")[0] if m else "")
    e = effort or per_model.get(aliases().get(base, base)) or d_effort or "默认"
    return m, e, bool(model), bool(effort)


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")
