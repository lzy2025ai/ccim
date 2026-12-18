"""智能体平台的定时任务（三期，方案见 docs/智能体平台-产品方案.md）。

定时任务存在平台 state.json 的 schedules 里（只在主循环里改），每次运行一条记录（web/schedule-<编号>.jsonl，run 同一个 id 会被更新）。
平台进程里一个循环每 30 秒看一次：到点了就跑，然后按频率算下一次（next_run，存盘）。电脑睡着、ccim 没在运行错过了的，
醒来发现已经过点就补跑一次（catchup），不管错过几次只补一次——下一次总是从「现在」往后算。

给 Agent 的：默认每次一个新网页对话 s-<任务>-<运行>（session=new），不进对话列表；
选了接着同一个（session=same，记得之前跑过的，#132）就一直用 s-<任务>-<Agent>，它进对话列表，
用户也能在里面接着问；每次运行在对话里记成定时任务那条提问、加一个章节，连续两次出错就换个新会话。这些对话 meta 里都有 schedule。给项目的：走项目派活（一起做，不对比），等各人都做完。
deliver 里有 feishu / weixin 的，做完用这个 Agent 接的机器人私聊主人（channels.send_once）。
给对话的（kind=chat，Agent 用 ccim schedule 在网页对话里建的，#122）：默认每次开一个新会话跑（#632，每次运行一个 s-<任务>-<运行>，
同一个 Agent、同一个工作目录，只带任务说明），过程和回答照样显示在那个对话里（WebChannel.shown_in）；
动态里回复那次结果交给那次运行的会话答；那个对话的会话下次开口时带上它没看过的结果和动态里的问答（unseen）。session=same 是接着那个对话的上下文跑。
quiet：提示里让它没有值得说的就只回 QUIET，这种回答网页不记（WebChannel.send_text），对话里那条任务也去掉，也不发飞书、微信。
"""
import asyncio, datetime as dt, logging, os, re, time, uuid

from . import agents, notewrite, registry

log = logging.getLogger("ccim.schedules")

TICK = 30
CATCHUP_AFTER = 300                          # 比预定时间晚这么多秒才跑，算补跑
FREQS = ("daily", "workday", "weekly", "monthly", "once", "every")
EVERY = (5, 24 * 60)                         # 每隔几分钟：最少、最多
QUIET = "[无需通知]"
# 动态（#520）：信息流里每条只显示第一句和后面几行，让结论放在最前面
FEED_NOTE = "\n\n（回答的第一行用一句话写最重要的结论，不加标题符号，后面再展开。）"
FEED_DAYS = 30            # 动态里显示最近几天的
FEED_MAX = 80
IMG_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp")
QUIET_NOTE = (f"\n\n（这是定时任务到点自动发来的，用户这时不一定在看。这次没有值得告诉用户的新情况时，"
              f"只回复「{QUIET}」这几个字，不要别的；有就照常回答。）")
PROJECT_WAIT = 4 * 3600                      # 项目任务最多等这么久
SEEN_LIMIT = 1500                            # 带给原对话会话的每次结果最多这么多字
SEEN_MAX = 3                                 # 最多带最近几次
RUN_TIMEOUT = 2 * 3600                       # 交给 Agent、每次新开会话的运行最多等这么久（#847）
SETTLE_GAP, SETTLE_POLL = 3, 5               # 等后台任务：停下后再看一眼的间隔、轮询间隔（秒）
RUN_RECORDS = 100                            # 每个任务留最近这么多次的运行记录（#847）
NOTE_PROMPT = ("\n\n（这次的结果会写进用户的笔记。整件事做完后，最后一条回答的第一行写「标题：」加一句话标题，"
               "后面接正文；中途的「等一下」「在等后台任务」之类的话不要用这个格式。不要自己去改笔记文件。）")
RUN_KEEP = 60                                # 每个任务最多留这么多次运行的会话（收藏的另算），也不超过动态的天数
# 新开会话跑时，从原对话带过去的设置：同一个 Agent、工作目录、知识库、模型和权限
FRESH_KEYS = ("agent", "cwd", "temp", "account", "kbs", "app", "app_note", "model", "effort", "perm", "perm_once")


def listed(cid, meta):
    """定时任务「接着同一个对话」的那个对话进对话列表（#132）；每次新开的不进。"""
    return bool(meta.get("schedule")) and cid == f"s-{meta['schedule']}-{meta.get('agent')}"


def split_quote(text):
    """开头的引用（> 行）和后面的话分开。"""
    lines = text.split("\n")
    i = 0
    while i < len(lines) and lines[i].startswith(">"):
        i += 1
    return "\n".join(lines[:i]), "\n".join(lines[i:]).strip()


def feed_hidden(rows, shown):
    """在动态里回复的那几轮（#520）：对话里不显示，从那条动态点「去对话回复」带进来的（shown）照常显示。
    从那句回复起到下一句别的话之前（回答、过程卡片等）都藏起来。"""
    out, hide, shown = [], False, set(shown or ())
    for r in rows:
        if r.get("type") == "user":
            hide = bool(r.get("feed_run")) and r["feed_run"] not in shown
        if not hide or r.get("type") == "card" and r.get("buttons") or r.get("type") == "secret" and r.get("state") == "pending":
            out.append(r)                     # 等你批准的卡片照常显示，不然在对话里找不到
    return out


def is_quiet(text):
    return (text or "").strip().strip("。.").strip() == QUIET


def _ts(text):
    """registry.now() 记的时间转成时间戳，认不出来的当成现在（不误删）。"""
    try:
        return dt.datetime.fromisoformat(str(text)).timestamp()
    except ValueError:
        return time.time()


def _chaptered(s):
    """发到已有对话、群聊的每次运行标成章节（#355），好按日期找；每隔几分钟跑的不加，免得目录被刷满。"""
    return s.get("freq") != "every"


def _chapter_name(s, at, shared):
    """任务自己的对话里只有它，写日期时间就行；和别的消息混在一起的对话里带上任务名。"""
    day = time.strftime("%m-%d", time.localtime(at))
    return f"{s['name']} · {day}" if shared else time.strftime("%m-%d %H:%M", time.localtime(at))


class Problem(Exception):
    """给用户看的错误。"""


def next_time(s, after):
    """按频率算 after 之后的下一次运行时间（本地时间），返回时间戳；只跑一次且已经过了的返回 None。"""
    if s["freq"] == "every":
        return after + s["every"] * 60
    hh, mm = (int(x) for x in s["time"].split(":"))
    base = dt.datetime.fromtimestamp(after)
    if s["freq"] == "once":
        d = dt.datetime.strptime(s["date"], "%Y-%m-%d").replace(hour=hh, minute=mm)
        return d.timestamp() if d.timestamp() > after else None
    day = base.replace(hour=hh, minute=mm, second=0, microsecond=0)
    for i in range(0, 400):
        c = day + dt.timedelta(days=i)
        if c.timestamp() <= after:
            continue
        wd = c.weekday()
        if (s["freq"] == "daily" or (s["freq"] == "workday" and wd < 5) or (s["freq"] == "weekly" and wd in s["days"])
                or (s["freq"] == "monthly" and c.day == s["dom"])):
            return c.timestamp()
    return None


class Schedules:
    def __init__(self, pf):
        self.pf = pf
        self.running = {}                     # 运行编号 → 正在跑的 asyncio 任务
        self.loop_task = None
        self._summaries = {}                  # 只留计算摘要用的字段，不缓存回答全文
        self.ver = 0                          # 任务和运行有变化就加 1，应用用它判断要不要重新拉列表（#847）
        self.boot = uuid.uuid4().hex[:6]

    # ----- 存取（主循环里） -----

    def all(self):
        return registry.read_state(self.pf.home).get("schedules") or {}

    def _write(self, data):
        registry.write_state(self.pf.home, schedules=data)

    def get(self, sid):
        s = self.all().get(sid)
        if not s:
            raise Problem("找不到这个定时任务。")
        return dict(s, id=sid)

    def _log(self, sid):
        return f"schedule-{sid}"

    def version(self):
        return f"{self.boot}-{self.ver}"

    def _emit(self, sid):
        self.ver += 1
        self.pf.channel.events.publish({"type": "schedule", "schedule": sid})

    def _clean(self, f):
        try:
            return self._clean_inner(f if isinstance(f, dict) else {})
        except Problem:
            raise
        except (TypeError, ValueError, AttributeError, KeyError):
            raise Problem("填的内容有不对的地方，检查一下再保存。")

    def _clean_inner(self, f):
        for k in ("name", "prompt", "time", "date", "freq", "session"):
            if f.get(k) is not None and not isinstance(f[k], str):
                raise Problem("填的内容有不对的地方，检查一下再保存。")
        if not isinstance(f.get("target") or {}, dict) or not isinstance(f.get("days") or [], list) \
                or not isinstance(f.get("deliver") or [], list):
            raise Problem("填的内容有不对的地方，检查一下再保存。")
        name = (f.get("name") or "").strip()
        prompt = (f.get("prompt") or "").strip()
        if not name:
            raise Problem("先起个名字。")
        if not prompt:
            raise Problem("写上要它做什么。")
        t = f.get("target") or {}
        if t.get("kind") == "chat":           # 回到建任务的那个网页对话里跑
            c = self.pf.chats().get(t.get("id") or "")
            if not c or c.get("project") or (c.get("schedule") and not listed(t["id"], c)) or c.get("mention_of"):
                raise Problem("找不到这个对话。")
            target = {"kind": "chat", "id": t["id"]}
        elif t.get("kind") == "group":        # 群聊：不选人就是交给主 Agent
            g = self.pf.chats().get(t.get("id") or "")
            if not g or not g.get("agent"):
                raise Problem("找不到这个群聊。")
            from . import groups
            who = [a for a in (t.get("agents") or []) if a in groups.members(g)]
            target = {"kind": "group", "id": t["id"], "agents": who}
        elif t.get("kind") == "project":
            p = self.pf.projects.all().get(t.get("id"))
            if not p:
                raise Problem("找不到这个项目。")
            who = [a for a in (t.get("agents") or []) if a in (p.get("members") or [])]
            if not who:
                raise Problem("选一下项目里交给谁。")
            target = {"kind": "project", "id": t["id"], "agents": who}
        else:
            if not agents.get(t.get("id") or ""):
                raise Problem("选一下交给哪个 Agent。")
            target = {"kind": "agent", "id": t["id"]}
        freq = f.get("freq") if f.get("freq") in FREQS else "daily"
        try:
            hh, mm = (int(x) for x in (f.get("time") or "09:00").split(":"))
            assert 0 <= hh < 24 and 0 <= mm < 60
        except (ValueError, AssertionError):
            raise Problem("时间不对。")
        out = {"name": name, "prompt": prompt, "target": target, "freq": freq, "time": f"{hh:02d}:{mm:02d}",
               "days": sorted({int(d) for d in f.get("days") or [] if 0 <= int(d) <= 6}),
               "dom": min(max(int(f.get("dom") or 1), 1), 28), "date": f.get("date"),
               "deliver": [d for d in f.get("deliver") or [] if d in ("feishu", "weixin")],
               "session": "same" if f.get("session") == "same" else "new", "quiet": bool(f.get("quiet")),
               "every": min(max(int(f.get("every") or 60), EVERY[0]), EVERY[1])}
        try:                                  # 应用建的：结果写进笔记（#847）。没传就不动（网页的编辑表单不带这几项），传 null 是去掉
            if "dest" in f:
                out["dest"] = notewrite.clean_dest(f["dest"]) if f["dest"] else None
            if "origin" in f:
                out["origin"] = notewrite.clean_origin(f["origin"]) if f["origin"] else None
        except ValueError as e:
            raise Problem(str(e))
        if "app" in f:
            app = f["app"]
            out["app"] = app if isinstance(app, str) and re.fullmatch(r"[\w.-]{1,40}", app) else None
        if isinstance(f.get("account"), str) and f["account"]:   # 共享电脑上访客建的（#154，share.check 定）
            out["account"] = f["account"]
        if freq == "weekly" and not out["days"]:
            raise Problem("选一下每周几。")
        if freq == "once":
            try:
                dt.datetime.strptime(out["date"] or "", "%Y-%m-%d")
            except ValueError:
                raise Problem("选一下哪天跑。")
        return out

    def save(self, sid, fields):
        f = self._clean(fields)
        nxt = next_time(f, time.time())
        if f["freq"] == "once" and not nxt:
            raise Problem("这个时间已经过了。")
        data = self.all()
        if sid and sid not in data:
            raise Problem("找不到这个定时任务。")
        if {**(data.get(sid) or {}), **f}.get("dest"):
            if f["target"]["kind"] != "agent":
                raise Problem("写进笔记的定时任务要交给一个 Agent。")
            f["session"] = "new"
        if sid:
            data[sid].update(f, next_run=nxt if data[sid].get("on", True) else None)
        else:
            sid = "s" + uuid.uuid4().hex[:8]
            data[sid] = dict(f, on=True, next_run=nxt, created=registry.now(), seen_at=time.time())
        self._write(data)
        self._emit(sid)
        return {"id": sid}

    def toggle(self, sid, on):
        data = self.all()
        s = data.get(sid)
        if not s:
            raise Problem("找不到这个定时任务。")
        s["on"] = bool(on)
        s["next_run"] = next_time(s, time.time()) if on else None
        if on and s["freq"] == "once" and not s["next_run"]:
            raise Problem("这个时间已经过了，改个时间再恢复。")
        self._write(data)
        self._emit(sid)
        return {}

    async def delete(self, sid):
        for rid, t in list(self.running.items()):
            if rid.startswith(sid + ":"):
                raise Problem("它正在跑，等这次跑完再删。")
        for cid in [c for c, m in self.pf.chats().items() if m.get("schedule") == sid]:
            await self.pf.delete_chat(cid)
        data = self.all()
        data.pop(sid, None)
        self._write(data)
        self.pf.channel.logs.remove(self._log(sid))
        self._summaries.pop(sid, None)
        return {}

    # ----- 给网页的数据 -----

    def _summary_runs(self, sid):
        logs, key = self.pf.channel.logs, self._log(sid)
        try:
            st = os.stat(logs._f(key))
        except OSError:
            self._summaries.pop(sid, None)
            return []
        stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
        hit = self._summaries.get(sid)
        if hit and hit[0] == stamp:
            return hit[1]
        runs = [{k: r.get(k) for k in ("id", "state", "at", "done_at", "chat")}
                for r in logs.read(key) if r.get("type") == "run"]
        self._summaries[sid] = stamp, runs
        return runs

    def summary(self):
        out, chats = [], self.pf.chats()
        for sid, s in self.all().items():
            runs = self._summary_runs(sid)    # running、seen_at 和目标对话每次按当前值判断
            last = runs[-1]["state"] if runs else None
            if last == "working" and runs[-1]["id"] not in self.running:
                last = "lost"
            n, at = self._unseen(s, runs, chats)
            row = dict(s, id=sid, last_state=last, running=any(r.startswith(sid + ":") for r in self.running),
                       unseen=n, unseen_at=at)
            if s["target"]["kind"] == "chat":     # 网页的对话列表分页了（#268），目标对话不一定在里面，头像、标题直接带上（#385）
                c = chats.get(s["target"]["id"])
                row["target_chat"] = {"agent": c.get("agent"), "title": c.get("title") or ""} if c else None
            out.append(row)
        out.sort(key=lambda r: (not r["unseen"], -r["unseen_at"], not r.get("on"), r.get("next_run") or 9e18))   # 有新结果的在最上面
        return out

    @staticmethod
    def _unseen(s, runs, chats):
        """跑出了还没看的结果（#447）：[几次, 最近那次的时间]。完成或出错的算（没有新情况不出声的不算），
        晚于看过这个定时任务、也晚于看过那次发结果的对话才算没看。"""
        n, last = 0, 0
        for r in runs:
            if r.get("state") not in ("done", "error"):
                continue
            at = r.get("done_at") or r.get("at") or 0
            if at > max(s.get("seen_at") or 0, (chats.get(r.get("chat") or "") or {}).get("seen_at") or 0):
                n, last = n + 1, max(last, at)
        return n, last

    def feed(self, sids, agent=None):
        """动态（#520）：这些定时任务最近跑出的结果，新的在前。没新情况的不算；每隔几分钟跑的一天合成一条（最近那次）。
        出错的不当动态，最近一次出错的任务放在 failing。new：晚于上次看过。
        agent：只要这个 Agent 发的（对话页的「动态」，#589），发帖人和动态里显示的一样按 _poster 算。"""
        data, chats, posts, failing = self.all(), self.pf.chats(), [], []
        if agent:
            sids = [sid for sid in sids if sid in data and self._poster(data[sid], chats) == agent]
        since = time.time() - FEED_DAYS * 86400
        for sid in sids:
            s = data.get(sid)
            if not s:
                continue
            runs = [r for r in self.pf.channel.logs.read(self._log(sid)) if r.get("type") == "run"]
            ended = [r for r in runs if r.get("state") in ("done", "error", "quiet")]
            if ended and ended[-1]["state"] == "error":
                failing.append({"id": sid, "name": s["name"], "at": ended[-1].get("done_at") or ended[-1].get("at")})
            seen = s.get("seen_at") or 0
            day = {}
            for r in runs:
                at = r.get("done_at") or r.get("at") or 0
                if r["id"] in (s.get("hidden") or []):    # 不显示这条（#537）
                    continue
                star = r["id"] in (s.get("stars") or [])
                if r.get("state") != "done" or (at < since and not star) or not (r.get("text") or "").strip() or is_quiet(r.get("text")):
                    continue
                c = chats.get(s["target"]["id"]) if s["target"]["kind"] in ("chat", "group") else None
                post = {"sid": sid, "rid": r["id"], "chat_meta": {"title": c.get("title") or "", "color": c.get("color")} if c else None, "name": s["name"], "at": at, "start": r.get("at") or at, "text": r["text"], "chat": r.get("chat"),
                        "project": r.get("project"), "agent": self._poster(s, chats), "kind": s["target"]["kind"],
                        "new": at > max(seen, (chats.get(r.get("chat") or "") or {}).get("seen_at") or 0), "count": 1, "star": star}
                if s.get("freq") == "every" and not star:
                    k = dt.datetime.fromtimestamp(at).date()
                    if k in day:
                        post["count"] = day[k]["count"] + 1
                        post["new"] = post["new"] or day[k]["new"]
                        posts.remove(day[k])
                    day[k] = post
                posts.append(post)
        posts.sort(key=lambda p: -p["at"])
        posts = posts[:FEED_MAX] + [p for p in posts[FEED_MAX:] if p["star"]]
        # 同一对话里的多次运行共用一次读取。只保留当前对话的日志，输出仍按原来的时间排序。
        by_chat = {}
        for p in posts:
            by_chat.setdefault(p.get("chat"), []).append(p)
        for cid, group in by_chat.items():
            rows = self.pf.channel.logs.read(cid) if cid else []
            for p in group:
                self._replies(p, rows)
        failing.sort(key=lambda f: -(f["at"] or 0))
        return {"posts": posts, "failing": failing}

    @staticmethod
    def _poster(s, chats):
        t = s["target"]
        if t["kind"] == "agent":
            return t["id"]
        if t["kind"] == "group" and t.get("agents"):
            return t["agents"][0]
        if t["kind"] in ("chat", "group"):
            return (chats.get(t["id"]) or {}).get("agent")
        return None

    def _replies(self, p, rows):
        """这次结果的配图和追问：结果那一轮发的图；之后的追问——任务自己的对话（s-）里是到下一次运行前的所有问答，
        发到别的对话里的只算在动态里追问的（feed_run）和紧跟着的回答。"""
        cid = p.get("chat")
        p["images"], p["replies"] = [], []
        if not cid:
            return
        start = next((i for i, r in enumerate(rows) if r.get("type") == "answer" and p["start"] <= (r.get("at") or 0) <= p["at"] + 5), None)
        if start is None:
            return
        own = cid.startswith("s-")
        for r in rows[max(0, start - 30):start + 1]:
            if r.get("type") == "file" and (r.get("at") or 0) >= p["start"] and (r.get("name") or "").lower().endswith(IMG_EXT):
                p["images"].append({"path": r["path"], "name": r["name"]})
        p["images"] = p["images"][-4:]
        want, mids = False, set()
        for r in rows[start + 1:]:
            if r.get("type") == "user" and r.get("sched"):
                if own:
                    break
                want = False                  # 别的对话里：回复以前某次的问答可能排在后面几次运行之后（#632），接着找
                continue
            if r.get("type") == "user":
                want = own or r.get("feed_run") == p["rid"]
                if want:
                    q, t = split_quote(r.get("text") or "")
                    p["replies"].append({"who": "me", "text": t, "to": bool(q), "at": r.get("at"), "at_agents": r.get("to") or []})
                    if r.get("id"):
                        mids.add(r["id"])
            elif r.get("type") == "answer" and want:
                p["replies"].append({"who": "agent", "text": r.get("text") or "", "at": r.get("at")})
                want = own
            elif r.get("type") == "mention" and r.get("msg") in mids and r.get("state") in ("done", "error"):   # 回复里 @ 的 Agent 的回答（#537）
                p["replies"].append({"who": "agent", "agent": r.get("agent"), "text": r.get("text") or "", "at": r.get("at")})
        p["replies"] = p["replies"][-6:]

    def reply(self, sid, rid, text, who=None, quote=None, to=None):
        """在动态下面追问：发到那次结果所在的对话。和对话页发消息一样不等交给助手，回答靠推送。"""
        text = (text or "").strip()
        if not text:
            raise Problem("先写点什么。")
        run = next((r for r in self.pf.channel.logs.read(self._log(sid)) if r.get("type") == "run" and r.get("id") == rid and r.get("chat")), None)
        if not run or run["chat"] not in self.pf.chats():
            raise Problem("这次结果所在的对话已经删掉了。")
        if quote:                             # 回复某一条回答：像对话页的引用一样拼在前面
            lines = [x for x in str(quote).strip().splitlines() if x.strip()][:3]
            text = "\n".join("> " + x[:200] for x in lines) + "\n\n" + text
        cid, mark = run["chat"], {"feed_run": rid}
        main = self.pf.meta(cid).get("agent")
        to = [a for a in dict.fromkeys(to or []) if isinstance(a, str)][:10]
        others = [a for a in to if a != main]
        from . import people
        own = self.run_chat(sid, rid) if not others and cid not in people.visible_map(self.pf) else None
        if own:                               # 另开会话跑的那次（#632）：交给那次的会话接着答，问答照样记在原对话里
            mid = "u-" + uuid.uuid4().hex[:10]
            self.pf.channel._emit(cid, self.pf.channel.logs.append(cid, {"type": "user", "id": mid, "text": text, "files": [], **mark}))
            chats = self.pf.chats()
            if cid in chats:
                chats[cid]["last_active"] = registry.now()
                self.pf.store.write(chats)
            self.pf.bg(self.pf.send(own, text, who=who, logged=mid))
        elif not others:
            self.pf.bg(self.pf.send(cid, text, mark=mark, who=who, call=True))
        else:                                 # @ 了别的 Agent（#537）：和对话里 @ 一样交给它们；同时 @ 了主 Agent 的它也答
            async def go():
                out = await self.pf.mentions.send(cid, text, others, mark=mark)
                if main in to and out.get("id"):
                    await self.pf.send(cid, text, who=who, call=True, logged=out["id"])
            self.pf.bg(go())
        return {"chat": run["chat"]}

    def star(self, sid, rid, on):
        data = self.all()
        if sid not in data:
            raise Problem("找不到这个定时任务。")
        stars = [x for x in data[sid].get("stars") or [] if x != rid]
        data[sid]["stars"] = stars + [rid] if on else stars
        self._write(data)
        return {}

    def hide(self, sid, rid, on=True):
        """不显示这条（#537）：动态里去掉；on=False 是撤销。"""
        data = self.all()
        if sid not in data:
            raise Problem("找不到这个定时任务。")
        hid = [x for x in data[sid].get("hidden") or [] if x != rid]
        data[sid]["hidden"] = (hid + [rid])[-500:] if on else hid
        self._write(data)
        return {}

    def bring(self, sid, rid):
        """从动态「去对话回复」：这条动态下的问答以后在对话里显示。"""
        run = next((r for r in self.pf.channel.logs.read(self._log(sid)) if r.get("type") == "run" and r.get("id") == rid and r.get("chat")), None)
        chats = self.pf.chats()
        if not run or run["chat"] not in chats:
            raise Problem("这次结果所在的对话已经删掉了。")
        m = chats[run["chat"]]
        if rid not in (m.get("feed_shown") or []):
            m["feed_shown"] = (m.get("feed_shown") or [])[-199:] + [rid]
            self.pf.store.write(chats)
        # 那次结果在对话里的位置（#606，待办右边打开对话时滚到这）：和 _replies 一样按时间找那一轮的回答
        lo, hi = run.get("at") or 0, (run.get("done_at") or run.get("at") or 0) + 5
        ans = next((r for r in self.pf.channel.logs.read(run["chat"]) if r.get("type") == "answer" and lo <= (r.get("at") or 0) <= hi), None)
        return {"chat": run["chat"], "at": ans.get("at") if ans else None}

    def seen_upto(self, items, sids):
        """滚到哪条算看过哪条：每个任务看过的时间推到那条动态的时间。"""
        data, mine = self.all(), set(sids)
        for it in items or []:
            sid, at = (it or {}).get("id"), (it or {}).get("at")
            if sid in data and sid in mine and isinstance(at, (int, float)):
                data[sid]["seen_at"] = max(data[sid].get("seen_at") or 0, float(at))
        self._write(data)
        for sid in {(it or {}).get("id") for it in items or []} & set(data):
            self._emit(sid)
        return {}

    def seen_all(self, sids):
        data, now = self.all(), time.time()
        for sid in sids:
            if sid in data:
                data[sid]["seen_at"] = now
        self._write(data)
        for sid in sids:
            self._emit(sid)
        return {}

    def seen(self, sid):
        data = self.all()
        if sid in data:
            data[sid]["seen_at"] = time.time()
            self._write(data)
            self._emit(sid)
        return {}

    def detail(self, sid):
        s = self.get(sid)
        runs = [r for r in self.pf.channel.logs.read(self._log(sid)) if r.get("type") == "run"]
        for r in runs:                        # 平台重启时正在跑的：没跑完
            if r.get("state") == "working" and r["id"] not in self.running:
                r["state"] = "lost"
        return dict(s, runs=list(reversed(runs)), running=any(r.startswith(sid + ":") for r in self.running))

    # ----- 运行 -----

    def start(self):
        data = self.all()                     # 第一次有「看过」（#447）：以前跑的都算看过，不然一上来全是红点
        if any("seen_at" not in s for s in data.values()):
            for s in data.values():
                s.setdefault("seen_at", time.time())
            self._write(data)
        self._migrate_fresh()
        self.loop_task = asyncio.create_task(self._loop())

    def _migrate_fresh(self):
        """#632 之前发到对话的任务（kind=chat）存的 session 是默认的 same，而且当时对它不起作用：
        一律改成每次新开会话，只改一次（之后再选 same 的照用）。"""
        if registry.read_state(self.pf.home).get("sched_fresh"):
            return
        data = self.all()
        for s in data.values():
            if (s.get("target") or {}).get("kind") == "chat":
                s["session"] = "new"
        self._write(data)
        registry.write_state(self.pf.home, sched_fresh=True)

    async def _loop(self):
        while True:
            try:
                await self._tick()
            except Exception:
                log.exception("定时任务检查出错")
            await asyncio.sleep(TICK)

    async def _tick(self):
        now = time.time()
        data = self.all()
        due = []
        for sid, s in data.items():
            try:
                if not s.get("on") or not s.get("next_run") or s["next_run"] > now:
                    continue
                catchup = now - s["next_run"] > CATCHUP_AFTER
                s["next_run"] = next_time(s, now)      # 下一次从现在往后算：错过几次都只补这一次
                if s["freq"] == "once":
                    s["on"] = False
                if any(r.startswith(sid + ":") for r in self.running):
                    continue                            # 上一次还没跑完（比如电脑睡着时正在跑）：这次不跑了
                s["last_run"] = now
                due.append((sid, dict(s, id=sid), catchup))
            except Exception:
                log.exception("定时任务 %s 的时间算不出来，先暂停", sid)
                s["on"], s["next_run"] = False, None
        self._write(data)                              # 先存好下一次的时间，再开跑，中途出错也不会反复跑
        for sid, s, catchup in due:
            try:
                self.fire(sid, s, catchup=catchup)
            except Exception:
                log.exception("定时任务 %s 没开起来", sid)

    def run_now(self, sid):
        if any(r.startswith(sid + ":") for r in self.running):
            raise Problem("它正在跑，等这次跑完。")
        self.fire(sid, self.get(sid))
        return {}

    def fire(self, sid, s, catchup=False):
        rid = f"{sid}:{uuid.uuid4().hex[:8]}"
        rec = {"type": "run", "id": rid, "state": "working", "catchup": catchup, "at": time.time()}
        self.pf.channel.logs.append(self._log(sid), rec)
        self._emit(sid)
        t = asyncio.create_task(self._run(sid, rid, s))
        self.running[rid] = t
        t.add_done_callback(lambda _: self.running.pop(rid, None))

    async def _run(self, sid, rid, s):
        upd = {"type": "run", "id": rid}
        prompt = f"[定时任务「{s['name']}」] {s['prompt']}" + (QUIET_NOTE if s.get("quiet") and s["target"]["kind"] != "project" else "")
        if s["target"]["kind"] != "project":
            prompt += NOTE_PROMPT if s.get("dest") else FEED_NOTE
        try:
            if s["target"]["kind"] == "chat":
                upd.update(await self._run_chat(s["target"]["id"], s, prompt, sid, chapter=_chaptered(s),
                                                fresh=rid if s.get("session") != "same" else None))
            elif s["target"]["kind"] == "group":
                upd.update(await self._run_group(s, prompt))
            elif s["target"]["kind"] == "project":
                upd.update(await self._run_project(s, prompt))
            else:
                upd.update(await self._run_agent(sid, rid, s, prompt))
        except Exception as e:
            log.exception("定时任务 %s 出错", s.get("name"))
            upd.update(state="error", text=str(e))
        if upd.get("state") == "done" and is_quiet(upd.get("text")):
            upd.update(state="quiet", text="")
        if s.get("dest") and upd.get("state") == "done":
            self._write_note(s, upd)
        upd["done_at"] = time.time()
        self.pf.channel.logs.append(self._log(sid), upd)
        self._trim(sid)
        self._emit(sid)
        if upd.get("state") == "done" and s.get("deliver"):
            await self._deliver(s, upd.get("text") or "")

    def _write_note(self, s, upd):
        """结果写进笔记（#847）：从「标题：」那行起才算结果，没有就不写、记为没拿到结果。"""
        body = notewrite.result_of(upd.get("text") or "")
        if body is None:
            upd.update(state="error", text="没拿到结果", wrote=None, write_error="没拿到结果")
            return
        name = (agents.get(s["target"]["id"]) or {}).get("name") or "Agent"
        try:
            w = notewrite.write(s["dest"], name, body, s["name"])
        except (notewrite.WriteError, OSError) as e:
            log.warning("定时任务 %s 的结果没写进笔记：%s", s.get("name"), e)
            upd.update(state="error", wrote=None,
                       write_error=str(e) if isinstance(e, notewrite.WriteError) else "写文件出错：" + (e.strerror or str(e)))
            return
        upd["wrote"] = {"path": w["path"], "block": w["block"]}
        if w.get("note"):
            upd["write_note"] = w["note"]

    def _trim(self, sid):
        """运行记录只留最近 RUN_RECORDS 次（#847）。"""
        logs, key = self.pf.channel.logs, self._log(sid)
        rows = logs.read(key)
        runs = [r["id"] for r in rows if r.get("type") == "run"]
        if len(runs) <= RUN_RECORDS:
            return
        old = set(runs[:-RUN_RECORDS])
        logs._rewrite(key, [r for r in rows if not (r.get("type") == "run" and r.get("id") in old)])

    async def _settled(self, cid, start, deadline):
        """这一轮结束了，后台任务也做完了才算（#847）：Agent 停下来等后台时说的话不算结果。到时间返回 False。"""
        ch = self.pf.channel
        while time.time() < deadline:
            m = self.pf.chats().get(cid) or {}
            if not m.get("busy") and not ch.bg_of.get(cid):
                await asyncio.sleep(SETTLE_GAP)   # 后台任务做完到 Claude 自己开下一轮之间有一点空档
                m = self.pf.chats().get(cid) or {}
                if not m.get("busy") and not ch.bg_of.get(cid):
                    return True
            await asyncio.sleep(SETTLE_POLL)
        return False

    async def _run_agent(self, sid, rid, s, prompt):
        from .session import Task
        aid = s["target"]["id"]
        # 接着同一个对话：一个 Agent 一个（改派给别的 Agent 就是另一个对话）
        cid = f"s-{sid}-{aid}" if s.get("session") == "same" else f"s-{sid}-{rid.split(':')[1]}"
        self.pf.store.deleted.discard(cid)     # 用户在对话页删过这个对话：这次重新开
        chats = self.pf.chats()
        if cid not in chats:
            chats[cid] = {"type": "p2p", "agent": aid, "schedule": sid, "title": s["name"],
                          "created": registry.now(), "last_active": registry.now()}
            self.pf.store.write(chats)
        if s.get("session") == "same":
            if self._failing(sid, rid) and not chats[cid].get("busy"):   # 连续两次出错：换个新会话再跑，对话记录留着
                await self.pf._bridge(cid).chat(cid, "p2p").reset()
            return await self._run_chat(cid, s, prompt, sid, chapter=True)
        start = time.time()
        b = self.pf._bridge(cid)
        chat = b.chat(cid, "p2p")
        self.pf.channel._emit(cid, self.pf.channel.logs.append(cid, {"type": "user", "text": prompt, "files": []}))
        task = Task(prompt)
        chat.submit(task)
        deadline = start + RUN_TIMEOUT
        try:
            state, answer = await asyncio.wait_for(asyncio.shield(task.future), RUN_TIMEOUT)
        except asyncio.TimeoutError:
            return {"state": "error", "text": "超时：2 小时还没做完", "chat": cid, "elapsed": round(time.time() - start, 1)}
        state = {"ok": "done"}.get(state, state)
        if state == "done" and s.get("dest"):     # 写进笔记的：等后台任务也做完，用最后一条回答（#847）
            if not await self._settled(cid, start, deadline):
                return {"state": "error", "text": "超时：2 小时还没做完", "chat": cid, "elapsed": round(time.time() - start, 1)}
            answer = ""
        last = next((r for r in reversed(self.pf.channel.logs.read(cid))
                     if r.get("type") == "answer" and r.get("at", 0) >= start), {}) if state == "done" else {}
        return {"state": state, "text": answer or last.get("text") or "", "steps": last.get("steps") or [],
                "elapsed": round(time.time() - start, 1) if s.get("dest") else last.get("elapsed") or round(time.time() - start, 1),
                "chat": cid}

    def _failing(self, sid, rid):
        runs = [r for r in self.pf.channel.logs.read(self._log(sid)) if r.get("type") == "run" and r["id"] != rid]
        return len(runs) >= 2 and all(r.get("state") == "error" for r in runs[-2:])

    async def _run_project(self, s, prompt):
        t = s["target"]
        start = time.time()
        r = await self.pf.projects.dispatch(t["id"], prompt, t["agents"], compare=False)
        tid = r["task"]
        while time.time() - start < PROJECT_WAIT:
            await asyncio.sleep(5)
            rs = [x for x in self.pf.channel.logs.read(f"project-{t['id']}") if x.get("type") == "reply" and x.get("task") == tid]
            if rs and all(x.get("state") not in ("queued", "working") for x in rs):
                ok = all(x.get("state") == "done" for x in rs)
                text = "\n\n".join(f"**{(agents.get(x['agent']) or {}).get('name', '')}**：{x.get('text') or ''}" for x in rs)
                return {"state": "done" if ok else "error", "text": text, "project": t["id"], "task": tid,
                        "elapsed": round(time.time() - start, 1)}
        return {"state": "error", "text": "等了太久还没做完，去项目里看看。", "project": t["id"], "task": tid}

    async def _run_group(self, s, prompt):
        """交给群聊：选了人就在群里 @ 他们，等各人做完；没选就交给主 Agent。"""
        t, start = s["target"], time.time()
        cid = t["id"]
        if t.get("agents"):
            r = await self.pf.mentions.send(cid, prompt, t["agents"])
            if _chaptered(s):
                rec = next((x for x in self.pf.channel.logs.read(cid) if x.get("id") == r["id"]), None)
                if rec:
                    self.pf.set_chapter(cid, f"user:{rec['at']}", _chapter_name(s, rec["at"], shared=True))
            while time.time() - start < PROJECT_WAIT:
                await asyncio.sleep(5)
                rs = [x for x in self.pf.channel.logs.read(cid) if x.get("type") == "mention" and x.get("msg") == r["id"]]
                if rs and all(x.get("state") not in ("queued", "working") for x in rs):
                    ok = all(x.get("state") == "done" for x in rs)
                    text = "\n\n".join(f"**{self.pf.mentions._agent_name(x['agent'])}**：{x.get('text') or ''}" for x in rs)
                    return {"state": "done" if ok else "error", "text": text, "chat": cid, "elapsed": round(time.time() - start, 1)}
            return {"state": "error", "text": "等了太久还没做完，去群聊里看看。", "chat": cid}
        return await self._run_chat(cid, s, prompt, chapter=_chaptered(s))

    async def _run_chat(self, cid, s, prompt, sid=None, chapter=False, fresh=False):
        """在这个网页对话（单聊或群聊的主 Agent）里跑，接着它的上下文。对话里记一条任务（sched），不出声的那次再去掉。
        fresh（#632，这次运行的编号）：不带这个对话的上下文，另开一个新会话跑（_fresh_chat），过程和回答照样记在这个对话里。
        群聊（有成员的）先照旧接着群聊的会话跑：群里的说明、@ 成员都挂在群聊的会话上。"""
        from .session import Task
        from . import groups
        start = time.time()
        c = self.pf.chats().get(cid)
        if not c:
            raise Problem("建这个定时任务的对话已经删掉了。")
        run = self._fresh_chat(sid, fresh, cid, c, s) if fresh and sid and not c.get("members") else cid
        b = self.pf._bridge(run)
        chat = b.chat(run, "p2p")
        rec = self.pf.channel.logs.append(cid, {"type": "user", "id": "sched-" + uuid.uuid4().hex[:10], "text": s["prompt"],
                                                "files": [], "sched": s["name"], "sched_id": sid})
        self.pf.channel._emit(cid, rec)
        key = f"user:{rec['at']}"
        if chapter:                               # 目录里按日期跳到某一次
            self.pf.set_chapter(cid, key, _chapter_name(s, rec["at"], shared=not cid.startswith("s-")))
        head = groups.note_prefix(self.pf, cid, groups.MAIN) + self.pf.mentions.unseen(cid) if c.get("members") and run == cid else ""
        task = Task(head + prompt)
        chat.submit(task)
        state, answer = await task.future
        state = {"ok": "done"}.get(state, state)
        if state == "done" and is_quiet(answer):
            self.pf.channel.logs.drop(cid, rec["id"])
            if chapter:
                self.pf.set_chapter(cid, key, "")
            self.pf.channel.events.publish({"type": "drop", "chat": cid, "id": rec["id"]})
            return {"state": "done", "text": QUIET, "elapsed": round(time.time() - start, 1), "chat": cid,
                    **({"run_chat": run} if run != cid else {})}
        last = next((r for r in reversed(self.pf.channel.logs.read(cid))
                     if r.get("type") == "answer" and r.get("at", 0) >= start and (run == cid or r.get("run_chat") == run)),
                    {}) if state == "done" else {}
        return {"state": state, "text": answer or last.get("text") or "", "steps": last.get("steps") or [],
                "elapsed": last.get("elapsed") or round(time.time() - start, 1), "chat": cid,
                **({"run_chat": run} if run != cid else {})}

    def _fresh_chat(self, sid, rid, cid, c, s):
        """新开会话跑用的对话 s-<任务>-<运行>（#632）：每次运行一个，动态里回复那次结果时接着它的会话答。
        Agent、工作目录、模型等照原对话现在的设置；不进对话列表，
        渠道把它的过程、回答、文件、卡片都记到原对话里（shown_in）。旧的按 _prune 清掉。"""
        run = f"s-{sid}-{rid.split(':')[-1]}"
        chats = self.pf.chats()
        m = {k: c[k] for k in FRESH_KEYS if k in c}
        t = c.get("temp")
        if t and not t.get("dir"):                # 没选目录的临时对话：用原对话那个临时目录
            m["temp"] = dict(t, scratch=t.get("scratch") or cid)
        m.update(type="p2p", created=registry.now(), schedule=sid, run=rid, shown_in=cid, title=s["name"],
                 last_active=registry.now())
        chats[run] = m
        self.pf.store.write(chats)
        self.pf.bg(self._prune(sid))
        return run

    async def _prune(self, sid):
        """每次运行一个会话（#632），不能一直攒：超过动态的天数、或者比最近 RUN_KEEP 次还早的删掉，收藏的留着。
        删了的那次在动态里回复，退回给原对话答。"""
        data = self.all()
        stars = set((data.get(sid) or {}).get("stars") or [])
        since = time.time() - FEED_DAYS * 86400
        runs = sorted(((m.get("created") or "", k, m) for k, m in self.pf.chats().items()
                       if m.get("schedule") == sid and m.get("run") and m.get("shown_in")), reverse=True)
        for i, (_, k, m) in enumerate(runs):
            if m["run"] in stars or m.get("busy"):
                continue
            old = i >= RUN_KEEP or _ts(m.get("created")) < since
            if old:
                try:
                    await self.pf.delete_chat(k)
                except Exception:
                    log.warning("删不掉定时任务用过的会话 %s", k, exc_info=True)

    def run_chat(self, sid, rid):
        """这次运行自己的会话（#632）：还在、而且开过会话的才算，不然 None。"""
        run = next((r for r in self.pf.channel.logs.read(self._log(sid)) if r.get("type") == "run" and r.get("id") == rid
                    and r.get("run_chat")), None)
        m = self.pf.chats().get(run["run_chat"]) if run else None
        if not m or not (m.get("session_id") or m.get("codex_session_id")):
            return None
        return run["run_chat"]

    def unseen(self, cid):
        """新开会话跑出的结果（#632），这个对话自己的会话还没看过：拼成一段放在用户下一条消息前面，看过就记下。
        动态里对那次结果的追问（那次运行的会话答的）也带上：用户回到这里接着说时，常常就是接着那段问答。"""
        chats = self.pf.chats()
        m = chats.get(cid)
        if not m:
            return ""
        seen = m.get("sched_seen") or 0
        rows, ask = [], None
        for r in self.pf.channel.logs.read(cid):
            if r.get("type") == "user":
                ask = r if r.get("feed_run") else None
            elif (r.get("type") == "answer" and r.get("run_chat") and (r.get("at") or 0) > seen
                  and (r.get("text") or "").strip()):
                rows.append((r, ask))
                ask = None
        if not rows:
            return ""
        m["sched_seen"] = time.time()
        self.pf.store.write(chats)
        parts = []
        for r, q in rows[-SEEN_MAX:]:
            t = r["text"].strip()
            when = time.strftime("%m-%d %H:%M", time.localtime(r.get("at") or 0))
            head = f"定时任务「{r.get('sched_name') or ''}」{when}"
            if q:
                head += f"，用户在动态里问：{split_quote(q.get('text') or '')[1][:300]}"
            parts.append(f"【{head}】\n{t[:SEEN_LIMIT]}{'…' if len(t) > SEEN_LIMIT else ''}")
        more = f"（更早还有 {len(rows) - SEEN_MAX} 条，在对话记录里）\n\n" if len(rows) > SEEN_MAX else ""
        return ("（这个对话里的定时任务另开会话跑过，你还没看到下面这些结果和问答，供参考）\n\n" + more
                + "\n\n".join(parts) + "\n\n——\n\n")

    async def _deliver(self, s, text):
        """把结果用这个 Agent 接的飞书、微信机器人私聊主人。发不出去不影响这次运行的结果。"""
        from .channels import load, send_once
        t = s["target"]
        aid = t["id"] if t["kind"] == "agent" else (self.pf.chats().get(t["id"]) or {}).get("agent") if t["kind"] in ("group", "chat") else None
        if not aid:
            return
        msg = f"【定时任务「{s['name']}」】\n\n{text}"
        for kind, proc, path in agents.linked_paths(aid):
            if kind not in s["deliver"]:
                continue
            try:
                entry = registry.get(proc)
                await asyncio.to_thread(load, entry["channel"])   # 第一次要导入飞书 SDK，好几秒，别卡住主循环
                await send_once(proc, entry, msg)
            except BaseException as e:            # 钥匙串里找不到时是 SystemExit
                log.warning("定时任务结果没发到%s：%s", kind, e)

    async def try_once(self, fields):
        """先试跑一次（不保存）：给 Agent 的开一个普通网页对话发出去，给项目的直接派到项目里。返回去哪看。"""
        f = self._clean(fields)
        prompt = f"[定时任务「{f['name']}」试跑] {f['prompt']}" + (QUIET_NOTE if f.get("quiet") and f["target"]["kind"] != "project" else "")
        if f["target"]["kind"] == "chat":
            await self.pf.send(f["target"]["id"], prompt)
            return {"chat": f["target"]["id"]}
        if f["target"]["kind"] == "group":
            if f["target"]["agents"]:
                await self.pf.mentions.send(f["target"]["id"], prompt, f["target"]["agents"])
            else:
                await self.pf.send(f["target"]["id"], prompt)
            return {"chat": f["target"]["id"]}
        if f["target"]["kind"] == "project":
            await self.pf.projects.dispatch(f["target"]["id"], prompt, f["target"]["agents"], compare=False)
            return {"project": f["target"]["id"]}
        cid = self.pf.new_chat(agent=f["target"]["id"], title=f"{f['name']}（试跑）")
        await self.pf.send(cid, prompt)
        return {"chat": cid}
