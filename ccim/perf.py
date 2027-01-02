"""性能数据（#286）：接口和网页动作的耗时，只存在这台电脑上，开发页里看。

每条一行 JSON 记在 ~/.ccim/perf/perf.jsonl，按大小滚动（留 KEEP 份）。
慢的（超过 SLOW 秒）多记现场：参数、同时在处理几个请求，以及还没做完时它卡在哪段代码（看门狗抓的调用栈），并写一行日志方便对照。
分块耗时（#783）：一个请求里的几步各花多久（part），记在这条请求自己的记录里；每条接口记录带上当时有几个对话在干活（working）。
"""
import json, logging, os, sys, threading, time, uuid
from collections import Counter
from contextlib import contextmanager

from . import registry

log = logging.getLogger("ccim.perf")
SLOW = 1.0                      # 秒：超过就算慢，抓现场
STACK_AT = (1.0, 3.0, 10.0)     # 还没做完时，到这几个时间点各抓一次调用栈
MAX_BYTES, KEEP = 5 << 20, 3    # 每份 5MB，留 3 份（当前 + 2 份旧的）
WEB_KINDS = {"load", "state", "chat", "api", "nav", "ui", "long", "frame", "diff"}   # 网页报回来的几种

_lock = threading.Lock()
_flight = {}                    # 进行中的请求：编号 → {name, start, thread, stacks}
_watch = None
_now = threading.local()        # 这个线程正在处理的请求（Track），分块耗时记到它上面
working = None                  # 平台启动时给：() → 现在有几个对话在干活


def _dir():
    return os.path.join(registry.HOME, "perf")


def _file(i=0):
    return os.path.join(_dir(), "perf.jsonl" + (f".{i}" if i else ""))


def _write(rec):
    line = json.dumps(rec, ensure_ascii=False) + "\n"
    with _lock:
        try:
            os.makedirs(_dir(), exist_ok=True)
            p = _file()
            if os.path.exists(p) and os.path.getsize(p) > MAX_BYTES:
                for i in range(KEEP - 1, 0, -1):
                    if os.path.exists(_file(i - 1)):
                        os.replace(_file(i - 1), _file(i))
            with open(p, "a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            log.debug("性能数据写不进去", exc_info=True)


def _stack(thread_id):
    """那个线程现在在哪：ccim 自己的代码，加上最里面那一层（卡在读文件、等网络时是标准库）。"""
    frame = sys._current_frames().get(thread_id)
    rows = []
    while frame:
        c = frame.f_code
        rows.append((c.co_filename, frame.f_lineno, c.co_name))
        frame = frame.f_back
    rows.reverse()
    if not rows:
        return []
    mine = lambda p: f"{os.sep}ccim{os.sep}" in p
    keep = [r for r in rows if mine(r[0]) and not r[0].endswith(f"{os.sep}perf.py")]
    if rows[-1] not in keep:
        keep.append(rows[-1])
    name = lambda p: p.split(f"{os.sep}ccim{os.sep}", 1)[-1] if mine(p) else "(lib) " + os.path.basename(p)
    return [f"{name(f)}:{n} {fn}" for f, n, fn in keep[-12:]]


def _spot(stack):
    """一个调用栈落在哪：最里面那层 ccim 的代码，卡在标准库里的再带上那一层。"""
    own = [s for s in stack if not s.startswith("(lib) ")]
    if not own:
        return stack[-1] if stack else ""
    return own[-1] + (" → " + stack[-1][6:] if stack[-1].startswith("(lib) ") else "")


def _watchdog():
    while True:
        time.sleep(0.25)
        now = time.monotonic()
        with _lock:
            items = list(_flight.values())
        for it in items:
            took = now - it["start"]
            if len(it["stacks"]) < len(STACK_AT) and took >= STACK_AT[len(it["stacks"])]:
                try:
                    it["stacks"].append({"at": round(took, 1), "stack": _stack(it["thread"])})
                except Exception:
                    it["stacks"].append({"at": round(took, 1), "stack": []})


def _start_watch():
    global _watch
    if _watch is None:
        with _lock:
            if _watch is None:
                _watch = threading.Thread(target=_watchdog, name="ccim-perf", daemon=True)
                _watch.start()


def _short(v, n=80):
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    return s if len(s) <= n else s[:n] + "…"


def ctx_of(q=None, body=None):
    """记下来帮忙定位的参数：GET 的查询参数；POST 只记有哪些字段和几个编号类的值，不记内容。"""
    out = {}
    if q:
        out["q"] = {k: _short(v) for k, v in q.items()}
    if isinstance(body, dict):
        out["keys"] = sorted(body)[:20]
        ids = {k: _short(body[k], 60) for k in ("id", "chat", "agent", "machine", "name", "date", "view") if isinstance(body.get(k), str)}
        if ids:
            out["ids"] = ids
    return out


_UA = (("obsidian", "obsidian"), ("ccim-pocket", "pocket"), ("electron", "electron"), ("edg/", "edge"),
       ("chrome/", "chrome"), ("firefox/", "firefox"), ("safari/", "safari"), ("applewebkit", "webkit"),
       ("curl/", "curl"), ("python", "python"), ("okhttp", "android"), ("dalvik", "android"))   # 小写比


def src_of(headers):
    """请求是谁发的（#1047）：哪个程序（看 User-Agent）+ 网页自己报的页面和在不在前台（X-CCIM-Src），
    应用带凭据的再标上 app。每条记录都带，好按来源数清是谁在反复拉。"""
    ua = (headers.get("User-Agent") or "").lower()
    who = next((v for k, v in _UA if k in ua), "other" if ua else "none")
    page = "".join(c for c in (headers.get("X-CCIM-Src") or "") if c.isalnum() or c in " -_")[:60].strip()
    if page == "-":
        page = ""
    if headers.get("X-CCIM-App"):
        page = (page + " app").strip()
    return f"{who} {page}".strip()


@contextmanager
def part(name):
    """这个请求里的一步：with perf.part("chats"): …。同名的累加；不在请求里（定时器、主循环自己的事）就什么都不记。"""
    t = getattr(_now, "track", None)
    if t is None:
        yield
        return
    t0 = time.monotonic()
    try:
        yield
    finally:
        add(name, (time.monotonic() - t0) * 1000, t)


def add(name, ms, track=None):
    """别的线程替这个请求做的那一步（主循环里排队、执行）：把 current() 取到的请求传回来。"""
    t = track or getattr(_now, "track", None)
    if t is not None:
        with _lock:
            t.parts[name] = t.parts.get(name, 0) + ms


def current():
    return getattr(_now, "track", None)


TALLY_EVERY = 30                # 秒：不在请求里的零碎耗时（主循环读写状态文件）攒这么久汇总成一条
_tally = {}                     # 名字 → [次数, 合计毫秒, 最长一次]
_tally_at = time.monotonic()


def tally(name, ms):
    """不属于哪个请求、又很零碎的耗时（#799）：攒着，每 TALLY_EVERY 秒每个名字写一条汇总
    {k: "tally", n, ms: 最长一次, c: 次数, sum: 合计, w}。写文件在锁外做，调用的地方（主循环）不等磁盘以外的东西。"""
    global _tally_at
    out = None
    with _lock:
        t = _tally.setdefault(name, [0, 0.0, 0.0])
        t[0] += 1
        t[1] += ms
        t[2] = max(t[2], ms)
        now = time.monotonic()
        if now - _tally_at >= TALLY_EVERY:
            out, _tally_at = dict(_tally), now
            _tally.clear()
    if out:
        w, at = _working(), round(time.time(), 3)
        for n, (c, total, top) in out.items():
            rec = {"at": at, "k": "tally", "n": n, "ms": round(top, 1), "c": c, "sum": round(total, 1)}
            if w is not None:
                rec["w"] = w
            _write(rec)


def _working():
    try:
        return working() if working else None
    except Exception:
        return None


class Track:
    """包住一个请求：with perf.Track("api", "/api/state", via=…) as t: …；t.status、t.size 做完前填上。"""

    def __init__(self, kind, name, **ctx):
        self.kind, self.name, self.ctx = kind, name, ctx
        self.status = self.size = None
        self.parts = {}

    def __enter__(self):
        _start_watch()
        self.id = uuid.uuid4().hex[:8]
        self.t0 = time.monotonic()
        self.it = {"name": self.name, "start": self.t0, "thread": threading.get_ident(), "stacks": []}
        with _lock:
            self.busy = len(_flight)               # 进来时已经有几个在处理
            _flight[self.id] = self.it
        self.outer, _now.track = getattr(_now, "track", None), self
        self.work = _working()
        return self

    def took(self):
        return (time.monotonic() - self.t0) * 1000

    def __exit__(self, et, ev, tb):
        _now.track = self.outer
        with _lock:
            _flight.pop(self.id, None)
            parts = dict(self.parts)
        ms = self.took()
        rec = {"at": round(time.time(), 3), "k": self.kind, "n": self.name, "ms": round(ms, 1)}
        if self.work is not None:
            rec["w"] = self.work
        if parts:                                  # 不只记慢的：要看分布
            rec["parts"] = {k: round(v, 1) for k, v in parts.items()}
        if self.status is not None:
            rec["st"] = self.status
        if self.ctx.get("src"):
            rec["src"] = self.ctx["src"]
        if et is not None:
            rec["st"] = rec.get("st") or "error"
        if ms >= SLOW * 1000:
            rec.update(id=self.id, busy=self.busy, **{k: v for k, v in self.ctx.items() if v not in (None, "", {}, [])})
            if self.size is not None:
                rec["size"] = self.size
            if self.it["stacks"]:
                rec["stacks"] = self.it["stacks"]
            log.info("慢请求 %s %s %.0fms（同时 %s 个）[%s]", self.kind, self.name, ms, self.busy, self.id)
        _write(rec)
        return False


def web(items, machine=None):
    """网页报回来的耗时：[{k, n, ms, server?, ctx?}]。"""
    now = round(time.time(), 3)
    for x in (items or [])[:200]:
        if not isinstance(x, dict) or x.get("k") not in WEB_KINDS:
            continue
        try:
            ms = float(x.get("ms"))
        except (TypeError, ValueError):
            continue
        if not 0 <= ms < 600000:
            continue
        rec = {"at": now, "k": "web." + x["k"], "n": _short(str(x.get("n") or ""), 120), "ms": round(ms, 1)}
        if isinstance(x.get("server"), (int, float)):
            rec["server"] = round(float(x["server"]), 1)
        for k in ("c", "sum", "w"):               # 主线程耗时的汇总（#787）：次数、合计、当时几个对话在干活
            if isinstance(x.get(k), (int, float)) and not isinstance(x[k], bool) and 0 <= x[k] < 1e9:
                rec[k] = round(float(x[k]), 1)
        if ms >= SLOW * 1000:
            rec["id"] = uuid.uuid4().hex[:8]
            if isinstance(x.get("ctx"), dict):
                rec.update({k: _short(v) for k, v in list(x["ctx"].items())[:10]})
            if machine:
                rec["from"] = _short(machine, 40)
        _write(rec)


def _read(since):
    rows = []
    for i in range(KEEP - 1, -1, -1):
        try:
            with open(_file(i), encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if r.get("at", 0) >= since:
                        rows.append(r)
        except OSError:
            pass
    return rows


def _pct(xs, p):
    return xs[min(len(xs) - 1, int(len(xs) * p))] if xs else 0


def summary(hours=24, slow=30):
    """开发页：每个（种类, 名字）的次数、中位数、九成在多少以内、最长；最近最慢的几次（带现场）。"""
    hours = max(1, min(int(hours or 24), 24 * 14))
    since = time.time() - hours * 3600
    rows = _read(since)
    groups = {}
    for r in rows:
        groups.setdefault((r.get("k", ""), r.get("n", "")), []).append(r)
    out = []
    for (k, n), rs in groups.items():
        ms = sorted(r["ms"] for r in rs)
        g = {"k": k, "n": n, "count": len(rs), "p50": _pct(ms, .5), "p90": _pct(ms, .9), "max": ms[-1],
             "slow": sum(1 for x in ms if x >= SLOW * 1000),
             "errors": sum(1 for r in rs if isinstance(r.get("st"), int) and r["st"] >= 500 or r.get("st") == "error")}
        sv = sorted(r["server"] for r in rs if "server" in r)
        if sv:
            g["server_p50"] = _pct(sv, .5)
        out.append(g)
    out.sort(key=lambda g: -(g["p90"] * g["count"]))   # 总共耗掉的时间多的排前面
    slowest = sorted((r for r in rows if r.get("ms", 0) >= SLOW * 1000), key=lambda r: -r["ms"])[:slow]
    where = Counter()
    for r in rows:
        for s in r.get("stacks") or []:
            if s.get("stack"):
                where[_spot(s["stack"])] += 1
    return {"hours": hours, "total": len(rows), "slow_ms": SLOW * 1000, "groups": out[:80], "slowest": slowest,
            "hotspots": [{"at": w, "n": c} for w, c in where.most_common(10)]}


# ----- 对话启动（#1164）：每一轮从用户发出消息到 Agent 开始回应用了多久 -----
# 一月一个文件 perf/turns-YYYY-MM.jsonl，一轮一行，留一年：perf.jsonl 只够存一两天，看不出有没有慢慢变差。
# 只记耗时、编号和当时的情况，不记说了什么。

TURN_PARTS = ("wait", "start", "hand", "reply")   # 排队、启动底座、把话交过去、等它开始回应（毫秒）


def _turn_file(at):
    return os.path.join(_dir(), time.strftime("turns-%Y-%m.jsonl", time.localtime(at)))


def turn(info, **parts):
    """parts：各段用了几秒，不知道的写 None。"""
    now = time.time()
    ms = {k: round(v * 1000) for k, v in parts.items() if v is not None}
    rec = {"at": round(now, 1), "ms": sum(ms.values()), **ms, **{k: v for k, v in info.items() if v is not None}}
    try:
        rec["load"] = round(os.getloadavg()[0] / (os.cpu_count() or 1), 2)   # 平均每个核有几个任务在跑、在等：超过 1 就是忙不过来
    except (OSError, AttributeError):
        pass
    w = _working()
    if w is not None:
        rec["w"] = w
    p = _turn_file(now)
    with _lock:
        os.makedirs(_dir(), exist_ok=True)
        fresh = not os.path.exists(p)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if fresh:                                  # 新的一个月：删掉太久以前的
            y, m = time.localtime(now)[:2]
            cut = f"turns-{y - 1:04d}-{m:02d}.jsonl"
            for n in os.listdir(_dir()):
                if n.startswith("turns-") and n < cut:
                    os.remove(os.path.join(_dir(), n))


def _turn_rows(since):
    rows = []
    try:
        names = sorted(n for n in os.listdir(_dir()) if n.startswith("turns-") and n >= os.path.basename(_turn_file(since)))
    except OSError:
        return rows
    for n in names:
        with open(os.path.join(_dir(), n), encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                    if r["at"] >= since and r["ms"] >= 0:
                        rows.append(r)
                except (ValueError, KeyError, TypeError):
                    continue
    return rows


def _spread(rows, key="ms"):
    xs = sorted(r[key] for r in rows if isinstance(r.get(key), (int, float)))
    return {"n": len(xs), "p50": _pct(xs, .5), "p90": _pct(xs, .9)}


def _turn_stats(rows):
    """一段时间的：总的、各段的。没等到回应的不算进去（停在几秒是用户点的，不是它快），只数有几次。启动只看冷启动的。"""
    ok = [r for r in rows if r.get("st") == "ok"]
    cold = [r for r in ok if r.get("cold")]
    return {**_spread(ok), "cold": len(cold), "none": len(rows) - len(ok),
            "parts": {k: _spread(cold if k == "start" else ok, k) for k in TURN_PARTS}}


def turns(days=30, slow=20):
    """开发页：最近 days 天（算今天）和再往前同样长的一段比，每天的分布，最慢的几次。"""
    try:
        days = max(1, min(int(days), 90))
    except (TypeError, ValueError):
        days = 30
    y, m, d = time.localtime()[:3]
    start = time.mktime((y, m, d - days + 1, 0, 0, 0, 0, 0, -1))
    rows = _turn_rows(time.mktime((y, m, d - days * 2 + 1, 0, 0, 0, 0, 0, -1)))
    now, before = [r for r in rows if r["at"] >= start], [r for r in rows if r["at"] < start]
    by = {}
    for r in now:
        by.setdefault(time.strftime("%Y-%m-%d", time.localtime(r["at"])), []).append(r)
    out = []
    for i in range(days):
        day = time.strftime("%Y-%m-%d", time.localtime(time.mktime((y, m, d - days + 1 + i, 12, 0, 0, 0, 0, -1))))
        rs = by.get(day) or []
        loads = sorted(r["load"] for r in rs if "load" in r)
        s = _turn_stats(rs)
        out.append({"day": day, **{k: s[k] for k in ("n", "p50", "p90", "none")}, "start": s["parts"]["start"]["p50"], "reply": s["parts"]["reply"]["p50"],
                    **({"load": _pct(loads, .9)} if loads else {})})
    return {"days": days, "now": _turn_stats(now), "before": _turn_stats(before) if before else None, "by_day": out,
            "slowest": [dict(r) for r in sorted(now, key=lambda r: -r["ms"])[:slow]]}
