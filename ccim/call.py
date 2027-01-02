"""和总台语音通话（#1139）：实时语音模型当接线员，负责听和说；要办的事交给总台（desk.py），结果由它念给用户听。

三方怎么连：
- 手机的声音用 WebRTC 直接和语音服务收发，不经过这里（延迟小，回声消除用手机系统的）。
- 这里和语音服务之间是一条控制连接（WebSocket）：带着密钥，交换 SDP、收字幕、收「交给后台办」的事、把结果送回去。
- 手机和这里走平常的接口：/api/call/start 交 SDP、ping 报平安、say 打字、end 挂断；字幕和状态用推送（type=calling，记在总台对话名下，不进记录）。
手机不见了（没网、App 被关）就收不到 ping，到点自己挂断：语音服务按通话时长计费。

语音服务做成可以换的：一个类实现 connect / say / tell / hint / answer / close，把收到的事件换成 Call 认得的几种（见 Qwen）。
"""
import asyncio
import json
import logging
import os
import re
import time
import uuid

from . import board, desk, registry

log = logging.getLogger("ccim.call")

LOST = 45                                     # 这么多秒没收到手机的 ping 就当它不见了
LONGEST = 60 * 60
WAIT = 20                                     # 接通最多等多久
VOICES = [["zhixia", "知夏", "亲切自然"], ["yunshu", "云舒", "从容清晰"], ["xiaoman", "小满", "明亮热情"], ["wanfeng", "晚风", "温柔耐心"],
          ["qingyou", "青柚", "清爽有条理"], ["poxiao", "破晓", "干脆利落"], ["xuesong", "雪松", "沉稳温和"], ["nanchuan", "南川", "贴近生活"]]

ROLE = """你是「总台」，用户的私人秘书，正在和用户打电话。用户手下有一群 AI 员工（Agent）在电脑上干活，你负责听用户安排、把事情交给后台去办、汇报进展。
## 怎么说话
- 像真人打电话：中文口语，一次说一两句，先说结论。不念编号、链接、文件路径，不说 Markdown 符号。
- 用户停顿、在想的时候等一等，别抢话；用户插话就停下来听。
- 说到某一件具体的事时，同时调用 show，让手机屏幕上亮出这件事。
## 哪些事交给后台
- 用户要安排、修改、追问某件事的细节，或者问了你不知道的：交给后台。交之前先应一声，比如「好，我来安排」。用户一口气说了几件事，分开交。
- 用户问现在都在忙什么、有什么等他处理：先调用 progress，拿到马上就答，不用交给后台。
- 闲聊、你已经知道答案的：直接答。没听清、不知道说的是哪一件：先问一句。
- 后台送来的结果，用你自己的话说给用户听，只说结果和要用户做什么。
## 不能做的
- 删除、付款、给别人发消息、批准权限这类要用户确认的事，你不能替他答应，也不能凭他一句话就算同意。告诉他「这个要在屏幕上点一下」。
- 没办的事不说办好了，没有的结果不编。
## Delegation Policy
Delegate to the backend when:
- 用户要安排一件事、改一件事、停掉一件事，或者问某件事的详细情况。
- 用户补充或纠正了刚才交代的事。
Do not delegate to the backend when:
- 用 progress 就能回答的进度问题；闲聊；你能直接回答的；信息不足、要先问清楚的。"""

HELLO = "（电话刚接通。先用一句话打个招呼，再用一两句说现在最要紧的、等用户处理的事；没有等他处理的就问他想安排什么。）"

TOOLS = [
    {"type": "function", "name": "progress", "description": "看现在哪些事在做、哪些做完了等用户处理。用户问进度、问有什么事时用，马上就有结果。",
     "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"type": "function", "name": "show", "description": "你说到某一件具体的事时调用，手机屏幕上会亮出这件事。",
     "parameters": {"type": "object", "properties": {"n": {"type": "integer", "description": "这件事的序号（progress 或开头的清单里给的）"}},
                    "required": ["n"], "additionalProperties": False}},
]


class Problem(Exception):
    pass


# ---------- 设置 ----------

def _path():
    return os.path.join(registry.HOME, "call.json")


def config():
    try:
        with open(_path(), encoding="utf-8") as f:
            c = json.load(f)
        return c if isinstance(c, dict) else {}
    except (OSError, ValueError):
        return {}


def public(c=None):
    """给网页和手机看的：密钥只露最后四位。"""
    c = config() if c is None else c
    key = c.get("key") or ""
    return {"ready": bool(key and c.get("workspace")), "provider": "qwen", "workspace": c.get("workspace") or "",
            "key_tail": key[-4:] if len(key) >= 12 else "", "voice": c.get("voice") or VOICES[0][0], "voices": VOICES}


def save(body):
    """body 里有哪项就改哪项；key 传空字符串是清掉。"""
    c = config()
    if "key" in body:
        key = str(body["key"] or "").strip()
        if key and not re.fullmatch(r"[\x21-\x7e]{12,200}", key):
            raise Problem("API Key 不对，整段复制过来再试。")
        c["key"] = key
    if "workspace" in body:
        ws = str(body["workspace"] or "").strip()
        if ws and not re.fullmatch(r"[A-Za-z0-9-]{4,64}", ws):
            raise Problem("业务空间 ID 不对，只有字母、数字和横线。")
        c["workspace"] = ws
    if "voice" in body:
        if body["voice"] not in [v[0] for v in VOICES]:
            raise Problem("没有这个声音。")
        c["voice"] = body["voice"]
    p = _path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    fd = os.open(p + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False, indent=1)
    os.replace(p + ".tmp", p)
    return public(c)


# ---------- 语音服务 ----------

class Qwen:
    """阿里云百炼 Qwen-Audio-Live，Client 委派模式：前台模型听和说，要办的事发 session.delegation.* 过来，用各自的 delegation_id 回。"""

    def __init__(self, cfg, on):
        self.cfg, self.on = cfg, on           # on(种类, 内容字典)：在事件循环里调
        self.ws = None
        self.reader = None
        self.opened = None
        self.closed = asyncio.Event()
        self.seen = set()

    def _url(self):
        return self.cfg.get("url") or f"wss://{self.cfg['workspace']}.cn-beijing.maas.aliyuncs.com/api-ws/v1/live?model=qwen-audio-4-live"

    async def connect(self, sdp, instructions, tools, history):
        """接上，交出手机的 Offer，返回 Answer。"""
        from websockets.asyncio.client import connect
        from websockets.exceptions import InvalidStatus
        self.opened = asyncio.get_running_loop().create_future()
        try:
            self.ws = await connect(self._url(), additional_headers={"Authorization": f"Bearer {self.cfg['key']}",
                                                                     "X-Session-Id": "sess_" + uuid.uuid4().hex},
                                    proxy=None, open_timeout=10, close_timeout=3, max_size=8 << 20)
        except InvalidStatus as e:
            code = e.response.status_code
            log.warning("语音服务拒绝了连接：%s", code)
            raise Problem("语音服务不认这个 API Key 或业务空间 ID，到设置里检查一下。" if code in (401, 403, 404) else f"语音服务出错了（{code}），过一会儿再试。")
        except (OSError, TimeoutError, asyncio.TimeoutError):
            raise Problem("连不上语音服务，检查电脑的网络。")
        self.reader = asyncio.ensure_future(self._read())
        session = {"model": "beta", "modalities": ["text", "audio"], "voice": self.cfg.get("voice") or VOICES[0][0],
                   "delegation": {"type": "client"}, "instructions": instructions, "tools": tools, "transport": {"type": "rtc", "sdp": sdp}}
        if history:
            session["input"] = [{"type": "message", "role": r, "content": [{"type": "input_text" if r == "user" else "output_text", "text": t}]}
                                for r, t in history]
        await self._send("session.update", session=session)
        try:
            return await asyncio.wait_for(asyncio.shield(self.opened), WAIT)
        except (TimeoutError, asyncio.TimeoutError):
            raise Problem("语音服务没有回应，再打一次。")

    async def _send(self, kind, **body):
        if not self.ws:
            return
        try:
            await self.ws.send(json.dumps({"type": kind, "event_id": "evt_" + uuid.uuid4().hex, **body}, ensure_ascii=False))
        except Exception:                     # 断了：_read 那边会收尾
            log.info("给语音服务发 %s 没发出去", kind)

    async def say(self, text):
        """用户打的字，和说的一样处理。"""
        await self._send("session.commentary.append", content=text)

    async def tell(self, op, text, failed=None):
        """一件事的结果，念给用户听。failed：没办成的原因种类（rejected / unknown）。"""
        await self._send("session.commentary.append", delegation_id=op, content=text, **({"error": {"outcome": failed}} if failed else {}))

    async def hint(self, op, text):
        """进度，先不念。"""
        await self._send("session.thinking.append", delegation_id=op, content=text)

    async def answer(self, call_id, out):
        await self._send("session.item.create", item={"type": "function_call_output", "call_id": call_id,
                                                      "output": json.dumps(out, ensure_ascii=False)})

    async def close(self):
        if not self.ws:
            return
        await self._send("session.close")
        try:
            await asyncio.wait_for(self.closed.wait(), 5)
        except (TimeoutError, asyncio.TimeoutError):
            pass
        try:
            await self.ws.close()
        except Exception:
            pass
        if self.reader:
            self.reader.cancel()

    async def _read(self):
        err = None
        try:
            async for raw in self.ws:
                try:
                    self._event(json.loads(raw))
                except Problem as e:
                    err = str(e)
                    break
                except Exception:
                    log.warning("语音服务的事件没处理好", exc_info=True)
        except asyncio.CancelledError:
            return
        except Exception as e:
            log.info("和语音服务断开了：%s", e)
        err = err or "通话断了。"
        if self.opened and not self.opened.done():
            self.opened.set_exception(Problem(err))
        self.closed.set()
        self.on("gone", {"why": err})

    def _event(self, e):
        kind = e.get("type") or ""
        eid = e.get("event_id")
        if eid:
            if eid in self.seen:
                return
            self.seen.add(eid)
        if kind == "session.updated":
            sdp = (((e.get("session") or {}).get("transport") or {}).get("sdp") or "").strip()
            if not self.opened.done():
                if not sdp:
                    raise Problem("语音服务没有接通，再打一次。")
                self.opened.set_result("\r\n".join(sdp.splitlines()) + "\r\n")
        elif kind in ("session.input_transcript.delta", "session.output_transcript.delta"):
            self.on("text", {"who": "me" if "input" in kind else "desk", "text": e.get("delta") or "",
                             "start": e.get("start_ms") or 0, "end": e.get("end_ms") or 0})
        elif kind == "session.delegation.created":
            said = [m.get("content") for m in ((e.get("context") or {}).get("messages") or []) if m.get("role") == "user" and m.get("content")]
            self.on("new", {"op": e["delegation_id"], "text": e.get("summary") or "", "said": said[-3:]})
        elif kind == "session.delegation.update":
            self.on("update", {"op": e["delegation_id"], "target": e.get("target_delegation_id"), "text": e.get("summary") or ""})
        elif kind == "session.delegation.get":
            self.on("get", {"op": e["delegation_id"], "targets": e.get("target_delegation_ids") or []})
        elif kind == "session.delegation.cancel":
            self.on("cancel", {"op": e["delegation_id"], "targets": e.get("target_delegation_ids") or [e.get("target_delegation_id")]})
        elif kind == "session.event":
            item = (e.get("event") or {}).get("item") or {}
            if (e.get("event") or {}).get("type") == "response.output_item.done" and item.get("type") == "function_call":
                try:
                    args = json.loads(item.get("arguments") or "{}")
                except ValueError:
                    args = {}
                self.on("func", {"id": item.get("call_id"), "name": item.get("name"), "args": args if isinstance(args, dict) else {}})
        elif kind == "session.closed":
            self.closed.set()
        elif kind == "error":
            msg = ((e.get("error") or {}).get("message") or "")[:200]
            log.warning("语音服务报错：%s", msg)
            if not self.opened.done():
                raise Problem("语音服务没有接通：" + (msg or "再打一次。"))


SERVICES = {"qwen": Qwen}


# ---------- 一通电话 ----------

class Call:
    def __init__(self, pf, cid, service=None):
        self.pf, self.desk = pf, cid
        self.id = "call-" + uuid.uuid4().hex[:10]
        self.start = time.time()
        self.seen = time.time()
        self.segs = []                        # 字幕的小段 [{"who","text","start","end","typed"}]，按开始的时间排
        self.lines = []                       # 并好的句子 [{"who","text"}]
        self.ops = {}                         # 操作编号 → {"text", "state", "answer", "root"}
        self.works = {}                       # 总台派出去的卡片编号 → 操作编号
        self.items = []                       # 清单里的事：序号就是下标 + 1
        self.focus = None
        self.ended = None                     # 挂断的原因
        self.greeted = False
        self.told = []                        # 已经念过的总台回答：总台做完回来汇报时靠它认出哪些是新的
        self.jobs = set()
        cfg = config()
        self.svc = (service or SERVICES["qwen"])(cfg, self._on)

    # 开始、结束

    async def connect(self, sdp):
        snap = await self._snapshot()
        sdp = await self.svc.connect(sdp, ROLE + "\n## 现在的情况\n" + snap, TOOLS, self._history())
        self.pf.channel.events.on_publish.append(self._watch)
        self._job(self._guard())
        return sdp

    def _history(self):
        """最近和总台说过的几句，接着聊不用从头讲。"""
        rows = [r for r in self.pf.channel.logs.read(self.desk) if r.get("type") in ("user", "answer") and (r.get("text") or "").strip()]
        return [("user" if r["type"] == "user" else "assistant", r["text"].strip()[:500]) for r in rows[-8:]]

    async def _guard(self):
        while not self.ended:
            await asyncio.sleep(3)
            if time.time() - self.seen > LOST:
                return await self.end("lost")
            if time.time() - self.start > LONGEST:
                return await self.end("long")

    def ping(self, on=False):
        """手机还在；on：声音已经通了，第一次时让总台先开口。"""
        self.seen = time.time()
        if on and not self.greeted:
            self.greeted = True
            self.start = time.time()
            self._job(self.svc.say(HELLO))

    async def say(self, text):
        self.seen = time.time()
        self._line("me", text, None, None)
        await self.svc.say(text)

    async def end(self, why="bye"):
        if self.ended:
            return
        self.ended = why
        if self._watch in self.pf.channel.events.on_publish:
            self.pf.channel.events.on_publish.remove(self._watch)
        ch = self.pf.channel
        ch._emit(self.desk, {"type": "calling", "id": self.id, "state": "ended", "why": why})
        if self.greeted and self.desk in self.pf.chats():      # 没接通的不留记录
            ch._emit(self.desk, ch.logs.append(self.desk, {"type": "call", "id": self.id, "secs": int(time.time() - self.start), "why": why,
                                                           "works": self._cards(), "lines": [[x["who"], x["text"]] for x in self.lines]}))
        try:
            await self.svc.close()
        finally:
            if self.pf.calls.get(self.desk) is self:
                self.pf.calls.pop(self.desk, None)

    def _job(self, coro):
        t = asyncio.ensure_future(coro)
        self.jobs.add(t)
        t.add_done_callback(lambda t: (self.jobs.discard(t), t.cancelled() or t.exception() and log.error("通话里出错", exc_info=t.exception())))

    # 推给手机的

    def _push(self, **kw):
        if not self.ended:
            self.pf.channel._emit(self.desk, {"type": "calling", "id": self.id, "state": "live", **kw})

    def view(self):
        """手机重新连上时取的整份。"""
        return {"id": self.id, "desk": self.desk, "secs": int(time.time() - self.start), "lines": [[x["who"], x["text"]] for x in self.lines],
                "works": self._cards(), "focus": self.focus}

    def _cards(self):
        out, chats = [], self.pf.chats()
        for r in self.pf.channel.logs.read(self.desk):
            if r.get("type") == "work" and r.get("id") in self.works:
                out.append({k: r.get(k) for k in ("id", "chat", "agent", "title", "state", "desk")} | {"title": (chats.get(r["chat"]) or {}).get("title") or r.get("title")})
        return out

    def _line(self, who, text, start, end):
        """字幕是一小段一小段来的，还可能迟到：小段都留着按开始的时间排，再把同一个人接着说的并成一句。"""
        if not text or text.strip() == HELLO:
            return
        typed = start is None                 # 打的字：单独一句，排在最后
        if typed:
            start = end = max((x["end"] for x in self.segs), default=0) + 1
        at = len(self.segs)
        while at and self.segs[at - 1]["start"] > start:
            at -= 1
        self.segs.insert(at, {"who": who, "text": text, "start": start, "end": end, "typed": typed})
        old, lines, last = self.lines, [], None
        for x in self.segs:
            if last and last["who"] == x["who"] and not last["typed"] and not x["typed"] and x["start"] - last["end"] < 4000:
                lines[-1]["text"] += x["text"]
            else:
                lines.append({"who": x["who"], "text": x["text"]})
            last = x
        self.lines = lines
        if len(lines) - len(old) in (0, 1) and lines[:-1] == old[:len(lines) - 1]:
            self._push(i=len(lines) - 1, line=[lines[-1]["who"], lines[-1]["text"]])   # 平常只有最后一句在变
        else:
            self._push(lines=[[x["who"], x["text"]] for x in lines])

    # 语音服务来的

    def _on(self, kind, e):
        if self.ended:
            return
        if kind == "text":
            self._line(e["who"], e["text"], e["start"], e["end"])
        elif kind == "gone":
            self._job(self.end("gone"))
        elif kind == "func":
            self._job(self._func(e))
        elif e["op"] not in self.ops:         # 同一次操作只办一次
            self.ops[e["op"]] = {"text": e.get("text") or "", "state": "working", "answer": "", "root": e["op"]}
            self._job({"new": self._new, "update": self._update, "get": self._get, "cancel": self._cancel}[kind](e))

    async def _func(self, e):
        if e["name"] == "progress":
            await self.svc.answer(e["id"], {"现在的情况": await self._snapshot()})
        elif e["name"] == "show":
            n = e["args"].get("n")
            it = self.items[n - 1] if isinstance(n, int) and 0 < n <= len(self.items) else None
            if it:
                self.focus = it
                self._push(focus=it)
            await self.svc.answer(e["id"], {"ok": bool(it)})
        else:
            await self.svc.answer(e["id"], {"error": "没有这个工具"})

    async def _snapshot(self):
        """在做的、等用户处理的，给接线员看的清单；序号在整通电话里不变。"""
        t = await asyncio.to_thread(lambda: board.tasks(self.pf, None, 8, board.task_pick(self.pf, None, 8)))

        def row(v, line):
            hit = next((i for i, x in enumerate(self.items) if x["chat"] == v["id"]), None)
            it = {"chat": v["id"], "title": v.get("title") or "新对话", "agent": v.get("agent"), "line": line}
            if hit is None:
                self.items.append(it)
                hit = len(self.items) - 1
            else:
                self.items[hit] = it
            who = v.get("agent_name") or "临时对话"
            return f"{hit + 1}. 「{it['title']}」（{who}）{line}"
        wait = [row(v, "等用户批准，只能在屏幕上点" if v.get("attention") == "ask" else "出错停下了" if v.get("attention") == "err" else v.get("brief") or "做完了，等用户看")
                for v in t["waiting"] if v.get("attention")][:8]
        busy = [row(v, "正在做" + (f"：{v['doing']}" if v.get("doing") else "")) for v in t["busy"][:8]]
        total = t.get("fresh_total") or len(wait)
        return (f"等用户处理的有 {total} 件" + (f"，最近的 {len(wait)} 件" if total > len(wait) else "") + "：\n" + "\n".join(wait) if wait else "没有等用户处理的事。") + \
            "\n" + (f"正在做的有 {len(t['busy'])} 件：\n" + "\n".join(busy) if busy else "现在没有在做的事。")

    # 交给总台办

    async def _ask(self, op, text, shown):
        """把一件事交给总台（排在它手头的后面），等它答完，念给用户。"""
        from .session import Task
        o = self.ops[op]
        t0 = time.time()
        ch = self.pf.channel
        ch._emit(self.desk, ch.logs.append(self.desk, {"type": "user", "id": "u-" + uuid.uuid4().hex[:10], "text": shown, "files": [], "call": self.id}))
        task = Task(text)
        o["task"] = task
        self.pf._bridge(self.desk).chat(self.desk, "p2p").submit(task)
        try:
            state, answer = await task.future
        except Exception as e:
            state, answer = "error", str(e)
        o.pop("task", None)
        for r in ch.logs.read(self.desk):     # 这一轮里派出去的
            if r.get("type") == "work" and (r.get("start") or 0) >= t0 and r["id"] not in self.works:
                self.works[r["id"]] = o["root"]
        self._push(works=self._cards())
        o.update(state="done" if state == "ok" else state, answer=answer)
        if o.get("cancelled"):
            return
        if state == "ok":
            self.told.append(answer.strip())
            await self.svc.tell(op, answer.strip() or "安排好了。")
        else:
            await self.svc.tell(op, "这件事没办成，后台停下了。" if state == "stopped" else "后台出错了，这件事没办成。", "unknown")

    def _brief(self, text, said=()):
        return ("[用户正在和你打电话。通话由语音助手接，它听完把事情转给你，你照总台的规矩安排。你的回答会直接念给用户听："
                "一两句口语，说清交给了谁、结果是什么；不用 Markdown，不写链接、路径、编号。分不清是哪一件时，不要用 ask_which，直接说出候选的名字问他。"
                "语音转的文字可能有同音错字。]\n" + text + ("\n用户的原话：" + " / ".join(said) if said else ""))

    async def _new(self, e):
        await self._ask(e["op"], self._brief(e["text"], e.get("said") or ()), e["text"])

    async def _update(self, e):
        old = self.ops.get(e["target"]) or {}
        self.ops[e["op"]]["root"] = old.get("root") or e["op"]
        before = self.ops.get(old.get("root"), old).get("text") or "刚才交代的事"
        await self._ask(e["op"], self._brief(f"用户对刚才交代的「{before}」有补充或修改：{e['text']}\n已经派出去的，接着在那个对话里说，不要另开。"), e["text"])

    async def _get(self, e):
        roots = {(self.ops.get(t) or {}).get("root") for t in e["targets"]}
        cards = [c for c in self._cards() if not roots or self.works.get(c["id"]) in roots]
        prog = self.pf.channel.progress_of
        name = {"working": "正在做", "done": "做完了", "error": "出错停下了", "stopped": "停下了", "moved": "改派了"}
        rows = [f"「{c['title']}」{name.get(c['state'], '没做完')}" +
                (f"，刚在{((prog.get(c['chat']) or {}).get('steps') or ['处理'])[-1]}" if c["state"] == "working" else "") for c in cards]
        rows += [f"「{o['text']}」还在安排" for k, o in self.ops.items() if o.get("task") and (not roots or o["root"] in roots)]
        self.ops[e["op"]]["state"] = "done"
        await self.svc.tell(e["op"], "；".join(rows) or "没有查到对应的事。")

    async def _cancel(self, e):
        """停掉还在做的。接着老对话做的也只停它手头这一轮。"""
        roots = {(self.ops.get(t) or {}).get("root") for t in e["targets"]} - {None}
        stopped, late = [], []
        for o in self.ops.values():
            if o["root"] in roots and o.get("task"):
                o["cancelled"] = True
                if await self.pf.stop_chat(self.desk):
                    stopped.append(o["text"])
        for c in self._cards():
            if self.works.get(c["id"]) in roots:
                if c["state"] == "working" and await self.pf.stop_chat(c["chat"]):
                    stopped.append(c["title"])
                else:
                    late.append(c["title"])
        self.ops[e["op"]]["state"] = "done"
        if stopped and not late:
            return await self.svc.tell(e["op"], "停下了：" + "、".join(stopped))
        await self.svc.tell(e["op"], ("停下了：" + "、".join(stopped) + "。" if stopped else "") +
                            ("已经做完、停不了的：" + "、".join(late) if late else "没有找到还在做的这件事。"), "unknown" if stopped else "rejected")

    # 总台那边来的：派出去的事做完了，总台会自己汇报一轮

    def _watch(self, ev):
        if self.ended or ev.get("chat") != self.desk:
            return
        if ev.get("type") == "work" and ev.get("id") in self.works:
            self._push(works=self._cards())
        elif ev.get("type") == "answer" and ev.get("state") in (None, "ok"):
            text = (ev.get("text") or "").strip()
            asyncio.get_running_loop().call_later(0.5, lambda: self._report(text))   # 回答刚交代的事的那几句由 _ask 念，等它先记下

    def _report(self, text):
        if self.ended or not text or text in self.told:
            return
        self.told.append(text)
        last = max((r for r in self.pf.channel.logs.read(self.desk) if r.get("type") == "work" and r["id"] in self.works and r.get("done_at")),
                   key=lambda r: r["done_at"], default=None)
        if last:
            self._job(self.svc.tell(self.works[last["id"]], text))
        else:                                 # 打电话以前交代的
            self._job(self.svc.say(f"（总台刚送来的消息，用自己的话告诉用户：{text[:1500]}）"))


# ---------- 接口 ----------

def current(pf, acct=None):
    cid = desk.find(pf, acct)
    c = pf.calls.get(cid) if cid else None
    return c if c and not c.ended else None


async def start(pf, sdp, service=None):
    if not (sdp or "").startswith("v=0") or len(sdp) > 100_000:
        raise Problem("没接通，再打一次。")
    if not service and not public()["ready"]:
        raise Problem("还没填语音服务的密钥：到网页的「设置 → 对话 → 语音通话」里填。")
    cid = await pf.helper_chat(desk.KIND)
    old = pf.calls.get(cid)
    if old:                                   # 另一台手机、或者上次没挂好的：以新的这通为准
        await old.end("moved")
    c = pf.calls[cid] = Call(pf, cid, service)
    try:
        answer = await c.connect(sdp)
    except BaseException:
        pf.calls.pop(cid, None)
        c.ended = "failed"
        await c.svc.close()
        raise
    return {"id": c.id, "desk": cid, "sdp": answer}


def _find(pf, call_id):
    c = next((c for c in pf.calls.values() if c.id == call_id), None)
    if not c or c.ended:
        raise Problem("这通电话已经挂断了。")
    return c


async def ping(pf, call_id, on=False):
    c = _find(pf, call_id)
    c.ping(on)
    return c.view()


async def say(pf, call_id, text):
    text = (text or "").strip()
    if not text or len(text) > 2000:
        raise Problem("写点内容再发（最多 2000 字）。")
    await _find(pf, call_id).say(text)
    return {"ok": True}


async def end(pf, call_id):
    try:
        await _find(pf, call_id).end()
    except Problem:
        pass                                  # 已经挂了
    return {"ok": True}
