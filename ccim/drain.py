"""重启前的等待和交接（#1170）：等到没有会被打断的对话再停，最后几秒来的新消息先存好，起来后马上处理。

几个文件，都在那个 ccim 进程的状态目录里：
- restart-ask.json   要重启它的请求（可以合并、取消、改成立即），每改一次 ver 加一。谁要重启都写这里，见 ask()。
- restart-say.json   那个进程自己的回答：还在等谁（wait）、收住了可以停（hold）。只由它的主循环写，见 Gate。
- restart-doing.json 已经认领、正在做的那一次，stage 是做到哪一步。做的进程没了它还在：谁拿到执行锁谁接着做（run）。
- restart-last.json  上一次的结果，past 里是最近几次的。
改前三个都要拿 .restart-ask.lock，所以「它还收着、请求没变、没过期 → 认领」是一步做完的（take），中间插不进别的。

等和重启由另一个独立进程做（ccim safe-restart-run，见 run()）。是谁在做看 .restart-waiter.lock 在谁手里，进程没了锁自己就放；
文件里的进程号只给人看。停之前再起一个看护进程排在同一把锁后面，前一个没了它马上接着做。
能不能停只由被重启的进程自己说：状态文件里的 busy 写得晚，两轮之间也有空档。它是还不会回答的旧版本时，才退回去看 busy（state_rows）。
"""
import contextlib, fcntl, json, logging, os, sys, threading, time, uuid

from . import registry

log = logging.getLogger("ccim.drain")

CAP = "drain"                                 # 进程会自己回答能不能停（state 的 caps）
HOLD = 30                                     # 收住之后这么久还没被认领：恢复正常
RETRY = 60                                    # 没停成的，隔这么久再收住
SOFT = 60                                     # 收尾的事（结果还没交回去之类）最多等这么久，交不出去的不能一直挡着
SILENT = 60                                   # 这么久没回答：在等待条上说它没有响应，由用户决定要不要立即重启
FORCE = 10                                    # 立即重启：它这么久没收住就直接停
ORPHAN = 3                                    # 做的进程没了、也没有人接着做，过这么久由被重启的进程自己收拾
SAY_EVERY = 5                                 # 没有变化时隔多久也写一次，让等的一方知道它还在答
PAST = 20                                     # 结果留最近几次：等着它的别的进程要看
ASK, DOING, SAY, LAST = "restart-ask.json", "restart-doing.json", "restart-say.json", "restart-last.json"
# 做到哪一步。STUCK 是停不下来，在等它自己退；BEFORE 是代码还没换好的那几步
CLAIMED, STOPPING, STUCK, STOPPED, SWAPPED, STARTING = "claimed", "stopping", "stuck", "stopped", "swapped", "starting"
BEFORE = (CLAIMED, STOPPING, STUCK, STOPPED)


# ---------- 存盘 ----------

def _f(path, name):
    return os.path.join(registry.pdir(path), name)


def _read(f):
    try:
        with open(f, encoding="utf-8") as fp:
            d = json.load(fp)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def _write(f, d):
    tmp = f"{f}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(d, fp, ensure_ascii=False)
    os.replace(tmp, f)


def _drop(f):
    try:
        os.unlink(f)
    except OSError:
        pass


@contextlib.contextmanager
def _locked(path):
    with open(_f(path, ".restart-ask.lock"), "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield                                 # 关掉文件就放了


def _flock(path, name, wait=0):
    """拿一把独占锁，返回开着的文件（关掉或进程没了就放）；wait 秒内拿不到返回 None，wait 是 None 就一直等。"""
    f = open(_f(path, name), "a")
    end = time.monotonic() + (wait or 0)
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | (0 if wait is None else fcntl.LOCK_NB))
            return f
        except OSError:
            if time.monotonic() >= end:
                f.close()
                return None
            time.sleep(0.05)


def owned(path):
    """有没有进程在等、在做这个进程的重启：看执行锁在不在谁手里。"""
    with open(_f(path, ".restart-waiter.lock"), "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)     # 共享的：几处同时看互不影响；拿锁的那边会多试几次
            return False
        except OSError:
            return True


def load(path):
    """还没开始做的重启请求，没有返回 None。"""
    a = _read(_f(path, ASK))
    return a if a and a.get("id") else None


def doing(path):
    """已经认领、还没做完的那一次。做的进程在不在看 owned。"""
    return _read(_f(path, DOING))


def pending():
    """这台电脑上等着重启的：{进程: 请求}。"""
    return {p: a for p in registry.all_projects() for a in [load(p)] if a}


def edit(path, **kw):
    """改请求里不影响能不能停的（waiter、reminded）。"""
    with _locked(path):
        a = load(path)
        if a:
            a.update(kw)
            _write(_f(path, ASK), a)
        return a


def _merge(a, now=False, delay=0, steps=None, labels=(), notify=True, caller=None, label=None, **kw):
    ready = 0 if now or a.get("now") else time.time() + delay
    a.update(now=bool(now or a.get("now")), ready_at=max(ready, a.get("ready_at") or 0) if ready else 0, ver=a.get("ver", 0) + 1,
             steps={**a["steps"], **(steps or {})}, labels=a["labels"] + [x for x in labels if x not in a["labels"]],
             notify=bool(notify or a["notify"]), touched=time.time(), **{k: v for k, v in dict(kw, label=label).items() if v})
    if caller and caller.get("process") and caller.get("chat"):
        me = {"process": os.path.realpath(caller["process"]), "chat": caller["chat"], "label": label}
        a["callers"] = [c for c in a["callers"] if (c["process"], c["chat"]) != (me["process"], me["chat"])] + [me]
    return a


def ask(path, **kw):
    """要重启 path 这个进程：记下来，等着的时候又来一次就合到同一次里。返回请求。
    now：不等；delay：过几秒再开始；target：dev / stable；notify：结果在飞书、微信里说；steps：停掉之后、启动之前做的事（runtime.do_steps）；
    label：重启后说明里的说法；labels：这次生效的需求；caller：{process, chat} 在哪个对话里发起的，重启好了在那里说；paths：一起重启的几个；
    after：{path, id} 等那个进程的那一次做完（几个进程跑同一份代码，代码只由它换）；old：新版本起不来时退回的稳定版；
    nokeep：换上的版本接不回托管进程里的会话（#1151），它们也要等；limit：最多等多少秒（只给旧版本发起的用）；fg：在终端前台跑的也重启。"""
    with _locked(path):
        a = _merge(load(path) or {"id": uuid.uuid4().hex[:10], "at": time.time(), "steps": {}, "labels": [], "callers": [], "notify": False}, **kw)
        _write(_f(path, ASK), a)
        return a


def force(path):
    """等着的改成立即重启。没有在等的返回 None。"""
    with _locked(path):
        a = load(path)
        if a and not a.get("now"):
            a.update(now=True, ready_at=0, ver=a.get("ver", 0) + 1)
            _write(_f(path, ASK), a)
        return a


def cancel(path):
    """不重启了。已经认领的取消不了，返回有没有取消掉。"""
    with _locked(path):
        if not load(path):
            return False
        _drop(_f(path, ASK))
        return True


def last(path):
    return _read(_f(path, LAST))


def finish(path, d, **res):
    """这一次有结果了：{ok 目标版本生效了没有, online 它在不在线, back 是不是退回了, msg}。done：不用再接着做。"""
    old = last(path) or {}
    past = dict(list((old.get("past") or {}).items())[-PAST:], **{d["id"]: bool(res.get("ok"))})
    _write(_f(path, LAST), dict(res, id=d["id"], at=time.time(), past=past))


def parked(a):
    """要等另一个进程的那一次先做完：wait 还没做完，gone 取消了，failed 没换成；不用等、已经换成了是 None。立即重启也要等：代码只能由一个换。"""
    w = a.get("after")
    if not w:
        return None
    ok = ((last(w["path"]) or {}).get("past") or {}).get(w["id"])
    if ok is not None:
        return None if ok else "failed"
    return "wait" if w["id"] in ((load(w["path"]) or {}).get("id"), (doing(w["path"]) or {}).get("id")) else "gone"


def say(path, a=None):
    """那个进程的回答：{phase, hold, until, rows, at}。不是它现在这个进程写的、不是答这次请求的不算。"""
    from . import daemon
    s, r = _read(_f(path, SAY)), daemon.running(path)
    a = a or load(path)
    return s if s and r and a and s.get("pid") == r[0] and s.get("id") == a["id"] else None


def answers(path):
    """这个进程会不会自己回答（旧版本不会）。"""
    return CAP in (registry.read_state(path).get("caps") or [])


def problem(path, a=None):
    """等不下去、要用户拿主意的：silent 它一直没有回答，stuck 停不下来。没有是 None。"""
    from . import daemon
    d = doing(path)
    if d:
        return "stuck" if d.get("stage") == STUCK else None
    a = a or load(path)
    if not a or not daemon.running(path) or not answers(path):
        return None
    return "silent" if time.time() - max((say(path, a) or {}).get("at") or 0, a.get("touched") or 0) > SILENT else None


# ---------- 还在等谁 ----------

def _flat(path):
    """状态里的对话：[(对话, 记录)]。微信一个进程管好几个项目，多一层。"""
    chats = registry.read_state(path).get("chats") or {}
    if (registry.get(path) or {}).get("kind") == "weixin":
        return [(cid, c) for per in chats.values() if isinstance(per, dict) for cid, c in per.items() if isinstance(c, dict)]
    return [(cid, c) for cid, c in chats.items() if isinstance(c, dict)]


def state_rows(path, a=None):
    """只看状态文件：正在干活、重启会打断的对话。进程没在跑的，留下的 busy 不算。"""
    from . import daemon
    if not daemon.running(path):
        return []
    keeps = not (a or {}).get("nokeep")
    return [{"chat": cid, "title": c.get("title") or c.get("name") or c.get("asked") or "", "since": c.get("since")}
            for cid, c in _flat(path) if c.get("busy") and not (keeps and c.get("kept"))]     # kept：重启不会断（#1151）


def rows_of(path, a=None):
    """等着重启的这个进程还在等谁，给界面和命令行看。"""
    a = a or load(path)
    if not a:
        return []
    s = say(path, a)
    return (s.get("rows") or []) if s else state_rows(path, a)


# ---------- 被重启的进程里：能不能停、交接 ----------

GATES = {}                                    # 进程登记的路径 → Gate


def of(home):
    return GATES.get(home)


def closed(home):
    """正在交接：新的一轮不开工，定时任务、派来的任务先不取。"""
    g = GATES.get(home)
    return bool(g and g.closed)


def leaving(home):
    """已经被认领、不会再反悔了。"""
    g = GATES.get(home)
    return bool(g and g.phase == "go")


@contextlib.contextmanager
def mail(home):
    """正在收一条消息：收完、进了队列（或者存好了）才停。"""
    done = post(home)
    try:
        yield
    finally:
        done()


def post(home):
    """同 mail，收完的时候叫返回的那个函数。"""
    g = GATES.get(home)
    if not g:
        return lambda *a: None
    with g.lock:
        g.mail += 1
    left = [1]

    def done(*a):
        with g.lock:
            g.mail -= left.pop() if left else 0
    return done


def taking(home):
    """正在退出，但来的消息还能收下存好。"""
    g = GATES.get(home)
    return bool(g and g.phase == "go" and not g.sealed)


async def seal(home, wait=30):
    """要退出了：不再收新的，已经在收的收完、存好再走。"""
    import asyncio
    g = GATES.get(home)
    if g:
        g.sealed = True
        end = time.monotonic() + wait
        while g.mail and time.monotonic() < end:
            await asyncio.sleep(0.05)


class Gate:
    """一个 ccim 进程一个，只在主循环里用。phase：None 没人要重启 → wait 还有活 → hold 收住了 → go 被认领了，就要停。
    hold 时又有了停不得的事、太久没人来认领，就放开接着等；go 之后来的什么都存盘，不看时间放开，只有认领的那一次作废了才放开。"""

    def __init__(self, home, bridge=None):
        self.home, self.bridge = home, bridge
        self.phase, self.id, self.ver, self.hold, self.until = None, None, 0, None, 0
        self.retry_at = 0
        self.rows = []
        self.live = {}                        # 收住之后来的：存盘那条的编号 → (原来那段话, submit 的参数)，没停成就照原样开始
        self.soft = {}                        # 收尾的事 → 第一次看到的时刻
        self.waits = {}                       # (对话, 哪一轮) → 在等的这段时间里它占了多久，以后看数据用
        self.mail = 0                         # 正在收的消息（下载附件、拼说明）：还没进队列，这时停掉就丢了
        self.lock = threading.Lock()          # 网页的消息在请求线程里进来
        self.sealed = False                   # 要退出了，不能再收了
        self.queued = set()                   # 收下的里面已经交给会话排着、还没交给 Agent 的（存盘那条的编号）：记录还在盘上，别再交一遍
        self.exiting = False                  # 进程要退出了
        self.cut = set()                      # 上次重启打断的、还没真正接着做的对话
        self.resuming = False                 # 还在一个个唤醒它们
        self.spawned = self.said = self.orphan = 0
        self.told = None
        GATES[home] = self
        _drop(_f(home, SAY))

    @property
    def closed(self):
        return self.phase in ("hold", "go")

    async def loop(self):
        import asyncio
        while True:
            await asyncio.sleep(0.2 if self.closed else 0.5 if self.phase else 1)
            try:
                self.tick()
            except Exception:
                log.exception("看能不能重启出错")

    def tick(self):
        now, d = time.time(), doing(self.home)
        if d and self._deal(d, now):
            return
        if not d and self.phase == "go":      # 认领的那一次作废了（没动手就退回了）
            self.release("那一次不做了")
        a = load(self.home)
        if not a:
            if self.phase and self.release("不重启了"):
                self.phase = self.id = None
                _drop(_f(self.home, SAY))
            return
        if (a["id"], a.get("ver")) != (self.id, self.ver):      # 换了一次，或者同一次又改了（代码、时间、立即）：重新看、重新收
            if not self.release("请求变了"):
                return
            if a["id"] != self.id:
                self.waits, self.soft = {}, {}
            self.phase, self.id, self.ver, self.retry_at = "wait", a["id"], a.get("ver"), 0
        has = owned(self.home)
        if not has and self.release("等重启的进程不在了") and now - max(self.spawned, a.get("touched") or 0) > 30:
            self.spawned = now                # 电脑重启过、被结束了：再起一个接着等
            from . import runtime
            runtime.spawn_waiter(self.home)
        self.rows = self.blockers(a)
        if self.phase == "wait":
            if has and not parked(a) and (a.get("now") or not self.rows and not self.mail and now >= max(self.retry_at, a.get("ready_at") or 0)):
                self.phase, self.hold, self.until = "hold", uuid.uuid4().hex[:8], now + HOLD
                log.info("可以重启了，新消息先收下")
        elif now > self.until:
            if self.release("这次没停成"):
                self.retry_at = now + RETRY
        elif self.rows and not a.get("now"):
            self.release("又有对话开始干活")
        self._say(a, now)

    def _deal(self, d, now):
        """有一次已经认领了。是来停我的：不再反悔。返回 True 就不用再看请求。"""
        mine = d.get("pid") == os.getpid()
        if mine and self.phase != "go":
            self.phase = "go"
            log.info("要重启了，新消息存好，起来后处理")
        if owned(self.home):
            self.orphan = 0
            return mine
        self.orphan = self.orphan or now      # 做的进程没了。看护进程会接着做；它也没了，就由我收拾
        if now - self.orphan > ORPHAN:
            self.orphan = 0
            settle(self.home, mine)
            return False
        return mine

    def _say(self, a, now):
        for r in self.rows:
            k = f"{r.get('chat') or r.get('title')}|{r.get('since') or ''}"
            w = self.waits.setdefault(k, {"chat": r.get("chat"), "base": r.get("base"), "from": r.get("from"), "start": round(now)})
            w["secs"] = round(now - w["start"])
        sig = (self.phase, self.hold, self.ver, json.dumps(self.rows, ensure_ascii=False))
        if sig != self.told or now - self.said > SAY_EVERY:
            changed, self.told, self.said = sig != self.told, sig, now
            with _locked(self.home):
                if (doing(self.home) or {}).get("pid") != os.getpid():
                    _write(_f(self.home, SAY), {"pid": os.getpid(), "id": self.id, "ver": self.ver, "phase": self.phase, "hold": self.hold,
                                                "until": self.until, "rows": self.rows, "waits": list(self.waits.values())[-50:], "at": now})
            f = getattr(self.bridge, "waiting_changed", None)
            if changed and f:                 # 网页：等的对话变了，马上换上
                f()

    def blockers(self, a):
        """重启会打断的、会丢的事：正在跑、排着、刚交过来还没开始、正在收尾的。"""
        now, rows, soft = time.time(), [], {}
        for r in (self.bridge.unsettled(not a.get("nokeep")) if self.bridge else []) + ([{"title": "上次重启打断的对话"}] if self.resuming else []):
            most = r.pop("soft", None)        # True 是 SOFT，也可以写多少秒
            if most:
                k = r.get("key") or r.get("chat") or r.get("title")
                soft[k] = self.soft.get(k) or now
                if now - soft[k] > (SOFT if most is True else most):
                    continue
            r.pop("key", None)
            rows.append(r)
        self.soft = soft
        return rows

    def release(self, why=""):
        """放开：收下的照来的顺序开始。返回放开了没有；已经被认领的放不开（和 take 用同一把锁，不会两边都成）。"""
        if not self.closed:
            return True
        with _locked(self.home):
            if (doing(self.home) or {}).get("pid") == os.getpid():
                self.phase = "go"
                return False
            self.phase, self.hold, self.told = "wait", None, None
            _drop(_f(self.home, SAY))
        log.info("恢复正常：%s", why)
        live, self.live = self.live, {}
        self.bridge and self.bridge.take_held(live=live)
        return True

    # ----- 交接：收住之后来的 -----

    def keep(self, chat, prompt, **kw):
        """收住之后交过来的一轮：存好、先不开工，返回 True。存不下来就抛错，不当成收到了。
        派来的活有人在这个进程里等结果，存了也接不回去：还能反悔就放开，照常开始，重启接着等。"""
        from .session import Kept, Task
        if not self.closed or not isinstance(prompt, str) or isinstance(prompt, Kept) or getattr(prompt, "on_start", None):   # 交回的结果在 hand_back 里存
            return False
        if isinstance(prompt, Task) and self.release("来了派来的活"):
            return False
        x = store(chat.b, chat.chat_id, record(prompt, **kw))
        self.live[x["id"]] = (prompt, kw)
        log.info("[%s] 正要重启，这条先收下，起来后处理", chat.chat_id[-6:])
        return True

    def forget(self, chat):
        """用户点了停下：和排着的一样，收下还没做的也不做了。"""
        for x in chat.b.saved(chat.chat_id).get("handover") or [] if self.live else []:
            if self.live.pop(x["id"], None):
                unstore(chat.b, chat.chat_id, x["id"])

    def resumed(self, cid):
        """被打断的对话真的接着做了（话已经交给 Agent，或者用户不要了）：才从名单里划掉。"""
        if cid in self.cut:
            self.cut.discard(cid)
            uncut(self.home, cid)


def uncut(home, cid):
    c = registry.read_state(home).get("restart_cut") or {}
    left = [x for x in c.get("chats") or [] if x != cid]
    registry.write_state(home, restart_cut=dict(c, chats=left) if left else None)


# ----- 收下的消息：存在对话记录的 handover 里，一条一条，来的先后就是处理的先后。话真的交给 Agent 了才删 -----

def record(prompt, reply_to=None, message_id=None, came=None):
    from .session import Task
    w = getattr(prompt, "tr", None)
    return {"text": str(prompt), "reply_to": reply_to, "mid": message_id,
            # 谁说的、按谁的权限跑：一定要有这一项。None 是没有单独说话人（按对话本来的）；fence 的 None、空字符串、访客编号各是一种，原样存
            "by": {"fence": prompt.fence, "who": getattr(prompt, "who", None)} if hasattr(prompt, "fence") else None,
            **({"task": True, "depth": getattr(prompt, "depth", 0), "group": getattr(prompt, "group", None)} if isinstance(prompt, Task) else {}),
            **({"raw": w.raw, "raw_mid": w.mid} if w else {})}


def store(b, cid, x):
    x = dict(x, id=uuid.uuid4().hex[:10], at=time.time())
    b.save(cid, handover=(b.saved(cid).get("handover") or []) + [x])
    return x


def unstore(b, cid, rid):
    rows = b.saved(cid).get("handover") or []
    left = [x for x in rows if x.get("id") != rid]
    if len(left) != len(rows):
        b.save(cid, handover=left or None)


def restore(b, cid, chat, live=None, back=None, lost=None):
    """收下的消息照来的顺序、照原来的样子接着处理，一条一轮。返回其中派来的活（Task），由平台接上等结果的那一方。
    live：没停成，原来那段话还在内存里（等结果的人也在），直接用它。back(记录, 交过去之后叫的函数)：交回的结果怎么处理。
    lost()：有一条不知道是谁说的、没有做。"""
    from . import translate
    from .runtime import GIVEN
    from .session import Speaker, Task, guest_of
    gate, out = of(b.home), []
    if gate and gate.closed:                  # 又要重启了：留在盘上，放开的时候、起来之后再交
        return out
    queued = gate.queued if gate else set()
    for x in list(b.saved(cid).get("handover") or []):
        if x.get("id") in queued:
            continue
        queued.add(x.get("id"))

        def done(rid=x.get("id")):
            queued.discard(rid)
            unstore(b, cid, rid)
        p, kw = (live or {}).get(x.get("id")) or (None, {"reply_to": x.get("reply_to"), "message_id": x.get("mid"), "came": x.get("at")})
        try:
            if x.get("told"):                 # 换回旧版本时说过「没有执行」的
                done()
            elif "by" not in x:               # 不知道是谁说的：不能当成对话主人说的来做
                log.warning("[%s] 收下的一条没记下是谁说的，不做", cid[-6:])
                done()
                lost and lost()
            elif x.get("back"):
                back and back(x, done)
            else:
                if p is None:
                    by, text = x["by"], x["text"]
                    if x.get("tried") and not text.startswith("/"):     # 上次交到一半平台没了，不知道 Agent 收没收到：说明是同一句
                        text = f"{GIVEN}\n\n{text}"
                    if x.get("task"):
                        p = Task(text)
                        p.depth = x.get("depth") or 0
                        if x.get("group"):
                            p.group = x["group"]
                        if by:
                            p.fence, p.who = by["fence"], by.get("who")
                    else:
                        p = Speaker(text, by["fence"]) if by else Mail(text)
                        if by:
                            p.who = by.get("who")
                        if x.get("raw"):
                            p = translate.said(p, x["raw"], x.get("raw_mid"), guest_of(b), getattr(chat, "agent", None), b.app_translate(cid))
                    if x.get("task"):
                        out.append(p)
                elif type(p) is str:
                    p = Mail(p)
                p.on_sent, p.on_try = done, lambda yes=True, rid=x.get("id"): b.save(
                    cid, handover=[dict(y, tried=yes) if y.get("id") == rid else y for y in b.saved(cid).get("handover") or []] or None)
                chat.submit(p, **kw)
        except Exception:                     # 这一条留着，下次起来再试；别的照做
            queued.discard(x.get("id"))
            log.warning("[%s] 收下的一条没接上", cid[-6:], exc_info=True)
    return out


class Mail(str):
    """收下过的一条普通消息：和原来那段话一样，只是能挂上轮到它时（on_try，参数 False 是确定没交过去）、交给 Agent 之后（on_sent）叫谁。"""


# ---------- 等着重启的独立进程 ----------

def settle(path, mine):
    """认领的那一次没有人在做了，由被重启的进程自己收拾。mine：要停的就是我，还没停成。
    没做完的退回成请求，重新等、重新做（换代码的几步重复做没关系）；我就是换上之后起来的，记下结果。"""
    with _locked(path):
        d = doing(path)
        if not d or owned(path):
            return
        from . import runtime
        want = runtime.launch_env(sys.executable).get("PYTHONPATH") or runtime.code_dir()
        mine = (mine or d.get("stage") != STARTING or runtime._env(d.get("python") or "") != runtime._env(sys.executable)   # 起来的不是它要换上的那个：
                or runtime._is_dev_install() and bool(want) and os.path.realpath(want) != os.path.realpath(runtime.SRC))    # 版本不对，或者不是那份代码
        if mine:
            a = load(path)                    # 这期间又来过一次的，合在一起
            base = {k: v for k, v in d.items() if k not in ("pid", "hold", "stage", "stuck", "at_stop", "python", "spare", "always", "err", "back", "commit", "waits")}
            base["callers"] = base["callers"] + [c for c in (a or {}).get("callers") or [] if c not in base["callers"]]
            base.update(ver=max(base.get("ver", 0), (a or {}).get("ver", 0)) + 1, touched=0, steps={**base["steps"], **((a or {}).get("steps") or {})},
                        labels=list(dict.fromkeys(base["labels"] + ((a or {}).get("labels") or []))))
            _write(_f(path, ASK), base)
            log.info("做重启的进程没了，重新排上")
        else:
            from . import daemon
            if d.get("always"):
                daemon.settle(path)           # 开机启动也换成它
            finish(path, d, ok=not d.get("err"), online=True, back=False, msg=d.get("err") or "已重启。")
        _drop(_f(path, DOING))


def mark(path, d, **kw):
    """记下做到哪一步了。停掉之后的每一步都要能接着往下走，写不进去也不能停在这里。"""
    d.update(kw)
    try:
        with _locked(path):
            _write(_f(path, DOING), d)
    except OSError:
        log.warning("做到哪一步没记下来", exc_info=True)


def take(path, a, forced=False, **more):
    """认领：它还收着、请求没改过、没过期、还是那个进程，就从现在起归我停；哪样变了都返回 None，重新等。
    forced：用户点了立即重启、它又一直没收住，不看它的回答。"""
    from . import daemon
    with _locked(path):
        cur, r, s = load(path), daemon.running(path), _read(_f(path, SAY)) or {}
        if not cur or (cur["id"], cur.get("ver")) != (a["id"], a.get("ver")) or doing(path) or parked(cur):
            return None
        if r and answers(path) and not (forced and cur.get("now")) and not (
                (s.get("pid"), s.get("id"), s.get("ver"), s.get("phase")) == (r[0], cur["id"], cur.get("ver"), "hold") and time.time() < s.get("until", 0)):
            return None
        d = dict(cur, **more, pid=r[0] if r else None, hold=s.get("hold"), stage=CLAIMED, waits=s.get("waits") if s.get("id") == cur["id"] else None)
        _write(_f(path, DOING), d)
        _drop(_f(path, ASK))
        return d


def wait(path, aid, prepare=None):
    """等到能停并且认领下来。返回 (认领的这一次, 重启锁)；中途取消了、要等的那个没换成，返回 (None, 说明)。
    prepare(请求)：认领之前做的事（取好代码），返回的记进这一次里。"""
    from . import daemon
    start, idle, forced = time.time(), 0, None
    while True:
        a, now = load(path), time.time()
        if not a or a["id"] != aid:
            return None, "这次重启取消了。"
        r, hold, go = daemon.running(path), parked(a), False
        no = "它正在终端前台运行，没法自动重启。在那个终端按 Ctrl+C，再运行 ccim start --always。" if r and r[1] == "fg" and not a.get("fg") else \
            {"gone": "一起重启的那个取消了，这个没有重启。", "failed": "一起重启的那个没换成，这个没有重启。"}.get(hold)
        if no:
            with _locked(path):
                finish(path, a, ok=False, online=bool(r), back=False, msg=no)
                _drop(_f(path, ASK))
            return None, no
        if hold:
            pass
        elif not r:                           # 已经不在跑了：留下的 busy 不算
            go = True
        elif answers(path):                   # 一直不回答的也不替它做主（problem 会说它没有响应），用户点了立即重启才直接停
            forced = (forced or now) if a.get("now") else None
            go = (say(path, a) or {}).get("phase") == "hold" or bool(forced) and now - forced > FORCE
        elif a.get("now"):
            go = True
        elif now >= (a.get("ready_at") or 0):
            idle = 0 if state_rows(path, a) else idle + 1
            go = idle > 2 or bool(a.get("limit")) and now - start > a["limit"]
        if go:
            lock = _flock(path, ".restart.lock")      # 旧版本的重启也认这把（#694）
            if lock:
                d = take(path, a, forced=bool(forced) and now - forced > FORCE, **(prepare(a) if prepare else {}))
                if d:
                    return d, lock
                lock.close()
        time.sleep(0.2 if go else 1)


def note_wait(path, a, s, rows):
    """这次等了谁、等了多久，记一行（~/.ccim/perf/restart-waits.jsonl），以后看数据用。不记内容和标题。"""
    f = os.path.join(registry.HOME, "perf", "restart-waits.jsonl")
    try:
        os.makedirs(os.path.dirname(f), exist_ok=True)
        rec = {"at": registry.now(), "kind": (registry.get(path) or {}).get("kind") or "feishu", "waited": round(time.time() - a["at"]),
               "now": bool(a.get("now")), "waits": (s or {}).get("waits") or [], "cut": len(rows)}
        old = []
        if os.path.exists(f) and os.path.getsize(f) > 1 << 20:      # 太大了只留后一半
            with open(f, encoding="utf-8") as fp:
                old = fp.readlines()
            old = old[len(old) // 2:]
        with open(f, "w" if old else "a", encoding="utf-8") as fp:
            fp.writelines(old + [json.dumps(rec, ensure_ascii=False) + "\n"])
    except OSError:
        log.debug("等了多久没记下来", exc_info=True)


def run(path, work, prepare=None, guard=False):
    """等到能停，再重启。work(认领的这一次) → {ok, online, back, msg}，真正停、换代码、起（runtime._finish），从记着的那一步往下做。
    guard：看护，排在别人后面，前一个没做完就没了才接着做。别的进程已经在等、取消了，返回 None。"""
    own = _flock(path, ".restart-waiter.lock", None if guard else 1)
    if not own:
        return None
    lock = None
    try:
        d = doing(path)
        if d:                                 # 前一个做到一半没了
            lock = _flock(path, ".restart.lock", 30)
        elif guard:
            return None
        else:
            a = edit(path, waiter=os.getpid())
            if not a:
                return None
            d, got = wait(path, a["id"], prepare)
            if not d:
                print(got, flush=True)
                return None
            lock = got
            note_wait(path, d, d, state_rows(path, d))
        res = work(d)
        finish(path, d, **res)
        _drop(_f(path, DOING))
        return res
    finally:
        if lock:
            lock.close()
        own.close()


def boot(path):
    """ccim 进程刚启动、什么都还没做时叫：有一次重启正停着换代码（系统把它提前拉起来了），等换完。做的进程没了就不等，照常起来再收拾。
    返回等过没有。"""
    waited = False
    while (doing(path) or {}).get("stage") in BEFORE and doing(path).get("pid") != os.getpid() and owned(path):
        waited = True
        time.sleep(0.3)
    return waited


def result(path, aid, timeout=None, tell=None):
    """别的进程在等、在做的那次重启：等到它有结果。返回 {ok, msg}；timeout 秒内没有返回 None。tell(还在等谁) 在变化时叫。"""
    end, seen, gone = time.time() + timeout if timeout is not None else None, None, None
    while True:
        r, a, d = last(path), load(path), doing(path)
        if r and r.get("id") == aid:
            return r
        if aid in ((r or {}).get("past") or {}):
            return {"ok": r["past"][aid], "msg": "已重启。" if r["past"][aid] else "没换成。"}
        if aid not in ((a or {}).get("id"), (d or {}).get("id")):
            if gone:                          # 认领、记结果的那一下两边都没有：再看一次
                return {"ok": False, "msg": "这次重启取消了。"}
            gone = True
        else:
            gone = None
        rows = rows_of(path, a) if a and a["id"] == aid else []
        sig = [x.get("chat") or x.get("title") for x in rows]
        if tell and sig != seen:
            seen = sig
            tell(rows)
        if end and time.time() > end:
            return None
        time.sleep(1)
