"""/usage：Claude 订阅的 5 小时额度、每周额度和用量明细，排成中文。

额度：每轮对话里 SDK 会推 RateLimitEvent（unifiedWindows 里有 five_hour、seven_day 的已用比例和重置时间），
记到 ~/.ccim/rate.json；/usage 的原始输出里也有 Current session / Current week 两行，新开的会话有时还没拿到就没有。
明细：用一个临时会话跑 Claude Code 自带的 /usage，按已知的句式翻成中文，认不出的原样保留。
额度要在会话里发过请求才有：缓存超过 10 分钟就先用 haiku 问一句最短的话再跑 /usage。

Codex（#436）：没有接口，额度和上下文都读它的会话记录（~/.codex/sessions 下 rollout 文件里的 token_count 事件）。
格式不是公开约定，读不到就当没有。
"""
import glob, json, os, re, time

from . import history, registry

WINDOWS = {"five_hour": "5 小时额度", "seven_day": "每周额度", "seven_day_opus": "每周额度（Opus）",
           "seven_day_sonnet": "每周额度（Sonnet）"}


def _file():
    return os.path.join(registry.HOME, "rate.json")


def record(info):
    """session 里收到 RateLimitEvent 时调用。"""
    raw = getattr(info, "raw", None) or {}
    wins = raw.get("unifiedWindows")
    if not wins:
        return
    data = {"windows": wins, "at": time.time()}
    tmp = _file() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, _file())


def cached():
    try:
        with open(_file(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _when(ts):
    t = time.localtime(ts)
    today = time.localtime()
    day = "今天" if t[:3] == today[:3] else time.strftime("%m-%d", t)
    return f"{day} {time.strftime('%H:%M', t)}"


def limit_lines(data=None):
    """「5 小时额度：已用 5%，今天 19:40 重置」这样的几行；没有数据返回 []。"""
    data = data or cached()
    if not data:
        return []
    out = []
    for key, name in WINDOWS.items():
        w = (data.get("windows") or {}).get(key)
        if not w or w.get("utilization") is None:
            continue
        if w.get("resetsAt") and w["resetsAt"] < time.time():
            out.append(f"**{name}**：已在 {_when(w['resetsAt'])} 重置")
            continue
        line = f"**{name}**：已用 {round(w['utilization'] * 100)}%"
        if w.get("resetsAt"):
            line += f"，{_when(w['resetsAt'])} 重置"
        out.append(line)
    return out


def short_status(data=None):
    """给 /status 用的一行：「5 小时已用 5% · 每周已用 14%」。数据旧了注明是什么时候的；过了重置时间的不显示旧数字。"""
    data = data or cached()
    if not data:
        return None
    w = data.get("windows") or {}
    now = time.time()
    parts = []
    for k, label in (("five_hour", "5 小时"), ("seven_day", "每周")):
        x = w.get(k) or {}
        if x.get("utilization") is None:
            continue
        if x.get("resetsAt") and x["resetsAt"] < now:
            parts.append(f"{label}已在 {_when(x['resetsAt'])} 重置")
        else:
            parts.append(f"{label}已用 {round(x['utilization'] * 100)}%")
    age = now - data.get("at", 0)
    if parts and age > STALE:
        parts[-1] += f"（{_ago(age)}的数据）"
    return " · ".join(parts) or None


STALE = 600                # 额度数据超过这么多秒就算旧了，查之前先刷新


def _ago(sec):
    return f"{int(sec // 60)} 分钟前" if sec < 3600 else f"{int(sec // 3600)} 小时前" if sec < 86400 else f"{int(sec // 86400)} 天前"


def stale():
    data = cached()
    return not data or time.time() - data.get("at", 0) > STALE


async def refresh(path, timeout=30):
    """额度要在会话里发过请求才拿得到：用最便宜的模型问一句最短的话，收下 RateLimitEvent。"""
    import asyncio
    from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, RateLimitEvent
    from .session import CLI

    async def ask():
        opts = ClaudeAgentOptions(cwd=path, cli_path=CLI, setting_sources=[], max_turns=1, model="haiku",
                                  extra_args={"no-session-persistence": None})   # 不留对话记录，否则会被列成终端对话（#84）
        async with ClaudeSDKClient(options=opts) as c:
            await c.query("只回答：好")
            async for m in c.receive_response():
                if isinstance(m, RateLimitEvent):
                    record(m.rate_limit_info)
    try:
        await asyncio.wait_for(ask(), timeout)
    except Exception:
        pass


# ---------- Codex ----------

CODEX_TAIL = 1 << 20       # token_count 在每次请求之后，读文件末尾就够了
CODEX_FILES = 20           # 最近几个会话都没带额度（比如用 API Key 登录）就不再往前翻
CODEX_WINDOWS = {300: "five_hour", 10080: "seven_day"}    # 窗口长度（分钟）→ 和 Claude 一样的键


def _token_counts(path):
    """rollout 文件末尾的 token_count 事件，新的在前。"""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - CODEX_TAIL))
            lines = f.read().split(b"\n")
    except OSError:
        return
    for line in reversed(lines):
        if b'"token_count"' not in line:
            continue
        try:
            p = json.loads(line).get("payload")
        except (ValueError, AttributeError):
            continue                          # 第一行可能被截断
        if isinstance(p, dict) and p.get("type") == "token_count":
            yield p


def codex_context(thread_id):
    """这个 Codex 对话的上下文占用，格式和 Claude 的一样；读不到返回 None。"""
    path = history.codex_file(thread_id)
    for p in _token_counts(path) if path else ():
        info = p.get("info") or {}
        used, limit = (info.get("last_token_usage") or {}).get("total_tokens"), info.get("model_context_window")
        if used is not None and limit:
            return {"used": used, "max": limit, "pct": round(used / limit * 100, 1), "at": registry.now()}
    return None


def _mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0


def _codex_windows(rate):
    if rate.get("limit_id") not in (None, "codex"):
        return {}
    out = {}
    for w in (rate.get("primary"), rate.get("secondary")):
        key = CODEX_WINDOWS.get((w or {}).get("window_minutes"))
        if key and w.get("used_percent") is not None:
            out[key] = {"utilization": w["used_percent"] / 100, "resetsAt": w.get("resets_at")}
    return out


def codex_limits():
    """最近一次 Codex 请求带回来的额度，形状和 rate.json 一样。账号的额度不分对话：桌面版、终端里用的也算，所以看最近改过的
    记录，不看这个对话的（老对话接着聊时记录还在当初的日期目录下，按目录排不行）。没有返回 None。"""
    files = glob.glob(os.path.expanduser("~/.codex/sessions/*/*/*/rollout-*.jsonl"))
    for path in sorted(files, key=_mtime, reverse=True)[:CODEX_FILES]:
        for p in _token_counts(path):
            wins = _codex_windows(p.get("rate_limits") or {})
            if wins:
                return {"windows": wins, "at": _mtime(path)}
    return None


def codex_status():
    data = codex_limits()
    return short_status(data) if data else None


def codex_report():
    data = codex_limits()
    if not data:
        return "额度暂时查不到，聊一句之后再发 /usage 试试。"
    age = time.time() - data["at"]
    return "\n".join(limit_lines(data) + ([f"这是{_ago(age)}的数据。"] if age > STALE else []))


# ---------- 明细翻译 ----------

_REASONS = [
    (r"was at >(\d+)k context", lambda m: f"发生在上下文超过 {int(m.group(1)) // 10} 万 token 时"),
    (r"came from sessions active for (\d+)\+ hours", lambda m: f"来自持续 {m.group(1)} 小时以上的会话"),
    (r"came from subagent-heavy sessions", lambda m: "来自大量使用子任务的会话"),
    (r"was while (\d+)\+ sessions ran in parallel", lambda m: f"发生在同时开着 {m.group(1)} 个以上会话时"),
]
_TOPS = {"Top skills": "用得最多的 skill", "Top subagents": "用得最多的子任务", "Top plugins": "用得最多的插件",
         "Top MCP servers": "用得最多的 MCP 服务", "Top tools": "用得最多的工具"}
_SKIP = ("You are currently using", "What's contributing", "Approximate, based on", "Current session", "Current week")


def translate(raw):
    """把 Claude Code /usage 的明细部分翻成中文。"""
    out = []
    for line in (raw or "").splitlines():
        s = line.strip()
        if not s or s.startswith(_SKIP):
            continue
        m = re.match(r"Last (24h|7d|\d+d) · ([\d,]+) requests · ([\d,]+) sessions", s)
        if m:
            span = {"24h": "最近 24 小时", "7d": "最近 7 天"}.get(m.group(1), "最近 " + m.group(1))
            out += ["", f"**{span}**：{m.group(2)} 次请求，{m.group(3)} 个会话"]
            continue
        m = re.match(r"(\d+)% of your usage (.+)", s)
        if m:
            for pat, fn in _REASONS:
                mm = re.fullmatch(pat, m.group(2))
                if mm:
                    out.append(f"· {m.group(1)}% {fn(mm)}")
                    break
            else:
                out.append(f"· {s}")
            continue
        m = re.match(r"(Top [A-Za-z ]+): (.+)", s)
        if m and m.group(1) in _TOPS:
            cmds = re.sub(r"(^|, )/", r"\1", m.group(2))      # f-string 里不能有反斜杠（Python 3.11）
            out.append(f"· {_TOPS[m.group(1)]}：{cmds}")
            continue
        out.append(s)
    return out


def _limits_from_raw(raw):
    """原始输出里的 Current session / Current week 两行（没有 rate.json 时兜底）。"""
    out = []
    for en, name in (("Current session", "5 小时额度"), ("Current week (all models)", "每周额度")):
        m = re.search(re.escape(en) + r": (\d+)% used(?: · resets (.+?))?(?: \(|$)", raw or "", re.M)
        if m:
            out.append(f"**{name}**：已用 {m.group(1)}%" + (f"，{m.group(2)} 重置" if m.group(2) else ""))
    return out


async def report(path):
    from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, RateLimitEvent, ResultMessage
    from .session import CLI
    raw = ""
    old = stale()
    try:
        opts = ClaudeAgentOptions(cwd=path, cli_path=CLI, setting_sources=[], max_turns=1, model="haiku",
                                  extra_args={"no-session-persistence": None})   # 不留对话记录，否则会被列成终端对话（#84）
        async with ClaudeSDKClient(options=opts) as c:
            if old:                           # 额度要发过请求才拿得到：用最便宜的模型问一句最短的
                await c.query("只回答：好")
                async for m in c.receive_response():
                    if isinstance(m, RateLimitEvent):
                        record(m.rate_limit_info)
            await c.query("/usage")
            async for m in c.receive_response():
                if isinstance(m, ResultMessage):
                    raw = m.result or ""
    except Exception:
        pass
    data = cached()
    fresh = data and time.time() - data.get("at", 0) < STALE
    limits = (limit_lines(data) if fresh else []) or _limits_from_raw(raw) or limit_lines(data)
    lines = limits or ["额度暂时查不到，聊一句之后再发 /usage 试试。"]
    detail = translate(raw)
    if detail:
        lines += detail + ["", "明细只统计这台电脑上的使用，不含其他设备和网页版。"]
    return "\n".join(lines)


# ---------- 任务面板额度卡：各底座（#1041） ----------

CODEX_KEEP = 60            # Codex 额度要翻会话记录，任务面板刷得勤，一分钟内用上次的
BALANCE_KEEP = 600         # DeepSeek 余额十分钟查一次，在后台线程里查，不让面板等
_codex_memo = {"at": 0, "data": None}
_balance = {"at": 0, "data": None, "key": None, "busy": False}


def _codex_cached():
    if time.time() - _codex_memo["at"] > CODEX_KEEP:
        _codex_memo.update(at=time.time(), data=codex_limits())
    return _codex_memo["data"]


def _fetch_balance(key):
    """DeepSeek 的余额接口：{"balance_infos": [{"currency": "CNY", "total_balance": "23.50", ...}]}。查不到返回 None。"""
    import http.client, ssl
    from .oneshot import HOST
    try:
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        ctx = ssl.create_default_context()
    c = http.client.HTTPSConnection(HOST, timeout=10, context=ctx)
    try:
        c.request("GET", "/user/balance", headers={"Authorization": "Bearer " + key, "Accept": "application/json"})
        r = c.getresponse()
        if r.status != 200:
            return None
        infos = json.loads(r.read()).get("balance_infos") or []
    except (OSError, ValueError, AttributeError):
        return None
    finally:
        c.close()
    info = next((i for i in infos if i.get("currency") == "CNY"), infos[0] if infos else None)
    try:
        money = float(info["total_balance"])
    except (TypeError, ValueError, KeyError):
        return None
    return {"balance": f"{money + 0.0:.2f}".replace("-0.00", "0.00"), "currency": info.get("currency") or "CNY", "at": time.time()}


def _refresh_balance(key):
    try:
        data = _fetch_balance(key)
    finally:
        _balance["busy"] = False
    if _balance["key"] == key:
        _balance.update(at=time.time(), data=data or _balance["data"])


def dsh_balance():
    """填了 DeepSeek Key 时的余额（上次查到的）；旧了就在后台再查一次。没填 Key 返回 None。"""
    import threading
    from .dsh import read_key
    key = read_key()
    if not key:
        return None
    if key != _balance["key"]:                # 换了 Key：之前的余额不算数
        _balance.update(key=key, data=None, at=0)
    if time.time() - _balance["at"] > BALANCE_KEEP and not _balance["busy"]:
        _balance["busy"] = True
        _balance["at"] = time.time()          # 查不到也等一轮再查
        threading.Thread(target=_refresh_balance, args=(key,), daemon=True, name="dsh-balance").start()
    return _balance["data"] or {}


def quotas():
    """各底座的额度：claude / codex 和 rate.json 一个形状（windows、at）；dsh 是余额（balance、currency、at），
    填了 Key 还没查到时是 {}。没有的底座不出现。"""
    out = {"claude": cached(), "codex": _codex_cached()}
    try:
        out["dsh"] = dsh_balance()
    except Exception:
        out["dsh"] = None
    return {k: v for k, v in out.items() if v is not None}
