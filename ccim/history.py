"""把飞书、微信、终端里的对话读成和网页对话一样的记录（user / answer），网页里打开就能看。

Claude Code：~/.claude/projects/<目录>/<session_id>.jsonl（用户说的话、助手的文字和工具调用）。
Codex：~/.codex/sessions/年/月/日/rollout-…-<thread_id>.jsonl，读 event_msg 里 item_completed 的
UserMessage / AgentMessage / CommandExecution；用户消息开头 ccim 加的说明要去掉。
"""
import calendar, glob, hashlib, json, logging, os, re, threading, time, uuid

from . import handoff, registry, translate
from .progress import describe_tool

log = logging.getLogger("ccim.history")

NOTE_END = "有问题直接在回复里问。\n\n"     # 老对话里说明的最后一句，用户的话从它后面开始
NOTE_DONE = "（ccim 的说明到这里，下面是用户的消息）\n\n"   # 现在的说明都以它结尾（codex.CodexChat._opening）


def _ts(iso):
    try:
        return calendar.timegm(time.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, TypeError):
        return None


SYS_BLOCK = re.compile(r"<(system-reminder|task-notification|local-command-stdout|local-command-caveat)>[\s\S]*?</\1>")


def claude(session_id, cwd=None, limit=200):
    path = handoff.transcript_path(session_id, cwd)
    if not path:
        return []
    out = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if not isinstance(r, dict) or r.get("isSidechain") or r.get("type") not in ("user", "assistant"):
                continue
            at = _ts(r.get("timestamp", ""))
            if handoff._is_prompt(r):
                # 系统塞进来的提醒、后台任务通知不是用户说的话，去掉；剩下的整段是标签（斜杠命令等）也跳过
                text = translate.strip(SYS_BLOCK.sub("", handoff._text(r))).strip()
                if not text or (text.startswith("<") and text.endswith(">")):
                    continue
                out.append({"type": "user", "text": text, "files": [], "at": at, "uuid": r.get("uuid")})
                continue
            if r.get("type") != "assistant":
                continue
            if not out or out[-1]["type"] != "answer":
                out.append({"type": "answer", "text": "", "steps": [], "state": "done", "at": at})
            ans = out[-1]
            if r.get("uuid"):
                ans["uuid"] = r["uuid"]                    # 这一轮最后一条回答的编号：从这里分叉
            for b in (r.get("message") or {}).get("content") or []:
                if b.get("type") == "tool_use":
                    d = describe_tool(b.get("name", ""), b.get("input"))
                    if d:
                        ans["steps"].append(d)
                elif b.get("type") == "text" and b.get("text", "").strip():
                    ans["text"] = b["text"].strip()            # 一轮里最后一段文字就是回答
    return out[-limit:]


_UUIDS = {}                                  # 对话记录 → [读到哪, 消息编号（按顺序）, 编号集合]，只读新增的部分
_LOCK = threading.Lock()
_SAVED = {}                                  # 对话记录 → 存到硬盘的那份读到哪
SAVE_STEP = 1 << 20                          # 又读了这么多才重存一次：正在聊的对话一直在长
_TAIL = 64                                   # 存的时候记下读到的地方前面这几个字节，对不上就是文件被改写过
_PARENTS = {}                                # (目录, 哪些对话) → (什么时候算的, 结果)
PARENTS_TTL = 60


def _uuids(path):
    with _LOCK:
        c = _read_uuids(path)
        if c[0] - _SAVED.get(path, 0) >= SAVE_STEP:
            _save_uuids(path, c)
        return c


def _uuid_file(path):
    return os.path.join(registry.HOME, "cache", "uuids", hashlib.sha1(path.encode()).hexdigest()[:20])


def _tail(path, end):
    with open(path, "rb") as f:
        f.seek(max(0, end - _TAIL))
        return f.read(min(_TAIL, end)).hex()


def _load_uuids(path):
    """上次存的（#1195）：平台重启后不用把一个多 GB 的对话记录从头读一遍。对不上、读不了返回 None，重新读。"""
    try:
        with open(_uuid_file(path), "rb") as f:
            head, body = json.loads(f.readline()), f.read()
        end = head["end"]
        if head["path"] != path or len(body) != head["n"] * 16 or os.path.getsize(path) < end or _tail(path, end) != head["tail"]:
            return None
        ids = [str(uuid.UUID(bytes=body[i:i + 16])) for i in range(0, len(body), 16)]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    _SAVED[path] = end
    return [end, ids, set(ids)]


def _save_uuids(path, c):
    _SAVED[path] = c[0]                       # 存不了也记上，不每次都试
    try:
        ids = [uuid.UUID(u) for u in c[1]]
        if any(str(x) != u for x, u in zip(ids, c[1])):   # 不是标准写法的，存了还原不回来
            return
        body = b"".join(x.bytes for x in ids)
        head = {"path": path, "end": c[0], "n": len(c[1]), "tail": _tail(path, c[0])}
        f = _uuid_file(path)
        os.makedirs(os.path.dirname(f), exist_ok=True)
        tmp = f"{f}.{os.getpid()}.tmp"
        with open(tmp, "wb") as out:
            out.write(json.dumps(head, ensure_ascii=False).encode() + b"\n" + body)
        os.replace(tmp, f)
    except (OSError, ValueError, AttributeError):
        log.debug("消息编号没存上", exc_info=True)


def _read_uuids(path):
    c = _UUIDS.get(path)
    size = os.path.getsize(path)
    if not c:
        c = _UUIDS[path] = _load_uuids(path) or [0, [], set()]
    if size < c[0]:
        c = _UUIDS[path] = [0, [], set()]
        _SAVED.pop(path, None)
    if size > c[0]:
        with open(path, "rb") as f:
            f.seek(c[0])
            data = f.read()
        end = data.rfind(b"\n") + 1               # 最后一行可能还没写完，下次再读
        for line in data[:end].splitlines():
            if b'"uuid"' not in line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict) and r.get("type") in ("user", "assistant") and not r.get("isSidechain") \
                    and r.get("uuid") and r["uuid"] not in c[2]:
                c[1].append(r["uuid"])
                c[2].add(r["uuid"])
        c[0] += end
    return c


def fork_parents(session_ids, cwd=None):
    """同一批对话的结果用一分钟（#1195）：分叉在新对话一出现时就定了，新对话进来键就变，会重算。"""
    key = (registry.HOME, cwd, frozenset(session_ids))
    hit = _PARENTS.get(key)
    if hit and time.time() - hit[0] < PARENTS_TTL:
        return dict(hit[1])
    out = _fork_parents(session_ids, cwd)
    now = time.time()
    for k in [k for k, v in list(_PARENTS.items()) if now - v[0] >= PARENTS_TTL]:
        _PARENTS.pop(k, None)
    _PARENTS[key] = (now, out)
    return dict(out)


def _fork_parents(session_ids, cwd=None):
    """终端里分叉出来的 Claude Code 对话是从哪个分出来的：分叉会把之前的消息原样（编号不变）复制到新对话，
    所以开头的消息在别的对话里也有的就是分叉。从共用得最多的那个分出来；一样多时算最早的那个（原来的）。"""
    info = {}
    for sid in session_ids:
        path = handoff.transcript_path(sid, cwd)
        if not path:
            continue
        try:
            st = os.stat(path)
            info[sid] = (getattr(st, "st_birthtime", st.st_mtime), _uuids(path))
        except OSError:
            continue
    out = {}
    for b, (born, (_, seq, _s)) in info.items():
        if not seq:
            continue
        best = None
        for a, (a_born, (_, _q, aset)) in info.items():
            if a == b or a_born >= born or seq[0] not in aset:
                continue
            n = 0
            for u in seq:
                if u not in aset:
                    break
                n += 1
            if n == len(seq) and n == len(_q):       # 内容完全一样，分不出来
                continue
            if not best or n > best[0] or (n == best[0] and a_born < best[1]):
                best = (n, a_born, a)
        if best:
            out[b] = best[2]
    return out


def codex_file(thread_id):
    hits = glob.glob(os.path.expanduser(f"~/.codex/sessions/*/*/*/rollout-*-{thread_id}.jsonl"))
    return max(hits, key=os.path.getmtime) if hits else None


def _codex_turns(path, tail=None):
    """Codex 会话记录里答完的每一轮：[(轮次编号, 最后那句回答)]。tail：只读文件最后这么多字节（取最近一轮用）。"""
    out = []
    try:
        with open(path, "rb") as f:
            if tail:
                f.seek(max(0, os.path.getsize(path) - tail))
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return out
    for line in data.splitlines():
        if '"task_complete"' not in line:
            continue
        try:
            p = json.loads(line).get("payload") or {}
        except (ValueError, AttributeError):
            continue
        if isinstance(p, dict) and p.get("type") == "task_complete" and p.get("turn_id"):
            out.append((p["turn_id"], p.get("last_agent_message") or ""))
    return out


def codex_last_turn(thread_id):
    """这个 Codex 对话最近答完的那一轮的编号（从这一轮的回答分叉用，#1018）。"""
    path = codex_file(thread_id) if thread_id else None
    if not path:
        return None
    turns = _codex_turns(path, tail=512 * 1024) or _codex_turns(path)
    return turns[-1][0] if turns else None


def codex_turn_of(thread_id, text):
    """按回答内容找它是 Codex 对话里的哪一轮（以前没记下轮次的回答，#1018）；同样的回答有好几轮的取最后一轮。"""
    path = codex_file(thread_id) if thread_id else None
    want = " ".join((text or "").split())
    if not path or not want:
        return None
    hit = None
    for turn, said in _codex_turns(path):
        s = " ".join(re.sub(r"^\s*\[发送文件\].*$", "", said, flags=re.M).split())   # 网页记的回答去掉了这几行
        if s == want or len(want) >= 20 and want in s:
            hit = turn
    return hit


def codex(thread_id, limit=200):
    path = codex_file(thread_id)
    if not path:
        return []
    out = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if not isinstance(r, dict) or not isinstance(r.get("payload"), dict):
                continue
            p = r["payload"]
            if r.get("type") != "event_msg" or p.get("type") != "item_completed":
                continue
            item, at = p.get("item") or {}, _ts(r.get("timestamp", ""))
            text = "\n".join(c.get("text", "") for c in item.get("content") or [] if isinstance(c, dict)).strip()
            kind = item.get("type")
            if kind == "UserMessage":
                for end in (NOTE_DONE, NOTE_END):
                    if end in text:
                        text = text.split(end, 1)[1]
                        break
                out.append({"type": "user", "text": translate.strip(text).strip(), "files": [], "at": at})
            elif kind in ("AgentMessage", "CommandExecution"):
                if not out or out[-1]["type"] != "answer":
                    out.append({"type": "answer", "text": "", "steps": [], "state": "done", "at": at})
                if kind == "AgentMessage" and text:     # 「[发送文件] 路径」那行只留文件名
                    out[-1]["text"] = re.sub(r"(?m)^\s*\[发送文件\]\s*(.+)$", lambda m: f"（发了文件：{os.path.basename(m.group(1).strip())}）", text)
                elif kind == "CommandExecution":
                    cmd = item.get("command") or []
                    cmd = cmd[-1] if isinstance(cmd, list) and cmd else str(cmd)
                    out[-1]["steps"].append("运行：" + re.sub(r"\s+", " ", cmd)[:80])
    return out[-limit:]


def dsh_file(session_id):
    """ccim 自己记的 DeepSeek Harness 对话（dsh.record 写）。"""
    if not re.fullmatch(r"session-[0-9a-f-]+", session_id or ""):
        return None
    path = os.path.join(registry.HOME, "dsh", "history", session_id + ".jsonl")
    return path if os.path.isfile(path) else None


def dsh(session_id, limit=200):
    path = dsh_file(session_id)
    if not path:
        return []
    out = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out[-limit:]


def acp_file(session_id):
    """ccim 自己记的 ACP 底座对话（acp.record 写）。"""
    from .acp import safe_id
    if not session_id:
        return None
    path = os.path.join(registry.HOME, "acp", "history", safe_id(session_id) + ".jsonl")
    return path if os.path.isfile(path) else None


def acp(session_id, limit=200):
    path = acp_file(session_id)
    if not path:
        return []
    out = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out[-limit:]


def file_of(base, session_id, cwd=None):
    """这个底座的对话记录文件。"""
    if base == "dsh":
        return dsh_file(session_id)
    if base in registry.ACP_BASES:
        return acp_file(session_id)
    return codex_file(session_id) if base == "codex" else handoff.transcript_path(session_id, cwd)


def rows_of(base, session_id, cwd=None, limit=200):
    if base == "dsh":
        return dsh(session_id, limit)
    if base in registry.ACP_BASES:
        return acp(session_id, limit)
    return codex(session_id, limit) if base == "codex" else claude(session_id, cwd, limit)


_titles = {}


def title(base, session_id, cwd=None):
    """对话的第一句话，当标题（标题功能上线前的老对话没记标题）。按记录文件的修改时间缓存。"""
    path = file_of(base, session_id, cwd)
    try:
        key = (path, os.path.getmtime(path)) if path else None
    except OSError:
        return None
    if not key:
        return None
    if key not in _titles:
        first = next((r["text"] for r in rows_of(base, session_id, cwd, 400)
                      if r["type"] == "user" and r["text"]), "")
        _titles[key] = " ".join(first.split())[:30] or None
    return _titles[key]


_READ = {}                                   # (底座, 对话) → (文件大小, 修改时间, 记录)：没变就不重读（#32）


def read(base, session_id, cwd=None):
    path = file_of(base, session_id, cwd)
    try:
        st = os.stat(path) if path else None
    except OSError:
        st = None
    key, sig = (base, session_id), (st.st_size, st.st_mtime) if st else None
    hit = _READ.get(key)
    if sig and hit and hit[0] == sig:
        return [dict(r) for r in hit[1]]
    rows = rows_of(base, session_id, cwd)
    if sig:
        if len(_READ) > 50:
            _READ.clear()
        _READ[key] = (sig, rows)
    return [dict(r) for r in rows]


def sig(base, session_id, cwd=None):
    """对话记录现在的样子（大小、修改时间）：网页据此判断别处有没有写过，要不要重新读。"""
    path = file_of(base, session_id, cwd)
    try:
        st = os.stat(path) if path else None
    except OSError:
        return None
    return f"{st.st_size}-{st.st_mtime}" if st else None


def last_uuid(session_id, cwd=None):
    """Claude Code 对话记录里最后一条说话的消息（用户或助手，不算子 agent）的编号；读不到返回 None。"""
    path = handoff.transcript_path(session_id, cwd)
    if not path:
        return None
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.seek(max(0, f.tell() - (1 << 20)))
            lines = f.read().split(b"\n")
    except OSError:
        return None
    if size:
        lines = lines[1:]                    # 第一行可能是半截
    for line in reversed(lines):
        if b'"uuid"' not in line:
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict) and r.get("type") in ("user", "assistant") and not r.get("isSidechain"):
            return r.get("uuid")
    return None


_OPEN = [0.0, {}]                            # 上次看进程的时间、会话编号 → 在哪开着


def open_elsewhere(session_id):
    """Claude 桌面端或终端里正开着这个对话：返回「Claude 桌面端」/「终端」，没开着返回 None。
    它们开着对话时会挂着一个带 --resume 的 claude 进程，内容在进程内存里，不会读别处后来写进记录的东西。
    本进程自己（网页里的对话）起的不算。"""
    now = time.monotonic()
    if now - _OPEN[0] > 3:
        found = {}
        try:
            import subprocess
            out = subprocess.run(["ps", "-axww", "-o", "pid=,ppid=,command="], capture_output=True, text=True,
                                 timeout=5).stdout
        except Exception:
            out = ""
        me = os.getpid()
        for line in out.splitlines():
            parts = line.split(None, 2)
            if len(parts) < 3 or not parts[0].isdigit() or int(parts[1]) == me:
                continue
            cmd = parts[2]
            if "claude" not in cmd:
                continue
            m = re.search(r"(?:--resume|--session-id|-r)[= ]([0-9a-f]{8}-[0-9a-f-]{27})", cmd)
            if m:
                found[m.group(1)] = "Claude 桌面端" if "/Application Support/Claude/" in cmd else "终端"
        _OPEN[:] = [now, found]
    return _OPEN[1].get(session_id)
