"""还欠着结果的活（#1169）：派来的任务（对话 meta 的 jobs_in）、群里 @ 的（ats）。怎么记、怎么算完、重启后谁来接着做，规则都在这里。

一件一条，按编号记在做它的那个对话的 meta 里，平台重启后靠它按编号接着做、各自交回。一条里有：
  v       有它的是按这里的规则记的，没有的是升级前留下的
  start   什么时候交过来的
  prompt  交给 Agent 的原话，没做完才留着
  text    给人看的原话（群里的），接着做时用它说清是哪一件，不用再带一遍群里之前的内容
  stage   WAIT 还没交给 Agent（排着的、轮到了还在准备的）；SENT 已经交过去了；QUOTA 停在额度上，等刷新
  fence   这一轮按谁的权限跑（群里的必须有，没有的不接着做）
  more    做的时候补充进来的话
  stop    用户点了停止：当场记下，之后不管平台什么时候退出都不再做
  cut     平台正常退出时它停在半路
  state   有结果了：done / error / stopped / lost；out 是对话记录里没有的结果原文
  got     结果已经交回去了（只有派来的任务记，没交回的不清理）

为什么结束在发生的那一刻就定（Task.finish → Claim.end），不事后看平台是不是正在退出。
每件在一个进程里只能认领一次（Book.claim），正常恢复、补扫、额度刷新都从 Book.resume 走；认领了就要排进会话（hand），排不进去当场给结果。
对话 meta 里另有几项：now 正在跑的这一轮是哪件（没有编号的是 None）；下面四样是没有编号、但还没做完的，都是用户自己的：
  hit     上个进程停的时候断在哪一轮，sure 是确定要接着做（执行重启的记下了它被打断）。断在哪件（hit.job）只用来排先后，要不要另开一轮没有编号的看 own_cut
  unsent  停的时候还没交给 Agent 的话：now 轮到了没发过去的，later 排着的
  limit   停在额度上；own 是用户自己那一轮也停着
  own     额度刷新、换了模型，用户自己那一轮排上了、还没开工；head 是接着做时说的话
什么时候能删，只有三种：带着它的那一轮开工了（轮子上的 carries 写着带了哪几样，Chat._starting 删）；用户停掉了；用户又说了新的，
断掉的、等额度的那一轮不用再接（已经排上的不算，unsent 也不算：那些话还没人看过）。别的一轮开工不能顺手删。
有没有已经排上也看 carries（Chat.carrying），不另外记，所以再重启、唤醒几次都不会丢、也不会做两遍。
"""
import asyncio
import logging
import time

from . import limits, registry
from .runtime import FRESH, LATER, RESUME, resume_text

log = logging.getLogger("ccim")

WAIT, SENT, QUOTA = "wait", "sent", "quota"
KEYS = ("jobs_in", "ats")
HEAD, TAIL = "[对话「", "会自动交回那个对话] "   # 派来的活交给 Agent 时的开头（jobs._head），后面就是原话
FIRST = "刚才在做的是这件：\n"
MORE = "做的时候还补充了：\n"
LOST = "ccim 重启过，这件没做完。"
GONE = "等额度刷新的时候 Agent 被删掉了，这件没做完。"
LATE = "等额度刷新等得太久，这件没做完。"
SHUT = "等额度刷新的时候这个对话标成了已完成，这件没做完。"
RESAY = "升级前有没处理完的消息，请重新发送。"
FAILED = "这件没能接着做，还要的话重新交代一次。"
SWEEP = 150                                   # 重启后这么久还没人接着做的，自己找出来
KEEP = 10                                     # 做完、交回了的留最近几件
KEEP_DAYS = 30                                # 一直没人来取结果的，留这么久


def book(pf):
    """这个平台的账本。平台启动时就建好；测试里拼出来的平台用到时再建。"""
    b = pf.__dict__.get("owed")
    if b is None:
        b = pf.owed = Book(pf)
    return b


def again(head, what, more=()):
    """接着做某一件时交给 Agent 的话：说清是哪一件，一个对话里排着几件时不会做错。"""
    return "\n\n".join([head, *([FIRST + what] if what else []), *([MORE + "\n".join("- " + x for x in more)] if more else [])])


def record(prompt, **kw):
    return {"v": 1, "start": time.time(), "prompt": str(prompt), "stage": WAIT, **kw}


def opened(m):
    """这个对话里还没有结果的：[(哪一类, 编号, 记录)]。"""
    return [(k, w, e) for k in KEYS for w, e in (m.get(k) or {}).items() if isinstance(e, dict) and not e.get("state")]


def _spoke(logs, start):
    """从 start 那件派来之前最近一次正常答完算起，用户有没有在这里直接说过话（/model 这类命令不算）。"""
    from . import commands
    since = max((r.get("at") or 0 for r in logs if r.get("type") == "answer" and r.get("state") == "done" and (r.get("at") or 0) < start), default=0)
    return any(r.get("type") == "user" and not r.get("dispatch") and (r.get("at") or 0) > since
               and (commands.is_translate(r.get("text")) or not commands.ours(r.get("text"))) for r in logs)


def own_cut(m):
    """上个进程断在用户自己说的那一轮、确定要接着做。断在派来的、群里 @ 的那件上的不算：那件按编号接，不另开一轮。"""
    hit = m.get("hit") or {}
    return bool(hit.get("sure")) and not hit.get("job")


def pending(m):
    """除了有编号的，还有没有要接着做的。"""
    return own_cut(m) or bool(m.get("own") or m.get("unsent"))


def hand(c, task):
    """认领了的一件（或用户自己的话）排进会话 c，返回排上没有。没排上的当场给个结果，不能一直挂着；已经排上了的不算失败，不能再交一次。"""
    try:
        c.submit(task)
    except Exception:
        log.exception("[%s] %s 没能排进去", c.chat_id[-6:], getattr(task, "job", None) or "用户的话")
        if not any(i[0] is task for i in c.queue._queue):
            if hasattr(task, "finish"):
                task.finish("error", FAILED)
            return False
    return True


def _bare(text):
    """去掉重启时套在外面的那一层。"""
    return str(text or "").removeprefix(FRESH).lstrip()


def trim(es):
    """做完、交回了的只留最近几件；没做完的、结果还没被取走的都留着。"""
    old = time.time() - KEEP_DAYS * 86400
    done = [w for w, e in es.items() if e.get("state") and (e.get("got") or (e.get("done_at") or 0) < old)]
    for w in done[:max(0, len(es) - KEEP)]:
        del es[w]


def _close(e, state, out=None):
    for k in ("prompt", "text", "stage", "more", "stop", "cut"):
        e.pop(k, None)
    e.update(state=state, done_at=time.time(), **({"out": out[:20000]} if out else {}))


class Claim:
    """这个进程认领了的一件：会话做到哪一步、怎么结束的，当场记下。"""

    def __init__(self, book, cid, key, wid, on_turn=None, on_limit=None):
        self.book, self.cid, self.key, self.wid = book, cid, key, wid
        self.on_turn, self.on_limit = on_turn, on_limit

    def _edit(self, fn):
        return self.book.edit(self.cid, self.key, self.wid, fn)

    def entry(self):
        return self.book.get(self.cid, self.key, self.wid) or {}

    def turn(self, task):
        """轮到它了（task 是这一轮，接着做的可能换了一段话）。还没交给 Agent。"""
        self.book.live[self.wid] = task
        e = self.entry()
        was = e.get("stage")
        if was == QUOTA or e.get("cut"):      # 停在额度上的，停下之前交过去过。上次是怎么断的不用再记：这次突然没了，不能还当成正常退出
            self._edit(lambda e: (e.update(stage=SENT if was == QUOTA else was), e.pop("cut", None)))
        if self.on_turn:
            self.on_turn(task, was == QUOTA)

    def sent(self):
        if self.entry().get("stage") == WAIT:
            self._edit(lambda e: e.update(stage=SENT))

    def limit(self, until, snap=None):
        """停在额度上了。snap 是这一轮做过的步骤；别的活又撞上时也会来说一声，那时没有。"""
        if self.entry().get("stage") != QUOTA:
            self._edit(lambda e: e.update(stage=QUOTA))
        if self.on_limit:
            self.on_limit(until, snap)

    def stop(self):
        self._edit(lambda e: e.update(stop=True))

    def end(self, state, answer, cut):
        """有着落了。cut：平台要退出，把它停在半路，不算结束；用户自己关停平台的照样算停下。"""
        b, state = self.book, {"ok": "done"}.get(state, state)
        b.live.pop(self.wid, None)
        cut = cut and state != "done" and not self.entry().get("stop") and not b.shut()
        if cut:
            return self._edit(lambda e: e.update(cut=True))
        b.out[self.wid] = answer or ""
        late = answer if b.leaving() else None   # 平台正在退出：回答可能来不及写进对话记录
        b.close(self.cid, self.key, self.wid, state, late)


class Book:
    def __init__(self, pf):
        self.pf = pf
        self.live = {}                        # 认领了、还没着落的：编号 → 这一轮的 Task
        self.out = {}                         # 这个进程里做完的：编号 → 回答
        self.old = set()                      # 升级前留下的、不按老办法接着做的对话
        chats, hit = pf.chats(), False
        for m in chats.values():              # 上个进程停的时候断在哪一轮。要在这个进程开任何一轮之前取出来
            if m.get("now"):
                if own_cut(m):                # 上上次断的那一轮还没接着做，又断在另一轮：两样都要接
                    m["own"] = m.get("own") or {"head": RESUME}
                m["hit"], m["now"], hit = m["now"], None, True
        if hit:
            pf.store.write(chats)

    # ----- 记录 -----

    def get(self, cid, key, wid):
        view = getattr(self.pf, "chats_view", None) or self.pf.chats
        return ((view().get(cid) or {}).get(key) or {}).get(wid)

    def put(self, cid, key, wid, e, **meta):
        """记下新的一件。meta 是对话上要一起改的，省一次写。"""
        chats = self.pf.chats()
        if cid in chats:
            chats[cid].update(meta)
            es = chats[cid].setdefault(key, {})
            es[wid] = e
            trim(es)
            self.pf.store.write(chats)

    def edit(self, cid, key, wid, fn):
        chats = self.pf.chats()
        e = ((chats.get(cid) or {}).get(key) or {}).get(wid)
        if e is not None:
            fn(e)
            self.pf.store.write(chats)
        return e

    def close(self, cid, key, wid, state, out=None):
        """定下结果。已经有结果的不改。"""
        chats = self.pf.chats()
        e = ((chats.get(cid) or {}).get(key) or {}).get(wid)
        if e is None or e.get("state"):
            return e
        _close(e, state, out)
        if (chats[cid].get("hit") or {}).get("job") == wid:   # 断在这件上的，不用再接了
            chats[cid]["hit"] = None
        if key == "jobs_in" and state == "done":   # 结果由派它的人告诉用户，任务对话不再另外提醒一次
            chats[cid]["seen_at"] = time.time()
        self.pf.store.write(chats)
        return e

    def drop(self, cid, key, wid):
        chats = self.pf.chats()
        if wid in ((chats.get(cid) or {}).get(key) or {}):
            del chats[cid][key][wid]
            self.pf.store.write(chats)

    def got(self, cid, wid, chats=None):
        """任务的结果交回去了。chats：调用的人正要写的那份，一起写。"""
        self.out.pop(wid, None)
        mine = self.pf.chats() if chats is None else chats
        e = ((mine.get(cid) or {}).get("jobs_in") or {}).get(wid) or {}
        if e.get("state") and not e.get("got"):
            e["got"] = True
            if chats is None:
                self.pf.store.write(mine)

    # ----- 平台在不在退出 -----

    def leaving(self):
        return bool(getattr(self.pf, "quitting", False))

    def shut(self):
        """用户自己关停的，不是重启。"""
        return bool(getattr(self.pf, "home", None) and registry.read_state(self.pf.home).get("quit"))

    # ----- 认领 -----

    def claim(self, cid, key, wid, task, **on):
        """这一件由 task 这一轮来做，结果按编号记。已经有人在做、已经有结果、用户停掉的返回 False。"""
        e = self.get(cid, key, wid)
        if wid in self.live or not e or e.get("state") or e.get("stop"):
            return False
        task.claim, task.job = Claim(self, cid, key, wid, **on), wid
        self.live[wid] = task
        return True

    def left(self, cid):
        """没有结果、也没人认领的：[(哪一类, 编号, 记录)]。断在半路的那件在最前面，做过的其次，排着的按先后。
        顺手把不该接着做的结掉：用户停掉的、群里已经有结果的、缺了必要信息的。"""
        m = self.pf.chats().get(cid) or {}
        todo = [x for x in opened(m) if x[1] not in self.live]
        out, ends = [], self.pf.mentions.ended(cid) if any(k == "ats" for k, _, _ in todo) else {}
        for key, wid, e in todo:
            if key == "ats" and wid in ends:  # 退回过老版本、那边已经做完的：老版本不认识这份记录
                self.drop(cid, key, wid)
            elif e.get("stop"):
                self._end(cid, key, wid, "stopped")
            elif e.get("stage") not in (WAIT, SENT, QUOTA) or not isinstance(e.get("prompt"), str) or key == "ats" and "fence" not in e:
                self._end(cid, key, wid, "lost", LOST)
            else:
                out.append((key, wid, e))
        hit = (m.get("hit") or {}).get("job")
        return sorted(out, key=lambda x: (x[1] != hit, x[2]["stage"] == WAIT, x[2].get("start") or 0))

    # ----- 升级 -----

    def _upgrade(self):
        """升级前的老版本留下的，启动时认一遍，只认这一次。群成员的分不清是谁说的、派来的活老版本退出时就记成停下了，
        都不另开一轮没有编号的去接；宁可记成没做完、请对方重说，也不猜。普通对话和以前一样接着做。"""
        chats, say = self.pf.chats(), []
        for cid, m in chats.items():
            es = m.get("jobs_in") or {}
            if any(k in m for k in ("now", "hit", "ats")) or any("v" in e for e in es.values()) or not (m.get("mention_of") or es):
                continue
            self.old.add(cid)
            try:
                if self._old_member(m) if m.get("mention_of") else self._old_jobs(cid, m, chats):
                    say.append(cid)
            except Exception:
                log.exception("[%s] 升级前的记录没认出来", cid[-6:])
            m["hit"] = m.get("hit")           # 认过了
        if self.old:
            self.pf.store.write(chats)
        for cid in say:
            self._resay(cid)

    def _old_member(self, m):
        had, m["unsent"] = m.get("unsent"), None
        return had

    def _old_jobs(self, cid, m, chats):
        """老版本的任务对话：没做完的去对话记录里把原话对上，先交代的那件当作断在半路的；对不上的、派它的对话已经不等了的
        （别的电脑派来的看不到还等不等，也算）不接着做。unsent.now 里可能是某一件的原话：只认一字不差、而且只有一件对得上的，
        它还没结束就按编号接；不管对没对上都从 unsent 里拿走，不能当成用户说的再做一遍。返回有没有用户的话丢下了。"""
        es, un, lim = m.get("jobs_in") or {}, m.get("unsent") or {}, m.get("limit")
        todo = [w for w, e in es.items() if not e.get("state")]
        if not todo and not un and not lim:
            return False
        at = sorted(es, key=lambda w: es[w].get("start") or 0)
        logs = self.pf.channel.logs.read(cid)
        # 停在额度上的是谁：在那之前派来的都有了结果，就是用户自己说的那一轮
        jobs = [es[w].get("start") or 0 for w in at if lim and not (es[w].get("state") and (es[w].get("done_at") or 0) < (lim.get("at") or 0))]
        rows = [r for r in logs if r.get("type") == "user" and r.get("dispatch")]
        said = {}
        for w, after in zip(at, [*at[1:], None]):
            end = es[after].get("start") or 0 if after else float("inf")
            mine = [r.get("text") for r in rows if es[w].get("start") and es[w]["start"] <= r.get("at", 0) < end]
            said[w] = mine[0] if len(mine) == 1 else None
        now, fresh, lost = _bare(un.get("now")), None, False
        if now.startswith(HEAD):
            same = [w for w in at if said[w] and said[w] == now.partition(TAIL)[2]]
            if len(same) == 1:
                fresh = same[0] if same[0] in todo else None
            else:                             # 分不清是哪件：没结束的都不做
                said = {}
            un = dict(un, now=None)
        elif now.startswith(RESUME):          # 老版本替某一件说的「接着做」
            lost, un = LATER in now, dict(un, now=None)
        un = dict(un, later=[x for x in un.get("later") or [] if not _bare(x).startswith((HEAD, RESUME))])
        m["unsent"] = un if un.get("now") or un["later"] else None
        waits, first = (chats.get(m.get("dispatched_from")) or {}).get("jobs") or {}, True
        for w in at:
            if w not in todo:
                continue
            if said.get(w) and w in waits:
                es[w].update(v=1, prompt=now if w == fresh else said[w],
                             stage=WAIT if w == fresh or not first else QUOTA if lim else SENT)
            else:
                _close(es[w], "lost", LOST)
            first = False
        if fresh and not es[fresh].get("state"):
            m["hit"] = {"job": fresh, "sure": True}
        if lim and not jobs:
            m["limit"] = dict(lim, own=True)
        elif lim:                             # 有派来的停在额度上；用户那时候也说过话的，分不清他的做完没有，请他重新发
            m["limit"] = dict(lim, own=False) if opened(m) else None
            lost = lost or _spoke(logs, jobs[0])
        return lost

    def _resay(self, cid):
        """用户在这里说的话没有接着做：说一声，请他重新发。只说一次。"""
        logs = self.pf.channel.logs
        if not any(r.get("type") == "note" and r.get("text") == RESAY for r in logs.read(cid)):
            self.pf.channel._emit(cid, logs.append(cid, {"type": "note", "text": RESAY}))

    def _end(self, cid, key, wid, state, out=None):
        """没人认领的一件，直接定下结果；群里的写到群里那条上。"""
        self.close(cid, key, wid, state, out)
        if key == "ats":
            self.pf.mentions.settle(cid, wid)

    # ----- 接着做 -----

    def start(self):
        """平台起来了：先认一遍升级前留下的；停在额度上的放回去等着，和没重启过一样；上次没来得及写到群里的写上；过一会儿再补扫一遍。"""
        self._upgrade()
        st = registry.read_state(self.pf.home) if getattr(self.pf, "home", None) else {}
        for cid in (st.get("restart_cut") or {}).get("chats") or []:   # 唤醒是一个个错开的：先都记下，轮到之前又重启也不丢
            self.was_cut(cid)
        for cid, m in list(self.pf.chats().items()):
            try:
                for wid, e in list((m.get("ats") or {}).items()):
                    if e.get("state"):
                        self.pf.mentions.settle(cid, wid)
                if isinstance(m.get("limit"), dict) and opened(m):
                    self._park(cid)
            except Exception:
                log.exception("[%s] 重启前没做完的没能放回去", cid[-6:])
        t = asyncio.ensure_future(self._sweep())
        self.pf.background.add(t)
        t.add_done_callback(self.pf.background.discard)

    def _park(self, cid):
        from .session import Task
        for key, wid, e in self.left(cid):
            if e["stage"] != QUOTA:
                continue
            c = self._chat(cid)
            if not c:
                return self.give_up(cid, GONE)
            t = Task(e["prompt"])
            if self._bind(cid, key, wid, e, t):
                t.carried = True
                c.parked.append(t)

    def _chat(self, cid):
        from .platform import Problem
        try:
            return self.pf._bridge(cid).chat(cid, "p2p")
        except Problem:                       # Agent 删掉了
            return None

    def _bind(self, cid, key, wid, e, task):
        """把接着做的这一轮和这一件绑上。一件出错只结掉它自己，不影响别的。"""
        from . import jobs
        try:
            task.brief = e.get("text") or e["prompt"]
            return self.pf.mentions.resumed(cid, task, wid) if key == "ats" else jobs.resumed(self.pf, cid, task, wid)
        except Exception:
            log.exception("[%s] %s 没能接着做", cid[-6:], wid)
            self.live.pop(wid, None)
            if key == "ats":
                self.pf.mentions.tasks.pop(wid, None)
            self._end(cid, key, wid, "lost", LOST)
            return False

    async def _sweep(self):
        """重启时没记到「被打断」名单里的对话（直接停掉的、正好两轮之间的），里面欠着的也要有着落。只看确实有没做完的，不建没用的会话。"""
        await asyncio.sleep(SWEEP)
        if self.leaving():
            return
        todo = [cid for cid, m in self.pf.chats_view().items()
                if any(w not in self.live for _, w, _ in opened(m)) or pending(m)]
        for cid in todo:
            try:
                m = self.pf.chats().get(cid) or {}
                hit = m.get("hit") or {}
                for key, wid, e in self.left(cid):   # 做到一半平台突然没了的不自动重做：可能就是它弄的，会没完没了
                    if not e.get("cut") and not hit.get("sure") and (e["stage"] == SENT or wid == hit.get("job")):
                        self._end(cid, key, wid, "lost", LOST)
                c = self._chat(cid)
                if c:
                    self.resume(cid, c)
                else:
                    self.give_up(cid, LOST, every=True)
            except Exception:
                log.exception("[%s] 重启前没做完的没能接着做", cid[-6:])

    def was_cut(self, cid):
        """重启说它被打断了：用户自己说的那一轮记下确定要接着做；断在派来的活上的由那一件自己接着做，不另开一轮没有编号的。"""
        chats = self.pf.chats()
        m = chats.get(cid)
        if m is None:
            return
        if cid in self.old:
            if m.get("mention_of"):
                self.pf.mentions.lose_old(cid)
            said = [r for r in self.pf.channel.logs.read(cid) if r.get("type") == "user"][-1:]
            if said and not said[0].get("from_chat") and not m.get("unsent") and not opened(m):
                self._resay(cid)              # 断在用户在这里直接说的那一轮上
            return
        if "hit" not in m and "now" not in m:    # 上个进程是老版本，没记断在哪一轮；或者一轮都还没开始过
            m["hit"] = None if m.get("mention_of") or opened(m) else {"job": None, "sure": True}
            self.pf.store.write(chats)
        elif m.get("hit") and not m["hit"].get("sure"):
            m["hit"]["sure"] = True           # 又赶上重启、这一轮还没开始的，下次照样接着做
            self.pf.store.write(chats)

    def resume(self, cid, c, head=None, note=None):
        """接着做这个对话里没做完的，唯一的入口：各开一轮，按编号交回各自的结果。返回有没有接着做的。
        head：为什么停的，不写就是重启。额度刷新、换了模型的只管停在额度上的和有编号的，重启前没说完的等重启那次来接。
        已经排上、还没开工的不再排（Chat.carrying），记录留着：再重启还靠它。"""
        from .session import Carry, Task
        m, up = self.pf.chats().get(cid) or {}, c.carrying()
        own = None if "own" in up else m.get("own")
        un = {} if head else m.get("unsent") or {}
        now = None if "now" in up else un.get("now")
        later = [x for x in un.get("later") or [] if x not in up.get("later", ())]
        cut = not head and own_cut(m) and "hit" not in up
        held = bool(head) and any(p.job for p in c.waiting())
        todo = self.left(cid)
        if not (own or now or later or cut or held or todo):
            return False
        if note:
            self.pf.channel._emit(cid, self.pf.channel.logs.append(cid, {"type": "note", "text": note}))

        def mine(text, **carries):
            t = Task(text)
            t.carries, t.free = carries, self.pf._nobody_waits(cid) and not c.waiting()
            return t

        def some():                           # 排着的话一起交过去；命令要单独发
            n = next((i for i, x in enumerate(later) if x.startswith("/")), len(later)) or 1
            out, later[:] = later[:n], later[n:]
            return out
        first, rest = [], []
        if cut or now:                        # 断掉的那一轮，排在它后面的话一起带上
            with_ = some() if later and not later[0].startswith("/") and not (now or "").startswith("/") else []
            first.append(mine(resume_text({"unsent": {"now": now, "later": with_}}), **({"hit": True} if cut else {}), **({"now": True} if now else {}),
                              **({"later": with_} if with_ else {})))
        if own:
            rest.append(mine(own["head"], own=True))
        while later:                          # 用户自己排着的话，单独一轮，不混进任务的结果
            x = some()
            rest.append(Carry(resume_text({"unsent": {"now": x[0], "later": x[1:]}}), {"later": x}))
        # 断在哪件就先接哪件，再是用户排着的，再是排着的任务
        lead = todo[:1] if todo and not head and not first and todo[0][1] == (m.get("hit") or {}).get("job") else []
        for t in first:
            hand(c, t)
        for x in lead:
            self._again(cid, c, x, head)
        for t in rest:
            hand(c, t)
        if held:
            c.again(head)                     # 停在额度上、这个进程里一直等着的
        for x in todo[len(lead):]:
            self._again(cid, c, x, head)
        return True

    def _again(self, cid, c, x, head):
        from .session import Task
        key, wid, e = x
        t = Task(e["prompt"] if e["stage"] == WAIT else again(head or RESUME, e.get("text") or e["prompt"], e.get("more") or ()))
        if self._bind(cid, key, wid, e, t):
            hand(c, t)

    # ----- 停掉、不等了 -----

    def stop(self, cid, only=None, limit=True):
        """用户停掉这个对话（only：只停这一件）：还没人接着做的也算停下；断掉的那一轮、没交过去的话不再接着做，limit：也不再等额度刷新。返回有没有停到。"""
        todo = [x for x in self.left(cid) if only in (None, x[1])]
        for key, wid, _ in todo:
            self._end(cid, key, wid, "stopped")
        chats = self.pf.chats()
        m = chats.get(cid) or {}
        keys = ("hit", "unsent", "own", "limit") if limit else ("hit", "unsent", "own")
        if only or not any(m.get(k) for k in keys):
            return bool(todo)
        hit = bool(todo or pending(m) or limit and m.get("limit"))
        m.update({k: None for k in keys})
        self.pf.store.write(chats)
        return hit

    def give_up(self, cid, why, every=False):
        """停在额度上的不等了，都给个结果：等太久、对话标为已完成、Agent 删掉了。every：排着的也算。"""
        for key, wid, e in opened(self.pf.chats().get(cid) or {}):
            if not every and e.get("stage") != QUOTA:
                continue
            t = self.live.get(wid)
            if t:
                t.finish("error", why)
            else:
                self._end(cid, key, wid, "lost" if why == LOST else "error", why)
        for b in list(self.pf.bridges.values()):
            c = b.chats.get(cid)
            if c:
                c.waiting()                   # 有了结果的不再算停着，不然这个对话以后重启时都不能留给托管
