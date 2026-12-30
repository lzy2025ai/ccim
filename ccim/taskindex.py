"""给应用的任务（#1040）：平台记着哪些对话在干活、哪些等你处理，取任务时只碰要返回的那几行，不再把全部对话过一遍。

每个对话算什么只有一个口径 board.task_judge，它读四样东西，各自什么时候要重算：
- 对话状态（state.json 里这个对话的 meta）：取的时候看只读的那份换没换（文件一改就是新的一份，旧的那份不会被改），
  换了就和上次对过的那份逐个比，变了的重算。不管是谁写的（主循环、请求线程、别的进程）都能看出来，不用在一百多处写入点挨个加通知。
- 对话记录（摘要）：Logs 每次追加、改写、改名、删掉都通知一声（Logs.watch），记下要重算的对话。
- 一轮答完还在跑的后台任务（channel.bg_of，只在内存里）：PlatformChannel.background 改的时候通知一声。
- 群里的成员（_board_marks 里的 crew）：在 mentions.where 里的群、有成员在等额度的群，每次取都重算（只有几个）。
账号按 share.owner_map 分开放；owner_map 换了一份就比一下，换了账号的挪过去。
没有哪一步要碰全部对话的「逐个判断」（看摘要、看群成员）；对话状态换了时的逐个比只看两份字典相不相等，三千个对话两三毫秒。
保留逐个判断的校验（verify）：测试里每一步都对，线上隔几分钟对一次，不一样的以逐个判断为准改过来并记日志。
"""
import bisect
import logging
import threading
import time

from . import board, share

log = logging.getLogger("ccim.taskindex")
CHECK_EVERY = 300                             # 秒：线上隔这么久拿逐个判断对一次
BUILD_AFTER = 30                              # 秒：平台启动后过这么久建索引（之前有人取就那时建）


class NoWatch(Exception):
    """对话记录改了不会通知（测试里换掉的渠道）：只能每次都逐个判断。"""


class TaskIndex:
    def __init__(self, pf):
        self.pf = pf
        self.lock = threading.Lock()          # 同步、取、校验
        self._dlock = threading.Lock()        # 只管 _dirty：记录的通知从主循环来，不能等 lock
        self._dirty = set()                   # 对话记录改过、还没重算的
        self.ready = False
        self.base = None                      # 上次对过的那份只读对话状态（不会被改，见 registry.peek_state）
        self.keys = []                        # base 里对话的先后
        self.owners = None                    # 上次对过的 share.owner_map
        self.seq = {}                         # 对话 → 先后：最近活动一样的按它排，和逐个判断（按对话状态里的顺序）一样
        self.entry = {}                       # 对话 → (账号, "busy" / "wait", attention, last_active)，只放算进来的
        self.waits = {}                       # 账号 → 三组（task_group），每组 [(last_active, -先后, 对话)] 升序
        self.busy = {}                        # 账号 → {对话: (last_active, 先后)}
        self.limited = set()                  # 带 limit 的对话（群成员在等额度）：它所在的群每次都重算
        self.hot = set()                      # 上次每次都重算的群：出来以后再算一次
        self.rebuilt = 0                      # 建过几次（测试看）

    # ----- 通知 -----

    def touch(self, *cids):
        """对话记录改了（Logs.watch）、后台任务变了。"""
        with self._dlock:
            self._dirty.update(cids)

    def _take(self):
        with self._dlock:
            out, self._dirty = self._dirty, set()
        return out

    # ----- 维护 -----

    def _place(self, cid, new):
        old = self.entry.get(cid)
        if old == new:
            return
        if old:
            if old[1] == "busy":
                self.busy[old[0]].pop(cid, None)
            else:
                g = self.waits[old[0]][board.task_group(old[2])]
                k = (old[3], -self.seq[cid], cid)
                i = bisect.bisect_left(g, k)
                if i < len(g) and g[i] == k:
                    del g[i]
                else:                         # 不该发生：先后被改过还没重排。照样删掉，别留下两份
                    g[:] = [x for x in g if x[2] != cid]
            del self.entry[cid]
        if new:
            if new[1] == "busy":
                self.busy.setdefault(new[0], {})[cid] = (new[3], self.seq[cid])
            else:
                bisect.insort(self.waits.setdefault(new[0], ([], [], []))[board.task_group(new[2])], (new[3], -self.seq[cid], cid))
            self.entry[cid] = new

    def _judge(self, cid, m):
        j = board.task_judge(self.pf, cid, m) if m is not None else None
        return (self.owners.get(cid), j[0], j[1], m.get("last_active") or "") if j else None

    def _reseq(self, keys):
        """对话的先后变了（删了、插在中间、整份重排过）：重新编号，排好的几组跟着重排。"""
        self.seq = {cid: i for i, cid in enumerate(keys)}
        self.waits = {a: tuple(sorted((la, -self.seq[c], c) for la, _, c in g) for g in gs) for a, gs in self.waits.items()}
        self.busy = {a: {c: (v[0], self.seq[c]) for c, v in d.items()} for a, d in self.busy.items()}

    def _hot(self, chats):
        """每次都要重算的群：mentions.where 里的（有成员在干活、排队），有成员在等额度的。"""
        out = {w[0] for w in list(getattr(self.pf.mentions, "where", {}).values())}
        out.update((chats.get(c) or {}).get("mention_of") for c in self.limited)
        out.discard(None)
        return out

    def _build(self):
        watch = getattr(self.pf.channel.logs, "watch", None)
        if watch is None:
            raise NoWatch()
        if self.touch not in watch:
            watch.append(self.touch)          # 先挂上再读：建的时候改了的会留在 _dirty 里，下次重算
        self._take()
        chats = self.pf.chats_view()
        self.base, self.keys, self.owners = chats, list(chats), share.owner_map(self.pf)
        self.seq = {cid: i for i, cid in enumerate(self.keys)}
        self.entry, self.waits, self.busy = {}, {}, {}
        self.limited = {cid for cid, m in chats.items() if m.get("limit")}
        for cid, m in chats.items():
            self._place(cid, self._judge(cid, m))
        self.hot = self._hot(chats)
        self.ready = True
        self.rebuilt += 1

    def _diff(self, chats):
        """对话状态换了一份：和上次对过的比，变了的、新的、删掉的重算。"""
        base = self.base
        changed = [cid for cid, m in chats.items() if base.get(cid) is not m and base.get(cid) != m]
        keys = list(chats)
        if keys != self.keys:
            n = len(self.keys)
            if keys[:n] == self.keys:         # 只是加在后面：原来的先后不变
                for i, cid in enumerate(keys[n:], n):
                    self.seq[cid] = i
            else:
                gone = base.keys() - chats.keys()
                for cid in gone:
                    self._place(cid, None)
                    self.limited.discard(cid)
                self._reseq(keys)
                changed += [(base.get(cid) or {}).get("mention_of") for cid in gone]
            self.keys = keys
        todo = set()
        for cid in changed:
            if not cid:
                continue
            todo.add(cid)
            m = chats.get(cid)
            if m is None:
                continue
            for p in (m.get("mention_of"), (base.get(cid) or {}).get("mention_of")):
                if p:
                    todo.add(p)               # 群成员的子对话变了，群也再算一次（便宜，多算不会错）
            if m.get("limit"):
                self.limited.add(cid)
            else:
                self.limited.discard(cid)
        self.base = chats
        return todo

    def _sync(self):
        """把索引追上现在：取、校验之前都先调（拿着 lock）。中途出错（读不了记录之类）下次从头建：要重算的已经取走了，不能接着用。"""
        try:
            if not self.ready:
                self._build()
            else:
                self._catch_up()
        except NoWatch:
            raise
        except BaseException:
            self.ready = False
            raise

    def _catch_up(self):
        chats = self.pf.chats_view()
        todo = self._diff(chats) if chats is not self.base else set()
        owners = share.owner_map(self.pf)
        if owners is not self.owners:
            moved = owners != self.owners
            self.owners = owners
            if moved:                         # 换了账号的挪过去（判断本身不看账号）
                todo.update(cid for cid, e in self.entry.items() if owners.get(cid) != e[0])
        hot = self._hot(chats)
        todo |= self._take() | hot | self.hot
        self.hot = hot
        for cid in todo:
            if cid in self.seq:
                self._place(cid, self._judge(cid, chats.get(cid)))

    # ----- 取 -----

    def pick(self, acct=None, limit=20):
        """和 board.task_scan(pf, 账号是 acct 的, limit) 给的一模一样。"""
        try:
            with self.lock:
                self._sync()
                chats = self.base
                busy = sorted((self.busy.get(acct) or {}).items(), key=lambda x: x[1][1])
                busy.sort(key=lambda x: x[1][0], reverse=True)
                gs = self.waits.get(acct) or ([], [], [])
                top, n = [], max(0, limit)
                for g in gs:
                    for x in reversed(g):
                        if len(top) >= n:
                            break
                        top.append(x[2])
                totals = (sum(len(g) for g in gs), len(gs[0]), len(gs[0]) + len(gs[1]))
        except NoWatch:
            return board.task_scan(self.pf, lambda cid: share.owner_map(self.pf).get(cid) == acct, limit)
        return board.task_out(self.pf, chats, [c for c, _ in busy], top, totals, limit)

    # ----- 校验 -----

    def verify(self):
        """逐个判断一遍和索引对，不一样的以逐个判断为准改过来。返回 [(对话, 索引里的, 逐个判断的)]：
        只算真漏了的（记录改了、通知还没处理的不算）。"""
        with self.lock:
            self._sync()
            chats = self.base
            want = {}
            for cid, m in chats.items():
                e = self._judge(cid, m)
                if e:
                    want[cid] = e
            bad = [(cid, self.entry.get(cid), want.get(cid)) for cid in self.entry.keys() | want.keys()
                   if self.entry.get(cid) != want.get(cid)]
            for cid, _, w in bad:
                self._place(cid, w)
            order = list(chats) != self.keys or any(self.seq.get(c) != i for i, c in enumerate(self.keys))
            if order:
                self._reseq(self.keys)
            with self._dlock:
                pending = set(self._dirty)
            missed = [b for b in bad if b[0] not in pending]
            if order:
                missed.append(("（对话先后）", None, None))
            return missed

    def check_loop(self):
        """平台启动后建一次（等启动时那阵忙过去），之后隔几分钟拿逐个判断对一次。"""
        time.sleep(BUILD_AFTER)
        try:
            with self.lock:
                self._sync()
        except NoWatch:
            return
        except Exception:
            log.exception("建任务索引出错")
        while True:
            time.sleep(CHECK_EVERY)
            try:
                t0 = time.monotonic()
                missed = self.verify()
                if missed:
                    log.warning("任务索引和逐个判断不一致，已改过来（%.0f 毫秒）：%s", (time.monotonic() - t0) * 1000, missed[:20])
            except NoWatch:
                return
            except Exception:
                log.exception("任务索引校验出错")
