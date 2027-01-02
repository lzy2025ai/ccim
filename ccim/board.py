"""任务面板（#48）：哪些对话在等你、在干活，一句话进度，概览数据。

- 每个网页对话的记录扫一遍得到摘要（最后一个回答的时间和状态、有没有等批准的卡片、每天发了几条），按文件大小和修改时间缓存。
- 未读：对话 meta 的 seen_at（网页里打开过就更新）早于最后一个回答。平台第一次启动这个功能时，已有的对话都算看过。
  以前任务面板里点「知道了」记 dismissed_at（#65）；#390 起「等你处理」是没标完成的对话都在，未读只管红点。
- 一句话进度：每轮回答完（网页对话，不含 @ 的子对话、项目、定时任务）用小模型总结，存在 meta 的 brief。
"""
import asyncio, datetime, hashlib, inspect, json, logging, os, re, tempfile, threading, time, uuid

from . import limits, perf, registry, tokens, usage
from . import tags as tags_mod
from .schedules import listed
from urllib.parse import quote

log = logging.getLogger("ccim.board")
_SUM = {}                                     # 对话 → (文件版本, 摘要)
_SUM_LOCKS = [threading.Lock() for _ in range(64)]   # 同一文件第一次被面板、整体状态同时读时只扫描一次
# 摘要存一份到磁盘（#804）：只在内存里的话，每次重启后第一次取整体状态要把所有对话的记录重读一遍，一千个对话十几二十秒
SUM_SAVE_EVERY = 30                           # 秒：有新算出来的摘要，隔这么久存一次（后台线程）
_SUM_DISK = {"lock": threading.Lock(), "loaded": set(), "dirty": set(), "thread": None}
BRIEF_MODEL = "haiku"
PICTURES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".bmp", ".svg")
_brief_lock = None


def ask_preview(text):
    """面板上显示用户正文：跳过开头的引用，保留原始消息供对话使用（#128）。"""
    lines = (text or "").splitlines()
    start = 0
    while start < len(lines) and (not lines[start].strip() or lines[start].lstrip().startswith(">")):
        start += 1
    return " ".join("\n".join(lines[start:]).split())[:120]


def summary(logs, cid):
    path = logs._f(cid)
    try:
        st = logs.stat(cid) if hasattr(logs, "stat") else os.stat(path)
    except OSError:
        _SUM.pop(cid, None)
        return {}
    stamp = (path, st.st_ino, st.st_mtime_ns, st.st_size)
    hit = _SUM.get(cid)
    if hit and hit[0] == stamp:
        return hit[1]
    disk = _sum_file(logs)
    if disk and disk not in _SUM_DISK["loaded"]:
        _sum_load(disk)
        hit = _SUM.get(cid)
        if hit and hit[0] == stamp:
            return hit[1]
    with _SUM_LOCKS[hash(cid) % len(_SUM_LOCKS)]:
        hit = _SUM.get(cid)
        if hit and hit[0] == stamp:
            return hit[1]
        s = _summarize(logs.read(cid))
        _SUM[cid] = (stamp, s)
        if disk:
            _sum_dirty(disk)
        return s


def _sum_file(logs):
    """这些对话记录的摘要存在哪：记录文件夹旁边的 summaries.json。"""
    folder = getattr(logs, "folder", None)
    return os.path.join(os.path.dirname(os.path.abspath(folder)), "summaries.json") if isinstance(folder, str) else None


def _sum_version():
    """摘要算法的版本：算摘要的代码一变，磁盘上存的那份就不认了，全部重算。"""
    try:
        return hashlib.sha1("".join(map(inspect.getsource, (_summarize, last_say, say_text))).encode()).hexdigest()[:12]
    except (OSError, TypeError):
        return None


def _sum_load(disk):
    """启动后第一次用到时读一次。读不了、版本不对就当没有。内存里已有的（刚算的）不覆盖。"""
    with _SUM_DISK["lock"]:
        if disk in _SUM_DISK["loaded"]:
            return
        _SUM_DISK["loaded"].add(disk)
        try:
            with open(disk, encoding="utf-8") as f:
                d = json.load(f)
            if not isinstance(d, dict) or not d.get("v") or d.get("v") != _sum_version():
                return
            for cid, row in (d.get("rows") or {}).items():
                stamp, s = row
                if isinstance(s, dict) and isinstance(stamp, list) and len(stamp) == 4:
                    _SUM.setdefault(cid, (tuple(stamp), s))
        except (OSError, ValueError, TypeError):
            log.debug("读不了存着的对话摘要，重新算", exc_info=True)


def _sum_dirty(disk):
    with _SUM_DISK["lock"]:
        _SUM_DISK["dirty"].add(disk)
        if _SUM_DISK["thread"] is None:
            _SUM_DISK["thread"] = threading.Thread(target=_sum_saver, name="ccim-summaries", daemon=True)
            _SUM_DISK["thread"].start()


def _sum_saver():
    while True:
        time.sleep(SUM_SAVE_EVERY)
        _sum_flush()


def _sum_flush():
    """有新摘要的文件夹各存一次。"""
    with _SUM_DISK["lock"]:
        todo, _SUM_DISK["dirty"] = _SUM_DISK["dirty"], set()
    for disk in todo:
        try:
            _sum_save(disk)
        except Exception:
            log.debug("对话摘要没存上", exc_info=True)


def _sum_save(disk):
    """把这个文件夹的对话摘要整份存一次（先写临时文件再换上）。"""
    v = _sum_version()
    if not v:
        return
    home = os.path.dirname(disk)
    rows = {cid: [list(stamp), s] for cid, (stamp, s) in list(_SUM.items())
            if os.path.dirname(os.path.dirname(os.path.abspath(stamp[0]))) == home}
    data = json.dumps({"v": v, "rows": rows}, ensure_ascii=False, separators=(",", ":"))
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(disk), prefix=".summaries.", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
        os.replace(tmp, disk)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _summarize(rows):
    s = {"answer_at": 0, "answer_state": None, "pending": False, "days": {}, "last_user": "", "rounds": 0,
         "spans": {}, "hours": {}, "sids": []}
    for r in rows:
        t = r.get("type")
        at = r.get("at") or r.get("done_at")
        if at and t in ("user", "answer", "mention"):        # 每天从几点聊到几点（#240）
            sp = s["spans"].setdefault(time.strftime("%Y-%m-%d", time.localtime(at)), [at, at])
            sp[0], sp[1] = min(sp[0], at), max(sp[1], r.get("done_at") or at)
        sid = (r.get("fork") or {}).get("sid")
        if sid and sid not in s["sids"]:
            s["sids"].append(sid)
        if t == "user":
            s["direct"] = not r.get("from_chat")     # 群成员的子对话：最近一轮是用户在子对话里直接说的（#409、#417）
            if s["direct"] and not any(r.get(k) for k in ("by", "sched", "dispatch", "feed_run", "relay")):
                s["ever_direct"] = True   # 成员列表看是否单聊过；任务面板仍只看最近一轮
        if t == "user" and r.get("feed_run"):     # 在动态里回复的（#520）：不算你在对话里说话，它的回答也不算要你看的
            s["sched_last"] = s["feed_last"] = True
            continue
        if t == "user":
            s["feed_last"] = False
        if t == "user" and not r.get("by"):
            lt = time.localtime(r.get("at") or 0)
            day = time.strftime("%Y-%m-%d", lt)
            s["days"][day] = s["days"].get(day, 0) + 1
            s["hours"].setdefault(day, [0] * 24)[lt.tm_hour] += 1
            s["last_user"] = r.get("text") or ""
            s["sched_last"] = bool(r.get("sched"))   # 最近一条是定时任务发的（#390）：发到普通对话、群聊里的也算
            s["user_ats"] = (s.get("user_ats") or [])[-1:] + [r.get("at") or 0]   # 最近两次提问的时间（#157）
            if not (r.get("sched") or r.get("from_chat")):    # 沟通了几轮（#390）：只数你自己发的，定时任务、别的对话转来的不算
                s["rounds"] += 1
        elif t == "answer" or (t == "mention" and r.get("state") in ("done", "error") and not r.get("pass")):   # pass：自由讨论里没回（#1102）
            # 群成员的回复合并在最初 @ 的位置，可能在群主报额度用完以后才答完。
            finished = r.get("done_at") or r.get("at") or 0
            if finished < s["answer_at"]:
                continue
            s["answer_at"], s["answer_state"] = finished, r.get("state")
            s["last_by"] = r.get("agent") if t == "mention" else None   # 最后回答的是群里哪个成员（#192）
        if t == "card":
            s["pending"] = bool(r.get("buttons"))
        elif t == "secret":
            s["pending"] = r.get("state") == "pending"
    s["last_say"] = last_say(rows)
    return s


def say_text(text):
    """消息列表里那一行（#1144）：跳过引用和代码块的围栏，去掉图片、链接、加粗、标题的符号，合成一行。"""
    t = re.sub(r"^\s*(>.*|```.*)$", "", text or "", flags=re.M)
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", "[图片]", t)
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"(\*\*|__)(?=\S)(.*?\S)\1", r"\2", t)
    t = re.sub(r"`([^`\n]+)`", r"\1", t)
    t = re.sub(r"^\s*#{1,6}\s+", "", t, flags=re.M)
    return " ".join((t if t.strip() else text or "").split())[:120]     # 整条都是引用、代码的照原文


def last_say(rows):
    """群里最后一条消息是谁说的、说了什么（#1144）：{text, 谁}。谁：agent（编号）、sub（成员的子对话）、chat（别的对话转来的）、
    person（多人群里的人）、name（当时的名字），host 是群主；都没有就是建群的人自己说的。
    成员的回答合并在当初 @ 它的位置，所以按说完的时间比，不按先后。"""
    at, best = -1, None
    for r in rows:
        t = r.get("type")
        text, who = r.get("text"), {}
        if t == "user":
            if r.get("sched") or r.get("feed_run"):      # 定时任务交给员工的提示，不是谁在群里说的话
                continue
            names = r.get("names") or {}
            if r.get("by"):
                who = {"agent": r["by"], "name": r.get("by_name") or names.get(r["by"])}
            elif r.get("desk"):
                who = {"name": "总台"}
            elif r.get("from_chat"):
                who = {"chat": r["from_chat"]}
            elif r.get("person"):
                who = {"person": r["person"].get("id"), "name": r["person"].get("name")}
        elif t == "mention":
            if r.get("state") not in ("done", "error") or r.get("pass"):
                continue
            who = {"agent": r.get("agent"), "name": r.get("agent_name")}
        elif t == "report":
            who = {"agent": r.get("agent"), "name": r.get("agent_name")}
        elif t in ("answer", "file", "chatlog", "appcard"):
            who = {"sub": r["sub"]} if r.get("sub") else {"host": True}
        else:
            continue
        when = r.get("done_at") or r.get("at") or 0
        if when < at:
            continue
        if t in ("answer", "mention"):
            text = (r.get("tr") or {}).get("zh") or text
        if t in ("chatlog", "appcard"):
            text = ("[聊天记录] " if t == "chatlog" else "[卡片] ") + (r.get("title") or "")
        else:
            text = say_text(text)
        if t == "user" and r.get("to") and not r.get("free"):       # 没写在正文里的 @，消息上是标签
            text = " ".join([f"@{names[i]}" for i in r["to"] if names.get(i) and f"@{names[i]}" not in text] + [text]).strip()
        files = [r] if t == "file" else r.get("files") or [] if t == "user" else []
        if not text and files:
            name = files[0].get("name") or ""
            text = "[图片]" if name.lower().endswith(PICTURES) else f"[文件] {name}"
        if text.strip():
            at, best = when, {"text": text.strip(), **{k: v for k, v in who.items() if v}}
    return best


def waiting_for_quota(meta, summ):
    """群主等额度时，后答完的群成员仍有自己的结果。群主的额度报错本身不算回答。"""
    lim = meta.get("limit")
    return bool(lim) and not (summ.get("last_by") and summ.get("answer_at", 0) > (lim.get("at") or 0))


def attention(meta, summ):
    """这个对话要不要你出手：ask（等批准）/ err（出错停下）/ done（回答完了没看）/ None。"""
    if not summ or meta.get("archived"):
        return None
    if summ.get("pending"):
        return "ask"
    if meta.get("busy") or summ.get("feed_last") or waiting_for_quota(meta, summ):   # 动态里回复的那几轮（#520）：等批准的照常算，回答不算；
        return None                                                     # 在等额度刷新后自动接着做的（#563）不用你出手
    if summ.get("answer_at", 0) > max(meta.get("seen_at") or 0, meta.get("dismissed_at") or 0):
        return "err" if summ.get("answer_state") == "error" else "done"
    return None


def unread(meta, summ):
    """回答还没打开看过（任务面板里点了「知道了」的也算，#65）。"""
    return bool(summ) and not meta.get("busy") and not summ.get("feed_last") and summ.get("answer_at", 0) > (meta.get("seen_at") or 0)


def answered(meta, summ):
    """算不算「等你处理」里的回答过（#390）：定时任务每次到点都会回答，它自己的对话你没说过话的不算；
    发到普通对话、群聊里的，最近一条是定时任务发的也不算，你在里面回了话才算。"""
    if waiting_for_quota(meta, summ):
        return False
    return (bool(summ.get("answer_at")) and not summ.get("sched_last")
            and not (meta.get("schedule") and not summ.get("rounds")))


def answered_at(summ):
    """最后一条回答的时间，写法同 last_active（那个是最后一次发消息的时间，做得久的任务两个差很多，#1205）。没回答过是 None。"""
    at = summ.get("answer_at")
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at)) if at else None


def retired(meta):
    """一人公司（#470，已下线 #945）留下的对话：大群（company）、和员工的固定窗口（staff）。数据原样留着，不进各个列表。"""
    return bool(meta.get("company") or meta.get("staff"))


def top_level(meta, cid):
    """进不进各个列表（对话列表、Agent 页、任务面板、应用的历史）。bg_task：应用开的后台任务对话，应用取消标记后才列（#819）。
    project：老的项目留下的对话（编号 p- 开头）。项目已经拿掉（#935），这些对话还在磁盘上，一直不列。"""
    if retired(meta):
        return False
    return not (meta.get("mention_of") or meta.get("bg_task") or meta.get("project") or meta.get("helper") or meta.get("side_of")
                or (meta.get("schedule") and not listed(cid, meta)))


def board_kind(logs, cid, meta, summ=None):
    """这个对话在任务面板上算不算、怎么算（#526）。任务面板、角标、「等你处理」、overview 都只认这一个口径，别各写一份：
    "top" 顶层对话；"direct" 群成员的子对话里，最近一轮是用户从单聊入口直接说的（#409、#417；群里 @ 它的那一轮算在群聊上）；
    None 不算（侧边对话、项目、助理、没列出来的定时任务、群里 @ 它的那一轮）。已完成的不在这里管。"""
    if top_level(meta, cid):
        return "top"
    if meta.get("mention_of") and not meta.get("side_at") and (summ or summary(logs, cid)).get("direct"):
        return "direct"
    return None


def _sid_owners(chats, summaries):
    """会话 → 算在哪个对话上（#240）。每轮回答记着当时的会话编号，但分叉会把之前的记录原样复制过去：
    正在用这个会话的对话优先，其次是最早建的那个。"""
    own = {}
    ordered = sorted(chats.items(), key=lambda x: x[1].get("created") or "")
    for cid, m in ordered:
        for k in ("session_id", "codex_session_id", "dsh_session_id"):
            if m.get(k):
                own[m[k]] = cid
    for cid, m in ordered:
        for sid in summaries[cid].get("sids") or []:
            own.setdefault(sid, cid)
    return own


def _sids(cid, m, s, own):
    return [x for x in set(s.get("sids") or []) | {m.get("session_id"), m.get("codex_session_id"), m.get("dsh_session_id")}
            if x and own.get(x) == cid]


def _counted(cid, m, keep):
    return not (m.get("project") or (m.get("schedule") and not listed(cid, m)) or keep and not keep(cid))


def stats(pf, keep=None, everything=True, acct=None, page=None):
    """概览：近 26 周每天发了几条、每天完成了几个对话、本周对话轮数、本周完成几件、各 Agent 本周轮数 / Token 和最近活跃；
    今天聊了几个对话、几个 Agent；最近两周每天的 Token（主人看整台电脑的，访客只算自己的对话）；额度。"""
    now = datetime.date.today()
    today = now.isoformat()
    week0 = (now - datetime.timedelta(days=now.weekday())).isoformat()
    since = (now - datetime.timedelta(days=26 * 7)).isoformat()
    tsince = (now - datetime.timedelta(days=now.weekday() + 7)).isoformat()      # 上周一起
    heat, agents = {}, {}
    turns_week = done_week = 0
    day_chats, day_agents, day_msgs = 0, set(), 0
    mine = {}
    chats = pf.chats()
    with perf.part("summaries"):
        summaries = {cid: summary(pf.channel.logs, cid) for cid in chats}
    with perf.part("owners"):
        own = _sid_owners(chats, summaries)
    token_ms = 0
    counting = time.monotonic()
    for cid, m in chats.items():
        if not _counted(cid, m, keep):
            continue
        s = summaries[cid]
        aid = m.get("agent")
        for day, n in (s.get("days") or {}).items():
            if day < since:
                continue
            heat[day] = heat.get(day, 0) + n
            if day >= week0:
                if not m.get("mention_of"):
                    turns_week += n
                if aid:
                    agents.setdefault(aid, {"turns": 0, "last": "", "tokens": 0})["turns"] += n
        if today in (s.get("days") or {}) and not m.get("mention_of"):
            day_chats += 1
            day_msgs += s["days"][today]
        if today in (s.get("spans") or {}) and aid:
            day_agents.add(aid)
        if aid and m.get("last_active"):
            a = agents.setdefault(aid, {"turns": 0, "last": "", "tokens": 0})
            a["last"] = max(a["last"], m["last_active"])
        sids = _sids(cid, m, s, own)
        if sids:
            t0 = time.monotonic()
            used = tokens.of_sessions(sids)
            token_ms += (time.monotonic() - t0) * 1000
            if aid:
                agents.setdefault(aid, {"turns": 0, "last": "", "tokens": 0})["tokens"] += \
                    sum(n for d, (n, _) in used.items() if d >= week0)
            if not everything:
                for d, (n, r) in used.items():
                    t = mine.setdefault(d, [0, 0])
                    t[0] += n
                    t[1] += r
    perf.add("count", (time.monotonic() - counting) * 1000 - token_ms)
    perf.add("tokens", token_ms)
    with perf.part("tokens"):
        tk = tokens.days() if everything else mine
    done = {}
    with perf.part("done"):
        for rec in done_records(pf, keep, acct, chats).values():
            d = _date(rec["at"])
            if d >= since:
                done[d] = done.get(d, 0) + 1
    done_week = sum(n for d, n in done.items() if d >= week0)
    out = {"heat": heat, "done": done, "turns_week": turns_week, "done_week": done_week, "agents": agents, "today": today,
           "day": {"chats": day_chats, "agents": sorted(day_agents), "msgs": day_msgs},
           "tokens": {d: v for d, v in tk.items() if d >= tsince} if tokens.ready() else None}
    if everything:
        with perf.part("quota"):
            out["quota"] = usage.cached()
            out["quotas"] = usage.quotas()      # 额度卡按底座切换（#1041）
            out["base_tokens"] = tokens.by_base(week0) if tokens.ready() else None
    with perf.part("open"):
        if page:
            out.update(open_page(pf, chats, keep, summaries, *page))
        else:
            out["open"] = open_rows(pf, chats, keep, summaries)
    return out


def _open_each(pf, chats, keep=None, summaries=None):
    """「等你处理」算哪些对话（#390）：没标完成、没在干活、回答过的顶层对话，不管多久以前的都在，直到标完成。
    定时任务刚回答过的不算（见 answered）。逐个给 (编号, meta, 摘要)，open_rows 和 open_page 共用这一个口径。"""
    for cid, m in chats.items():
        if not _counted(cid, m, keep) or m.get("archived") or m.get("busy"):
            continue
        s = summaries[cid] if summaries is not None else summary(pf.channel.logs, cid)
        # 只要顶层的：群成员子对话里直接聊的那一轮（direct）答完看过就不再提示（整体状态里的 _direct_subs），
        # 不用等标完成——子对话标完成会跟着到期清理，群里再 @ 它就没了
        if board_kind(pf.channel.logs, cid, m, s) != "top":
            continue
        if not answered(m, s):
            continue
        yield cid, m, s


def open_rows(pf, chats, keep=None, summaries=None):
    """任务面板「等你处理」的全部整行。整体状态里只带了最近一部分对话，这一栏要的自己给。
    没带分页参数的网页（旧版本）照旧要这一份；新网页用 open_page。"""
    settings = pf.ViewSettings()
    return [pf.chat_view(cid, m=m, summ=s, settings=settings) for cid, m, s in _open_each(pf, chats, keep, summaries)]


WAIT_SHOW = 1        # 同 web.html 的 WAIT_SHOW：按 Agent 显示时一叠先露几件
WAIT_PAGE = 30       # 同 web.html 的 WAIT_PAGE：「等你处理」先画几项（逐条是几条，按 Agent 是几行 / 几组）
WAIT_ORDERS = ("new", "old")
WAIT_VIEWS = ("agent", "flat")


def _lite(pf, cid, m, marks):
    """「等你处理」里一个对话的轻量版（#1112）：网页判断算不算、排先后、按 Agent 分组要读的字段，和整行里的值一样。
    只给没有下面 _whole 那些情况的对话，所以网页补上的默认值（不在干活、没有成员在干活、没有后台任务……）就是对的。"""
    x = {"id": cid, "agent": m.get("agent"), "created": m.get("created"), "last_active": m.get("last_active"),
         "answered_at": marks.get("answered_at"), "attention": marks.get("attention"), "unread": bool(marks.get("unread"))}
    if m.get("space_chat"):
        x["space_chat"] = True
    if m.get("schedule"):
        x["schedule"], x["listed"] = m["schedule"], listed(cid, m)
    if m.get("dispatched_from"):           # 派出来的任务（#1167）：网页据它收进派出它的那个对话的卡片
        x["dispatched_from"] = pf.dispatched_from(m)
        if marks.get("talked"):
            x["talked"] = True
    return x


def _whole(pf, cid, m, marks):
    """这些总给整行（很少）：等批准、出错停下的总在最上面；群成员在干活或等额度、后台任务在跑、定时任务那一轮、等额度的，
    网页要拿整行判断它进「正在干活」还是「等你处理」。"""
    return (marks.get("attention") in ("ask", "err") or marks.get("crew") or marks.get("limited_crew") or marks.get("sched_turn")
            or not marks.get("answered") or pf.channel.bg_of.get(cid) or isinstance(m.get("limit"), dict))


def wait_sort(items, order):
    """和网页 renderBoard 里「等你处理」的排法一样：等批准、出错停下的在最上面；最近回答（new）红点的在前、再按最后回答（answered_at）从新到旧，
    开得最久（old）按开对话的时间从早到晚。items 是 _lite 那样的字典；相同的保持原来的先后（网页的 sort 也是稳定的）。"""
    old = order == "old"

    def rank(c):                           # 带着子任务的那一行，attention 已经把子任务的算进来了（_families）
        a = c.get("attention")
        return 0 if a == "ask" else 1 if a == "err" else 2 if not old and (a or c.get("unread")) else 3
    if old:
        out = sorted(items, key=lambda c: c.get("created") or c.get("last_active") or "")
    else:
        out = sorted(items, key=lambda c: c.get("answered_at") or c.get("last_active") or "", reverse=True)
    return sorted(out, key=rank)


def wait_first(items, order, view, grouped, page=WAIT_PAGE, show=WAIT_SHOW):
    """网页第一屏会画出来的那些对话的编号（和 web.html 的 waitItems / itemRows 同一个分法）。solo：带着子任务的自己一张卡片，不进 Agent 的组。
    逐条是前 page 条；按 Agent 是前 page 项，同一个 Agent 两条以上叠成一叠、露前 show 件。grouped(agent)：这个 Agent 还在。"""
    ws = wait_sort(items, order)
    if view == "flat":
        return {c["id"] for c in ws[:page]}
    out, groups = [], {}
    for c in ws:
        k = "" if c.get("solo") or c.get("attention") in ("ask", "err") or not c.get("agent") or not grouped(c["agent"]) else c["agent"]
        if not k:
            out.append([c])
        elif k in groups:
            groups[k].append(c)
        else:
            groups[k] = [c]
            out.append(groups[k])
    return {c["id"] for g in out[:page] for c in g[:show]}


def _families(pf, chats, rows, busy, keep):
    """派出来的任务收进派出它的那个对话的卡片（#1167），和 web.html 的 boardSplit 同一个分法。
    rows：在等你处理的（编号 → _lite）；busy：其中网页算在干活的。返回 (「等你处理」要排的那些行, 要给整行的编号)。"""
    links = {cid: m["dispatched_from"] for cid, m in chats.items() if m.get("dispatched_from") and not m.get("archived")}
    on, busy = set(rows), set(busy)
    for cid in (set(links) | set(links.values())) - on:       # 正在干活的不在 rows 里，和它有关的补上
        m = chats.get(cid)
        if m and not m.get("archived") and not (m.get("space_chat") and m.get("agent")) and _counted(cid, m, keep) \
                and (m.get("busy") or isinstance(m.get("limit"), dict) or pf.channel.bg_of.get(cid)) and top_level(m, cid):
            on.add(cid)
            busy.add(cid)
    kids = {}
    for cid in on & set(links):
        r, seen = cid, {cid}
        while links.get(r) in on and links[r] not in seen:
            r = links[r]
            seen.add(r)
        if links.get(r) in seen:                              # 互相派的，绕回来了：各算各的
            continue
        if r != cid:
            kids.setdefault(r, []).append(cid)
    inside = {k for ks in kids.values() for k in ks}
    out, whole = [], set()
    for cid, x in rows.items():
        if cid in inside:
            if x.get("talked") and (x.get("attention") or x.get("unread")):
                whole.add(cid)                                # 不用点开就露出来的
            continue
        ks = kids.get(cid)
        if not ks:
            if cid not in busy:
                out.append(x)
            continue
        whole.add(cid)
        atts = [x.get("attention")] + [(rows.get(k) or {}).get("attention") for k in ks]
        if "ask" not in atts and (cid in busy or any(k in busy for k in ks)):
            continue                                          # 在「正在干活」那一栏
        loud = any(k in whole or (rows.get(k) or {}).get("talked") and (rows[k].get("attention") or rows[k].get("unread")) for k in ks)
        out.append({**x, "solo": True, "attention": "ask" if "ask" in atts else "err" if "err" in atts else x.get("attention") or ("done" if loud else None)})
    return out, whole


def open_page(pf, chats, keep=None, summaries=None, order="new", view="agent"):
    """「等你处理」分页（#1112）：以前每次把几百上千个对话都生成整行（chat_view 贵：认 issue、翻译设置、底座设置……），
    网页每组却只露几条。现在 open_lite 给全部在等你的对话的轻量版（按 open_rows 的先后），网页照旧自己判断、排序、分组、数条数，
    数字和以前一样；open 只给这个排法、显示法第一屏要画的，加上总给整行的（_whole）。往下翻、展开一组时网页按编号取（/api/board/open）。"""
    from . import agents
    settings = pf.ViewSettings()
    lite, whole, aside, busy, picked = [], set(), set(), set(), []
    for cid, m, s in _open_each(pf, chats, keep, summaries):
        marks = pf._board_marks(cid, m, s)
        lite.append(_lite(pf, cid, m, marks))
        picked.append((cid, m, s))
        if m.get("space_chat") and m.get("agent"):
            aside.add(cid)                 # 个人空间的聊天网页不列（onBoard 的 inSpace，#1085），也不占位置
        if _whole(pf, cid, m, marks):
            whole.add(cid)
            if marks.get("attention") not in ("ask", "err") and (marks.get("crew") or marks.get("sched_turn") or pf.channel.bg_of.get(cid)):
                # 网页算它在干活（working / bgRun），不占「等你处理」的位置；定时任务那一轮两栏都不列
                (aside if marks.get("sched_turn") else busy).add(cid)
    known = {}

    def grouped(aid):
        if aid not in known:
            known[aid] = bool(agents.get(aid))
        return known[aid]
    rows, cards = _families(pf, chats, {x["id"]: x for x in lite if x["id"] not in aside}, busy - aside, keep)
    first = wait_first(rows, order, view, grouped)
    want = whole | cards | first
    return {"open": [pf.chat_view(cid, m=m, summ=s, settings=settings) for cid, m, s in picked if cid in want],
            "open_lite": lite}


def open_by_ids(pf, ids, keep=None):
    """网页往下翻、展开一组时按编号取整行（#1112）。已经不在等你的（标了完成、在干活）也照样给，网页拿新的这行重新判断；
    没有的、不给看的不给。"""
    chats, settings = pf.chats_view(), pf.ViewSettings()
    rows = []
    for cid in dict.fromkeys(ids):
        m = chats.get(cid)
        if m is None or not _counted(cid, m, keep):
            continue
        rows.append(pf.chat_view(cid, m=m, settings=settings))
    return rows


# 下面几个照网页 web.html 的同名判断（working / bgRun / quotaPending / busyNow / isOpen），v 是 chat_view 的一行，或者 task_judge 拼的那几个字段：
# 网页任务面板、角标和给应用的 /api/tasks 要数得一样，改一边要改另一边。
def _sched_turn(v):
    return bool(v.get("sched_turn")) and v.get("attention") != "ask"


def _working(v):
    return bool(v.get("busy") or v.get("crew"))


def _bg_run(v):
    return not _working(v) and bool(v.get("bg")) and v.get("attention") not in ("ask", "err")


def busy_now(v):
    """在干活：自己在跑或群里 @ 的成员在跑（没在等你确认）、一轮答完后台任务还在跑、等额度的；定时任务发起的那一轮不算。"""
    quota = bool(v.get("limit") and not v.get("busy") or v.get("limited_crew"))
    return (not v.get("archived") and not _sched_turn(v)
            and ((_working(v) and not v.get("attention")) or _bg_run(v) or quota))


def is_open(v):
    """等你处理：等你确认的，或者没在干活、回答过的（出错停下的也算）。"""
    if v.get("archived"):
        return False
    if v.get("attention") == "ask":
        return True
    if _working(v) or _bg_run(v) or _sched_turn(v):
        return False
    if v.get("attention") == "err":
        return True
    a = v.get("answered")
    return bool(a) if a is not None else bool(v.get("attention") or not v.get("schedule") and v.get("brief"))


def task_judge(pf, cid, m):
    """这个对话在给应用的任务里算什么：("busy", None) 在干活，("wait", attention) 等你处理，None 不算。不看账号。
    逐个判断（task_scan）和索引（taskindex，#1040）都只用这一个口径；索引要知道这里读了哪些东西才知道什么时候重算，
    这里多看一样东西，要在 taskindex 里补上对应的通知（见 docs/模块/平台.md「任务索引」）。"""
    if not _counted(cid, m, None) or m.get("archived") or m.get("bg_task") or m.get("helper"):
        return None
    s = summary(pf.channel.logs, cid)
    kind = board_kind(pf.channel.logs, cid, m, s)      # 顶层的，和群成员子对话里直接聊的那一轮（同网页 onBoard）
    if not kind:
        return None
    v = {**pf._board_marks(cid, m, s), "busy": bool(m.get("busy")), "bg": pf.channel.bg_of.get(cid), "brief": m.get("brief"),
         "limit": isinstance(m.get("limit"), dict) and not m.get("busy"), "schedule": m.get("schedule")}
    if busy_now(v):
        return "busy", None
    if is_open(v) if kind == "top" else v.get("attention"):   # 子对话答完看过就不再提示（同 _direct_subs）
        return "wait", v.get("attention")
    return None


def task_group(att):
    """等你处理的排序分组：等你确认的在前，其次是新回答（attention 不为空，同网页任务面板的角标），再其余。"""
    return 0 if att == "ask" else 1 if att else 2


def task_out(pf, chats, busy, waiting, totals, limit):
    """busy：排好的在干活的编号；waiting：排好的等你处理的编号（至少前 limit 个）；totals：(总数, 等你确认的, 新回答)。"""
    settings = pf.ViewSettings()
    rows = [pf.chat_view(cid, m=chats[cid], summ=summary(pf.channel.logs, cid), settings=settings)
            for cid in waiting[:max(0, limit)]]
    return {"busy": busy, "waiting": rows, "waiting_total": totals[0], "ask_total": totals[1], "fresh_total": totals[2]}


def task_scan(pf, keep=None, limit=20):
    """逐个判断：每个对话都过一遍 task_judge 再排（#1037 的 task_pick）。索引的自校验、测试拿它对结果。"""
    busy, waiting = [], []
    chats = pf.chats_view()
    for cid, m in chats.items():
        if keep and not keep(cid):
            continue
        j = task_judge(pf, cid, m)
        if j:
            (busy if j[0] == "busy" else waiting).append((cid, m.get("last_active") or "", j[1]))
    busy.sort(key=lambda x: x[1], reverse=True)
    waiting.sort(key=lambda x: x[1], reverse=True)
    waiting.sort(key=lambda x: task_group(x[2]))
    totals = (len(waiting), sum(1 for x in waiting if x[2] == "ask"), sum(1 for x in waiting if x[2]))
    return task_out(pf, chats, [x[0] for x in busy], [x[0] for x in waiting], totals, limit)


def task_pick(pf, acct=None, limit=20):
    """tasks 里贵的那部分：在干活的（只给编号）和等你处理的前 limit 个（给整行），算好总数。
    从平台维护的索引里取（#1040），不再把全部对话过一遍；整行 chat_view 只给要返回的这些算（#1037）。"""
    return pf.task_index.pick(acct, limit)


def tasks(pf, keep=None, limit=20, pick=None, detail=False):
    """给应用的「任务」（#1028）：在干活的、等你处理的对话（和 Agent 的、临时对话都算），口径同网页任务面板和角标。
    等你处理的先放等你确认的（attention 是 ask），再放新回答，再按最近排，只给前 limit 个，另给总数。
    fresh_total（新回答，含等你确认的）就是网页任务面板角标没在干活时的数。
    pick：task_pick 算好的（几个请求共用一份），不给就逐个判断。在干活的那几行每次现取：正在做哪一步、卡没卡住随时在变（#1037）。
    detail：桌面组件这类要直接显示内容的（#1095），在干活的行加 steps，等你处理的行加 answer。"""
    p = pick or task_scan(pf, keep, limit)
    chats, settings = pf.chats_view(), pf.ViewSettings()
    busy = [pf.chat_view(cid, m=chats[cid], settings=settings) for cid in p["busy"] if cid in chats]
    busy = [v for v in busy if busy_now(v)]
    out = {**p, "busy": busy}
    if detail:                                # 卡片内容（#1095）：在干活的带这一轮最近几步，等你处理的带最近一条回答
        prog = pf.channel.progress_of
        out["busy"] = [dict(r, steps=list((prog.get(r["id"]) or {}).get("steps") or [])[-5:]) for r in busy]
        out["waiting"] = [dict(r, answer=pf.channel.logs.last_answer(r["id"])) for r in p["waiting"]]
    return out


def day(pf, d, keep=None, everything=True, acct=None):
    """某一天（#240）：那天聊过的对话（几点到几点、发了几条、Token）、按小时的分布、这台电脑那天的 Token、
    那天标为已完成的对话（#369）。"""
    rows, hours = [], [0] * 24
    chats = pf.chats()
    summaries = {cid: summary(pf.channel.logs, cid) for cid in chats}
    own = _sid_owners(chats, summaries)
    for cid, m in chats.items():
        if not _counted(cid, m, keep) or m.get("mention_of") or m.get("review"):
            continue
        s = summaries[cid]
        sp = (s.get("spans") or {}).get(d)
        if not sp:
            continue
        for i, n in enumerate((s.get("hours") or {}).get(d) or []):
            hours[i] += n
        used = tokens.of_sessions(_sids(cid, m, s, own)).get(d) or [0, 0]
        rows.append({"id": cid, "title": m.get("title") or "新对话", "agent": m.get("agent"), "brief": m.get("brief"),
                     "first": sp[0], "last": sp[1], "msgs": (s.get("days") or {}).get(d, 0), "tokens": used,
                     "created": (m.get("created") or "")[:10] == d, "archived": bool(m.get("archived"))})
    rows.sort(key=lambda r: -r["last"])
    tk = None
    if tokens.ready():
        tk = tokens.days().get(d) or [0, 0] if everything else \
            [sum(r["tokens"][0] for r in rows), sum(r["tokens"][1] for r in rows)]
    reviews = [pf.chat_view(cid) for cid, m in chats.items() if covers(m, d) and _counted(cid, m, keep)]
    return {"date": d, "chats": rows, "hours": hours, "tokens": tk, "reviews": reviews,   # 复盘到这一天的对话（#268、#364）
            "done": done_on(pf, d, d, keep, acct, chats)}


# ----- 已完成（#369，以前叫归档） -----
# 对话标为已完成时往完成记录里记一条（当时的标题、Agent、来源），取消就删；到期自动清理掉对话后记录还在，
# 任务面板的统计和复盘照样算。内部字段还叫 archived / archived_at，老数据不用迁移。

def done_file(pf):
    return os.path.join(registry.pdir(pf.home), "done.json")


def _date(ts):
    return datetime.date.fromtimestamp(ts).isoformat()


def done_records(pf, keep=None, acct=None, chats=None):
    """对话编号 → {at, title, agent, source, account}。还没记进去的老的已完成对话，用 archived_at 补上。
    keep 给了就只要这个账号的：还在的对话按 keep，已经清理掉的按记下的账号。"""
    try:
        recs = dict(registry.load_json(done_file(pf)))
    except (OSError, ValueError, TypeError):
        recs = {}
    chats = pf.chats() if chats is None else chats
    for cid, m in chats.items():
        if m.get("archived") and m.get("archived_at") and cid not in recs:
            recs[cid] = {"at": m["archived_at"], "title": m.get("title") or "新对话", "agent": m.get("agent"), "source": "网页"}
    marks = registry.read_state(pf.home).get("marks") or {}
    for cid, mk in marks.items():
        if mk.get("archived") and mk.get("archived_at") and cid not in recs:
            recs[cid] = {"at": mk["archived_at"], "title": mk.get("title") or "别处的对话", "agent": None, "source": None}
    out = {}
    for cid, r in recs.items():
        if not isinstance(r, dict) or not isinstance(r.get("at"), (int, float)):
            continue
        if keep and not (keep(cid) if cid in chats else (r.get("account") or None) == acct):
            continue
        out[cid] = r
    return out


def done_on(pf, start, end, keep=None, acct=None, chats=None):
    """start～end 这几天标为已完成的对话，按完成时间排。gone：对话已经清理掉了，打不开。"""
    chats = pf.chats() if chats is None else chats
    marks = registry.read_state(pf.home).get("marks") or {}
    rows = []
    for cid, r in done_records(pf, keep, acct, chats).items():
        if not start <= _date(r["at"]) <= end:
            continue
        m = chats.get(cid)
        gone = (marks.get(cid) or {}).get("hidden", False) if cid.startswith("x:") else m is None
        rows.append({"id": cid, "at": r["at"], "title": (m or {}).get("title") or r.get("title") or "新对话",
                     "agent": (m or {}).get("agent") or r.get("agent"), "source": r.get("source"), "gone": bool(gone)})
    rows.sort(key=lambda x: x["at"])
    return rows


# ----- 全局（#426）：总台这类 Agent 一次看清等你处理、在干活、今天做完的，口径和任务面板一样 -----
WAIT_MAX = 30


def _dur(secs):
    m = int(secs) // 60
    return "不到 1 分钟" if m < 1 else f"{m} 分钟" if m < 60 else f"{m // 60} 小时" + (f" {m % 60} 分钟" if m % 60 else "")


def overview(pf, keep=None, acct=None, here=None):
    """overview 工具的文字：等你处理（新的在前）、在干活、今天标为已完成的。here 是问的那个对话，它自己在干活不算。
    要在主循环里调：_board_marks 里的 crew 会清理 mentions.where。"""
    from .agents import get as agent_get

    def who(aid):
        a = agent_get(aid) if aid else None
        return a["name"] if a else "临时对话"

    def head(cid, m):
        return f"「{m.get('title') or '新对话'}」（{who(m.get('agent'))}），链接：{_href(cid, m.get('agent'))}，open_chat id={cid}"

    ch, now = pf.channel, time.time()
    t0 = getattr(ch, "turn_t0", {})
    chats = pf.chats()
    wait, busy = [], []
    for cid, m in chats.items():
        if cid == here or keep and not keep(cid):
            continue
        kind = board_kind(ch.logs, cid, m)    # 和任务面板同一个口径（#526）；没列出来的定时任务在干活时也说
        sched = m.get("schedule") and not (m.get("mention_of") or m.get("project") or m.get("helper") or m.get("side_of"))
        if not kind and not sched:
            continue
        marks = pf._board_marks(cid, m) if kind and not m.get("archived") else {}
        crew = marks.get("crew") or []
        att = marks.get("attention")
        if not m.get("archived"):
            if isinstance(m.get("limit"), dict) and not m.get("busy"):
                busy.append(head(cid, m) + "，" + limits.text(m["limit"].get("until") or 0))
            for member in marks.get("limited_crew", []):
                busy.append(head(cid, m) + f"，群里的{who(member['agent'])}" + member["text"])
        if att == "ask":
            wait.append((now, head(cid, m) + "，等你批准"))
        elif m.get("busy") or crew:
            line = head(cid, m)
            if m.get("busy"):
                if t0.get(cid):
                    line += f"，干了 {_dur(now - t0[cid])}"
                doing = ((ch.progress_of.get(cid) or {}).get("steps") or [None])[-1]
                if doing:
                    line += f"，正在：{doing}"
            for c in crew:
                line += f"，群里的{who(c['agent'])}在干活" + (f"（{c['doing']}）" if c.get("doing") else "")
            stall = pf._stall(cid)
            if stall:
                line += f"，卡在「{stall['step']}」{_dur(stall['secs'])}了"
            busy.append(line)
        elif marks.get("answered") or kind == "direct" and att:   # 子对话直接聊的：答完没看、出错算（同上 open_rows）
            s = summary(ch.logs, cid)
            state = "出错停下了" if att == "err" else "回答了你还没看" if marks.get("unread") else "回答过了，还没标完成"
            line = head(cid, m) + f"，{_clock(s.get('answer_at') or 0, True)} {state}"
            if m.get("brief"):
                line += f"，进度：{m['brief']}"
            wait.append((s.get("answer_at") or 0, line))
    wait.sort(key=lambda x: -x[0])
    today = datetime.date.today().isoformat()
    done = done_on(pf, today, today, keep, acct, chats)

    out = [f"现在是 {time.strftime('%m-%d %H:%M')}，这台电脑上的对话："]
    out.append(f"\n## 等你处理（{len(wait)} 件）")
    out += [f"- {x}" for _, x in wait[:WAIT_MAX]] or ["没有"]
    if len(wait) > WAIT_MAX:
        out.append(f"（还有 {len(wait) - WAIT_MAX} 件更早的没列出来）")
    out.append(f"\n## 在干活（{len(busy)} 件）")
    out += [f"- {x}" for x in busy] or ["没有"]
    out.append(f"\n## 今天做完（{len(done)} 件）")
    out += [f"- {_clock(r['at'], False)} {r['title']}（{who(r.get('agent'))}）"
            + ("，对话已清理" if r["gone"] else f"，链接：{_href(r['id'], r.get('agent'))}") for r in done] or ["没有"]
    return "\n".join(out)


# ----- 复盘（#241、#364） -----
# 复盘是一个普通对话：用户发 `/review 要求`（任务面板某一天的「复盘」按钮会把模板填进输入框），
# Agent 自己从要求里判断日期范围，用 review_material 按范围拉材料（各台电脑上的），要细看再 open_chat。
# meta 的 review 记它复盘过的日期范围（Agent 每次拉材料时合进去）；以前按天的老复盘 review 是那一天的日期。

DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
COMMAND = re.compile(r"/review(?=\s|$)\s*")
RANGE_MAX = 92                                # 一次最多拉这么多天

RULES = """写法：先结论后证据，每个判断点名是哪个对话；没发现就说没有，不为了凑格式硬写；每部分最多 3–5 条。
材料不够时用 open_chat 打开那个对话看全过程；查不到就写「不确定」，不要猜。"""
# 材料里每个对话有链接，提到时写成能点的（#284）
LINK_NOTE = "材料里每个对话都带了链接。提到某个对话时，把它写成 [对话标题](链接)，点了就能打开那个对话。"
WEEKDAYS = "一二三四五六日"


def note(now=None):
    """接在 /review 要求后面交给 Agent、不进记录的说明：今天几号、怎么拉材料、怎么写。"""
    t = datetime.date.fromtimestamp(now or time.time())
    return (f"（这是一次复盘，上面是用户的要求。今天是 {t.isoformat()}，星期{WEEKDAYS[t.weekday()]}。"
            "先从要求里判断要复盘哪段日期（没说就是今天；「这一周」从本周一算起，「上周」是上周一到上周日），"
            "再用 review_material 按日期范围拉这段时间各个对话的材料（这段时间标为已完成的对话、"
            "各个对话的标题、是否已完成、进度、用户说的话、最后的回答），"
            "回答开头写一句复盘的是哪几天。）\n\n" + RULES + "\n\n" + LINK_NOTE)


def span(m):
    """这个复盘对话覆盖的日期范围 (起, 止)；不是复盘、或者还没拉过材料的返回 None。"""
    r = m.get("review")
    if isinstance(r, str) and DAY.fullmatch(r):
        return r, r
    if isinstance(r, list) and len(r) == 2 and all(isinstance(x, str) and DAY.fullmatch(x) for x in r):
        return r[0], r[1]
    return None


def covers(m, d):
    s = span(m)
    return bool(s and s[0] <= d <= s[1])


def merged(m, start, end):
    """拉了一次 start～end 的材料后，这个复盘对话覆盖的范围（和以前的合起来）。"""
    s = span(m)
    return [min(start, s[0]), max(end, s[1])] if s else [start, end]


def check_range(start, end):
    """检查日期范围，返回 (起, 止)；不对抛 ValueError。"""
    start, end = (start or "").strip(), (end or start or "").strip()
    try:
        a, b = datetime.date.fromisoformat(start), datetime.date.fromisoformat(end)
    except ValueError:
        raise ValueError("日期写成 2026-01-31 这样。")
    if a > b:
        a, b = b, a
    if (b - a).days >= RANGE_MAX:
        raise ValueError(f"一次最多拉 {RANGE_MAX} 天，分几段拉。")
    return a.isoformat(), b.isoformat()


# 任务面板「复盘」按钮旁边的提示词模板（#263 的几套视角，#364 起是模板）：{date} 换成那一天
VIEWS = [
    {"id": "summary", "name": "工作总结", "desc": "完成了什么、还挂着什么、明天先做什么",
     "prompt": """复盘 {date} 这一天。用要点写，分三部分：
## 完成了什么
标为已完成的对话，加上别的做成了的事。
## 还挂着什么
没标完成的事各到了哪一步；卡在我这里的（要我决定、确认或提供什么）放前面。
## 明天建议先做

也可以看看前几天，连着几天没动的事要指出来。"""},
    {"id": "rethink", "name": "换个角度看看", "desc": "跳出原来的思路，看方向本身还对不对",
     "prompt": """复盘 {date} 这一天。你是没参与过这些对话的旁观者：不要顺着对话里原来的思路往下想，只看事实。

## 可能该退一步的事
哪些事在原方案上反复打补丁、越修越多？
## 当初的前提
这些事开始时基于什么判断？现在哪些前提已经变了，或者被推翻了？
## 在猜的地方
哪些决定是凭感觉做的，其实花一点工夫就能量出来？
## 如果从零开始
今天重做这件事，还会这么选吗？继续原方向和换方向，各要付出什么？

只挑真正值得重新审视的一两件事，不用每件都审。"""},
    {"id": "time", "name": "时间花在哪", "desc": "投入和产出对不对得上",
     "prompt": """复盘 {date} 这一天的投入，看每个对话几点到几点。

## 时间去哪了
按事情粗分，标出哪些是主动推进、哪些是被动应付。
## 最值的一件，最不值的一件
各说理由。
## 碎片化
有没有频繁切换、同时开太多、聊了很多却没有产出的？
## 明天怎么分配更好

不评价人，只看投入和产出对不对得上。"""},
    {"id": "repeat", "name": "反复出现的问题", "desc": "跨几天看，哪些问题不是偶然",
     "prompt": """复盘 {date} 和它前面 7 天，看哪些问题不是偶然。

## 重复出现的卡点
同一类问题出现了几次，各在哪几天、哪几个对话。
## 返工
做了又改的事，根源是什么：需求不清、验收标准没说、方案没想透，还是外部原因。
## 连着几天没动的事
是被搁置了，还是在等别人。
## 建议固定下来的做法
哪一条变成规则、清单或 Skill，以后就能避免。

只写有两次以上证据的，一次的不算。"""},
    {"id": "agent", "name": "我和 Agent 怎么配合", "desc": "怎么用 Agent 更省力",
     "prompt": """复盘 {date} 这一天我和 Agent 的配合，看我说的话和它最后的回答，需要时打开对话看全过程。

## 说得不清楚的指令
哪几次因为我没说清楚，它做偏了或者来回确认。
## 我手动做了、本可以交给它的事
## 它常犯的错
哪几种问题反复出现，适合写进它的角色说明或 Skill。
## 一条最值得马上改的
给出可以直接粘贴的角色说明或 Skill 文本。

对我和对它都要坦率，不客套。"""},
]
VIEW_MAX, NAME_MAX, PROMPT_MAX = 12, 20, 4000


def views(cfg):
    """复盘的提示词模板（#364 以前叫视角）：自带的，叠上用户改过、新加的（全局设置 review_views，按顺序存）。
    以前只有一套时存的 review_prompt，当作改过的「工作总结」。以后再加自带视角，没存过的接在后面。"""
    builtin = {v["id"]: v for v in VIEWS}
    saved = cfg.get("review_views")
    if not isinstance(saved, list):
        saved = [{"id": v["id"]} for v in VIEWS]
        if cfg.get("review_prompt"):
            saved[0]["prompt"] = cfg["review_prompt"]
    out, seen = [], set()
    for s in saved:
        b = builtin.get(s.get("id"))
        if not (b or s.get("prompt")) or s.get("id") in seen:
            continue
        seen.add(s["id"])
        out.append({"id": s["id"], "name": s.get("name") or b["name"], "desc": (b or {}).get("desc", ""),
                    "prompt": s.get("prompt") or b["prompt"], "builtin": bool(b), "default": b and b["prompt"]})
    out += [dict(v, builtin=True, default=v["prompt"]) for v in VIEWS if v["id"] not in seen]
    return out


def clean_views(items):
    """网页存回来的模板：检查一遍，自带的没改就不存（以后默认的更新了能跟上），新加的给个编号。"""
    if not isinstance(items, list) or not items:
        raise ValueError("至少要有一个模板。")
    if len(items) > VIEW_MAX:
        raise ValueError(f"模板最多 {VIEW_MAX} 个。")
    builtin = {v["id"]: v for v in VIEWS}
    out, names = [], set()
    for it in items:
        name = " ".join(str(it.get("name") or "").split())[:NAME_MAX]
        prompt = str(it.get("prompt") or "").strip()[:PROMPT_MAX]
        if not name:
            raise ValueError("每个模板都要有名字。")
        if name in names:
            raise ValueError(f"有两个模板都叫「{name}」。")
        names.add(name)
        b = builtin.get(it.get("id"))
        if not b and not prompt:
            raise ValueError(f"「{name}」还没写提示词。")
        if b:
            out.append({"id": b["id"], **({"name": name} if name != b["name"] else {}),
                        **({"prompt": prompt} if prompt and prompt != b["prompt"].strip() else {})})
        else:
            vid = it.get("id") if str(it.get("id") or "").startswith("v-") else "v-" + uuid.uuid4().hex[:8]
            out.append({"id": vid, "name": name, "prompt": prompt})
    return out


MATERIAL_MAX = 60000


def _clock(ts, multi):
    return time.strftime("%m-%d %H:%M" if multi else "%H:%M", time.localtime(ts))


def _href(cid, aid):
    return f"#/agents/{quote(aid, safe='')}/{quote(cid, safe='')}" if aid else f"#/chats/{quote(cid, safe='')}"   # 和网页 boardHref 一样（#284）


def done_material(pf, start, end, keep=None, acct=None, chats=None):
    """复盘材料开头：这段时间标为已完成的对话（#369），已经清理掉的也列，标明打不开。"""
    from .agents import get as agent_get
    rows = done_on(pf, start, end, keep, acct, chats)
    if not rows:
        return ""
    out = [f"这段时间标为已完成的对话（{len(rows)} 个）："]
    for r in rows[:DONE_MAX]:
        a = agent_get(r["agent"]) if r.get("agent") else None
        who = "、".join(x for x in [a["name"] if a else "临时对话" if not r["id"].startswith("x:") else "",
                                    r.get("source") if r.get("source") not in (None, "网页") else ""] if x)
        line = f"- {_clock(r['at'], start != end)} 完成：{r['title']}" + (f"（{who}）" if who else "")
        line += "，对话已清理，打不开" if r["gone"] else f"，链接：{_href(r['id'], r.get('agent'))}"
        out.append(line)
    if len(rows) > DONE_MAX:
        out.append(f"（还有 {len(rows) - DONE_MAX} 个没列出来）")
    return "\n".join(out)


DONE_MAX = 80


def material(pf, start, end, keep=None, local=True, acct=None):
    """start～end 这几天的复盘材料（#364，以前只有一天）：这段时间完成了哪些对话（#369），
    每个对话的标题、谁、什么时候、是否已完成、一句话进度、这几天我说的话、最后的回答。
    侧边对话（#478）挂在主对话下面：它们标题都叫「侧边对话」、open_chat 打不开，单独列出来认不出是哪件事。
    local：给这台电脑上的 Agent 用，带 open_chat 的编号（别的电脑上的对话它打不开）。"""
    from .agents import get as agent_get
    multi = start != end
    chats = pf.chats()

    def ok(cid, m):
        return _counted(cid, m, keep) and not m.get("mention_of") and not m.get("review")

    def spans_in(cid):
        spans = summary(pf.channel.logs, cid).get("spans") or {}
        return {d: spans[d] for d in spans if start <= d <= end}

    sides = {}                                # 主对话 → [(起, 止, 侧边对话, 各天)]
    for cid, m in chats.items():
        of = m.get("side_of")
        if of and of in chats and ok(cid, m) and ok(of, chats[of]):
            sp = spans_in(cid)
            if sp:
                sides.setdefault(of, []).append((min(a for a, _ in sp.values()), max(b for _, b in sp.values()), cid, sp))
    found = []
    for cid, m in chats.items():
        if not ok(cid, m) or m.get("side_of") in chats:   # 侧边对话跟着主对话走；主对话不算的（复盘对话等）它也不算
            continue
        own, sub = spans_in(cid), sorted(sides.get(cid) or [])
        every = list(own.values()) + [v for x in sub for v in x[3].values()]
        if every:
            n_days = len(set(own) | {d for x in sub for d in x[3]})
            found.append((min(a for a, _ in every), max(b for _, b in every), n_days, cid, m, sub))
    found.sort(key=lambda x: x[0])

    def talk(cid, n_ask, ask_len, ans_len):
        """这段时间我说的话（最后 n_ask 句）和最后的回答，几行。"""
        rows = [x for x in pf.channel.logs.read(cid)
                if start <= time.strftime("%Y-%m-%d", time.localtime(x.get("at") or x.get("done_at") or 0)) <= end]
        asks = [ask_preview(x.get("text")) for x in rows if x.get("type") == "user" and not x.get("by") and x.get("text")]
        ans = next((x.get("text") for x in reversed(rows) if x.get("type") == "answer" and x.get("text")), "")
        out = []
        if len(asks) > n_ask:
            out.append(f"（这几天我说了 {len(asks)} 句，下面是最后 {n_ask} 句）" if multi else f"（我说了 {len(asks)} 句，下面是最后 {n_ask} 句）")
        out += [f"我说：{t[:ask_len]}" for t in asks[-n_ask:]]
        if ans:
            out.append("最后的回答：" + " ".join(ans.split())[:ans_len])
        return out

    def build(n_ask, ask_len, ans_len):
        out = []
        for first, last, n_days, cid, m, sub in found:
            a = agent_get(m["agent"]) if m.get("agent") else None
            head = f"### {m.get('title') or '新对话'}（{a['name'] if a else '临时对话'}，{_clock(first, multi)}–{_clock(last, multi)}"
            head += f"，聊了 {n_days} 天）" if n_days > 1 else "）"
            part = [head, "链接：" + _href(cid, m.get("agent")),
                    f"状态：已完成（{_clock(m['archived_at'], True)} 标的）" if m.get("archived") and m.get("archived_at")
                    else "状态：已完成" if m.get("archived") else "状态：还没标完成"]
            if local:
                part.append(f"open_chat id={cid}")
            if m.get("brief"):
                part.append(f"进度：{m['brief']}")
            mine = talk(cid, n_ask, ask_len, ans_len)
            if not mine and sub:
                mine = ["（这段时间主对话里没有新内容，只在侧边对话里问过）"]
            part += mine
            for i, (s0, s1, sc, _) in enumerate(sub):
                part.append(f"#### 侧边对话{f' {i + 1}' if len(sub) > 1 else ''}（{_clock(s0, multi)}–{_clock(s1, multi)}，"
                            "在这个对话旁边另开问的，打不开，以这里为准）")
                part += talk(sc, n_ask, ask_len, ans_len)
            out.append("\n".join(part))
        return out

    done = done_material(pf, start, end, keep, acct, chats)
    room = MATERIAL_MAX - len(done)
    parts = build(6, 200, 600)
    if len("\n\n".join(parts)) > room:                 # 范围长、对话多：每个对话少带一点
        parts = build(3, 120, 300)
    text, kept = done, 0
    for p in parts:
        if len(text) + len(p) + 2 > MATERIAL_MAX:
            break
        text, kept = text + ("\n\n" if text else "") + p, kept + 1
    if kept < len(parts):
        text += f"\n\n（太长了，后面还有 {len(parts) - kept} 个对话没列出来，把日期范围缩小分几次拉。）"
    return text


# ----- 一句话进度 -----

PROMPT = """下面是一个对话里用户最近说的话和助手最近的回答。用一句中文概括这件事现在的进度，给用户在任务面板上扫一眼用：
在做什么、到哪一步了、下一步在等谁（等用户确认 / 等用户提供什么 / 已完成）。
不超过 40 个字，不要标点以外的符号。提到用户时用「你」（比如「等你确认」），不要写「用户」「助手」，直接写事情本身。只输出这一句。

用户最近说的：
{user}

助手最近的回答：
{answer}"""

TITLE_PROMPT = """

另外给这个对话起一个标题，放在对话列表里让用户认出是哪件事：不超过 16 个字，说清楚在做什么事，不要标点、引号。
这个对话开头用户说的：
{first}

按这个格式输出两行，不要别的：
进度：……
标题：……"""


TAG_PROMPT = """

另外从下面这些标签里挑一个最符合这件事类型的，原样写出名字；都不太合适就写「无」，不要自己起新的：
{tags}"""


async def make_brief(user, answer, first=None, tags=None):
    """一句话进度；first（对话开头几句）给了就顺便起标题，tags（已有的标签）给了就顺便挑一个（#880），返回 (进度, 标题, 标签)。"""
    from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, TextBlock, query
    from .session import CLI
    opts = ClaudeAgentOptions(model=BRIEF_MODEL, max_turns=1, allowed_tools=[], setting_sources=[],
                              cwd=os.path.expanduser("~"), cli_path=CLI, permission_mode="default", env=PLAIN_TEXT,
                              extra_args={"no-session-persistence": None})   # 不留对话记录，否则主目录的 Agent 会把它们列成终端对话（#67）
    prompt = PROMPT.format(user=user[-1500:], answer=answer[-3000:])
    if first or tags:
        prompt = prompt.replace("只输出这一句。", "")
    if first:
        prompt += TITLE_PROMPT.format(first=first[:1500])
    if tags:
        prompt += TAG_PROMPT.format(tags="、".join(tags))
    if first or tags:
        prompt = prompt.replace("按这个格式输出两行，不要别的：\n进度：……\n标题：……", "")
        prompt += "\n\n按这个格式输出，不要别的：\n进度：……" + ("\n标题：……" if first else "") + ("\n标签：……" if tags else "")
    text = ""
    async for m in query(prompt=prompt, options=opts):
        if isinstance(m, AssistantMessage):
            for b in m.content:
                if isinstance(b, TextBlock):
                    text += b.text
    clean = lambda t, n: " ".join(t.split()).strip("「」\"'“”")[:n]
    if not first and not tags:
        return clean(text, 60), None, None
    brief = title = tag = ""
    for line in text.splitlines():
        k, _, v = line.partition("：")
        if k.strip() == "进度":
            brief = v
        elif k.strip() == "标题":
            title = v
        elif k.strip() == "标签":
            tag = clean(v, 30).lstrip("#＃")
    return clean(brief, 60), clean(title, 30) or None, tag if tags and tag in tags else None


def renamed(m, first):
    """用户自己起过名：改名时记了 title_set；这个功能之前改的名字，看它是不是第一句话开头（默认标题就是第一句话）。"""
    t = (m.get("title") or "").rstrip("…")
    return bool(m.get("title_set") or t and not m.get("title_auto") and not " ".join(first.split()).startswith(t))


PLAIN_TEXT = {"CLAUDE_CODE_DISABLE_ATTACHMENTS": "1"}   # 对话文字里的 @路径 就是文字，不当成要附上的文件（#995）
TITLE_ROUNDS = 3          # 前三轮每轮回答完重新起标题，之后固定；手动改过名（title_set）的不动


async def refresh_brief(pf, cid):
    """这一轮回答完了：更新这个对话的一句话进度。同时最多两个在跑。"""
    global _brief_lock
    if _brief_lock is None:
        _brief_lock = asyncio.Semaphore(2)
    m = pf.chats().get(cid)
    if not m or not top_level(m, cid):
        return
    rows = pf.channel.logs.read(cid)
    ans = next((r for r in reversed(rows) if r.get("text") and (r.get("type") == "answer"   # 群成员的回答也算（#192）
                or r.get("type") == "mention" and r.get("state") == "done")), None)
    if not ans:
        return
    user = next((r.get("text") or "" for r in reversed(rows) if r.get("type") == "user" and r.get("at", 0) <= ans.get("at", 0)), "")
    cut = m.get("fork_row") if m.get("parent") else None   # 分叉出来的：复制过来的问题不算，按分出来以后说的起标题（#504）
    asks = [r.get("text") or "" for r in rows if r.get("type") == "user" and not r.get("by")
            and (cut is None or (r.get("at") or 0) > cut)]
    first = "\n".join(asks[:TITLE_ROUNDS]) if asks and len(asks) <= TITLE_ROUNDS and not renamed(m, asks[0]) else None
    # 自动打标签（#880，设置里打开才有）：和标题一样前三轮挑，手动改过标签的不动
    pick = tags_mod.vocab() if (tags_mod.auto_on() and asks and len(asks) <= TITLE_ROUNDS and not m.get("tags_set")
                                and (not m.get("tags") or m.get("tags_auto"))) else None
    async with _brief_lock:
        try:
            brief, title, tag = await asyncio.wait_for(make_brief(user, ans["text"], first, pick or None), 90)
        except Exception:
            log.warning("一句话进度没生成出来", exc_info=True)
            return
    chats = pf.chats()
    if cid not in chats or not (brief or title or tag):
        return
    if brief:
        chats[cid]["brief"], chats[cid]["brief_at"] = brief, time.time()
    if title and not chats[cid].get("title_set"):
        chats[cid]["title"], chats[cid]["title_auto"] = title, True
    if tag and pick and tag in pick and not chats[cid].get("tags_set") and (not chats[cid].get("tags") or chats[cid].get("tags_auto")):
        chats[cid]["tags"], chats[cid]["tags_auto"] = [tag], True
    pf.store.write(chats)
    pf.channel.events.publish({"type": "brief", "chat": cid, "brief": chats[cid].get("brief"), "title": chats[cid].get("title"),
                               "tags": chats[cid].get("tags") or []})
