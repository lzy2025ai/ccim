"""把渠道收到的消息分给各个聊天的 Claude 会话；谁能用、群里怎么用都在这里判断。"""
import asyncio, logging, os, re, time

from . import asks, commands, drain, registry, translate
from .approval import Approvals
from .channels.base import address
from .session import Caffeinate, Chat, guest_of

QUEUE = re.compile(r"^/(queue|排队)(?=\s|$)\s*", re.I)   # /queue 内容：排到后面，不补充进正在做的这一轮（#79）

log = logging.getLogger("ccim.bridge")


def _clip(s, n):
    s = s.strip()
    return s if len(s) <= n else s[:n].rstrip() + "…"


class ProjectStore:
    """各聊天的会话记录存在哪：默认是项目自己的 state.json 的 chats。"""

    def __init__(self, path):
        self.path = path

    def read(self):
        return registry.read_state(self.path).get("chats") or {}

    def write(self, chats):
        registry.write_state(self.path, chats=chats)


class Bridge:
    def __init__(self, path, entry, store=None, home=None):
        """store：会话记录存哪（微信一个进程管好几个项目，记在微信号自己的状态里）。
        home：这个 ccim 进程登记的路径，/restart 重启的就是它；默认就是项目目录。"""
        self.path, self.entry = path, entry
        self.store = store or ProjectStore(path)
        self.home = home or path
        self.help_extra = ""                  # /help 末尾补充的说明（微信的 /项目）
        self.name = os.path.basename(path)
        self.channel = None
        self.approvals = None
        self.chats = {}
        self.background = set()               # 后台补发等任务，留着引用免得被回收
        self.caffeinate = Caffeinate()
        self.inbox = os.path.join(path, ".ccim", "inbox")
        self.reload = None                    # 飞书、微信：现读登记里的设置（Agent 改了不用重启，#387）；网页平台自己管

    def attach(self, channel):
        self.channel = channel
        self.approvals = Approvals(channel, self.name)

    def handlers(self):
        return {"on_message": self.on_message, "on_action": self.on_action, "on_bot_added": self.on_bot_added}

    # ----- 每个聊天的会话记录，存在 state.json 的 chats 里 -----

    def saved(self, chat_id):
        return self.store.read().get(chat_id, {})

    def app_translate(self, chat_id):
        """这个对话自己的翻译设置：应用开的由应用定（#971），用 /cn2en 单独设的（#973）；都不是返回 None。"""
        return translate.single((getattr(self.store, "view", None) or self.store.read)(), chat_id)

    def save(self, chat_id, **changes):
        chats = self.store.read()
        chats.setdefault(chat_id, {}).update(changes)
        self.store.write(chats)

    def chat_class(self):
        if self.entry.get("agent") == "codex":
            from .codex import CodexChat
            return CodexChat
        if self.entry.get("agent") == "dsh":
            from .dsh import DshChat
            return DshChat
        if self.entry.get("agent") in registry.ACP_BASES:
            from .acp import AcpChat
            return AcpChat
        return Chat

    def chat(self, addr, chat_type, fork_from=None):
        c = self.chats.get(addr)
        if not c:
            c = self.chats[addr] = self.chat_class()(self, addr, chat_type, fork_from)
            if chat_type == "group" and not self.saved(addr).get("name"):
                task = asyncio.create_task(self._remember_name(addr))   # 群名给 ccim show 用
                self.background.add(task)
                task.add_done_callback(self.background.discard)
        return c

    async def resume_cut(self, addr):
        """重启打断的对话（#644）：在对话里说一声，接着做原来的事。已经有人接着聊了就不动。返回唤醒了没有。"""
        from .runtime import resume_text
        from .session import Task
        c = self.chat(addr, self.saved(addr).get("type") or "p2p")
        if c.busy:
            return False
        await self.channel.send_text(getattr(self.channel, "outer", lambda a: a)(addr), "上一轮被 ccim 重启打断了，接着做。")
        c.submit(Task(resume_text(self.saved(addr))))
        return True

    async def _remember_name(self, addr):
        name = await self.channel.chat_name(addr.split("|")[0])
        if name:
            self.save(addr, name=name)

    # ----- 权限 -----

    def owner(self):
        return self.entry.get("owner_open_id")

    def allowed(self, sender_id, chat_type):
        if sender_id and sender_id == self.owner():
            return True
        return chat_type == "group" and self.entry.get("group") == "all"

    # ----- 事件 -----

    LIVE = ("model", "effort", "role", "chrome")

    def refresh(self):
        """Agent 改了设置（#387）：按网页上选的，已开的对话下一条消息起换上新的，或者留着原来的。
        上次见到的设置记在状态的 seen 里，进程重启后也知道改之前是什么。"""
        if not self.reload:
            return
        fresh = self.reload() or {}
        cur = {k: fresh.get(k) or None for k in self.LIVE}
        self.entry.update(cur)
        state = registry.read_state(self.home)
        seen_all = state.get("seen") or {}
        seen = seen_all.get(self.path)
        if seen == cur:
            return
        if seen is not None:
            keys = [k for k in ("model", "effort") if seen.get(k) != cur[k]]
            if keys and fresh.get("settings_apply") == "new":
                chats = self.store.read()
                sid = self.chat_class().SID_KEY
                for m in chats.values():
                    if isinstance(m, dict) and m.get(sid):
                        keep = {**{k: seen.get(k) for k in keys if not m.get(k)}, **(m.get("keep") or {})}
                        if keep:
                            m["keep"] = keep
                self.store.write(chats)
            for c in self.chats.values():
                c.refollow(keys)
                if any(seen.get(k) != cur[k] for k in ("role", "chrome")):
                    c.reconnect = True
        seen_all[self.path] = cur
        registry.write_state(self.home, seen=seen_all)

    # ----- 重启前的等待和交接（#1170） -----

    def unsettled(self, keeps=True):
        """现在重启会打断的对话，给 drain.Gate：[{chat, title, base, from, since}]。"""
        out = []
        for cid, c in list(self.chats.items()):
            busy = c.unsettled(keeps)
            if busy:
                m = self.saved(cid)
                out.append({"chat": cid, "title": m.get("title") or m.get("name") or m.get("asked") or "", "from": "chat", **c.wait_row(busy, m)})
        return out

    def take_held(self, skip=(), only=None, live=None):
        """交接时收下的消息接着处理：重启好了，或者没停成（live，见 drain.restore）。"""
        for cid, m in list(self.store.read().items()):
            if isinstance(m, dict) and m.get("handover") and cid not in skip and only in (None, cid):
                drain.restore(self, cid, self.chat(cid, m.get("type") or "p2p"), live)

    async def on_message(self, inc):
        with drain.mail(self.home):
            return await self._on_message(inc)

    async def _on_message(self, inc):
        text = (inc.text or "").strip()
        try:
            self.refresh()
        except Exception:
            log.exception("读 Agent 设置失败")
        if self.entry.get("claim_code") and inc.chat_type == "p2p":
            if text == self.entry["claim_code"]:
                self.entry = registry.update(self.path, owner_open_id=inc.sender_id, claim_code=None)
                log.info("主人已认领：%s", inc.sender_id)
                await self.channel.send_text(inc.chat_id, "好了，以后我只听你的。直接发消息就能开始。")
            return
        if not self.allowed(inc.sender_id, inc.chat_type):
            log.info("忽略 %s 在 %s 的消息（不是主人）", inc.sender_id, inc.chat_type)
            return
        if inc.chat_type == "group" and not inc.mentioned_bot:
            return
        # 话题里的消息：回复都进话题；话题第一次开口时从主对话分一个分支出来，记得之前聊过什么
        addr = address(inc.chat_id, inc.thread_id)
        reply_to = inc.message_id if inc.chat_type == "group" or inc.thread_id or inc.reply_in_group else None
        sid_key = self.chat_class().SID_KEY        # Claude Code 和 Codex 的会话编号分开记
        new_topic = bool(inc.thread_id) and addr not in self.chats and not self.saved(addr).get(sid_key)
        main = self.chats.get(inc.chat_id)
        fork_from = (main.session_id if main else self.saved(inc.chat_id).get(sid_key)) if new_topic else None
        chat = self.chat(addr, inc.chat_type, fork_from)

        paths = []
        for kind, key, fname in inc.files:
            if not key:
                continue
            try:
                os.makedirs(self.inbox, exist_ok=True)
                ignore = os.path.join(self.inbox, "..", ".gitignore")
                if not os.path.exists(ignore):
                    with open(ignore, "w") as f:
                        f.write("*\n")
                paths.append(await self.channel.download(inc.message_id, kind, key, fname, self.inbox))
            except Exception as e:
                log.warning("下载文件失败", exc_info=True)
                await self.channel.send_text(addr, f"文件没收到：{e}", reply_to)
        queued, m = inc.queue, QUEUE.match(text)
        if m:
            queued, text = True, text[m.end():]
        if queued and not text and not paths:
            await self.channel.send_text(addr, "在 /queue 后面写上要排队的内容，比如：/queue 做完再跑一遍测试", reply_to)
            return
        if not text and not paths:
            if inc.kind not in ("text", "post", "image", "file", "media", "audio"):
                await self.channel.send_text(addr, "这类消息我还看不了，请发文字、图片或文件。", reply_to)
            return
        log.info("← [%s%s] %s%s", "私聊" if inc.chat_type == "p2p" else "群聊", "·话题" if inc.thread_id else "", text[:80],
                 f"（附件 {len(paths)} 个）" if paths else "")

        if text and not paths and self.approvals.has_pending(addr):
            if await self.approvals.answer_by_text(addr, text):
                return
        if text.startswith("/") and not queued:
            from . import space
            if space.TODO_CMD.match(text):     # /todo 内容（#746）：直接加到这台电脑的待办，不交给 Agent
                if inc.chat_type != "p2p" or inc.sender_id != self.owner():
                    await self.channel.send_text(addr, "只有主人在私聊里能加待办。", reply_to)
                    return
                try:
                    r = space.todo_cmd(None, text)
                except space.Problem as e:
                    await self.channel.send_text(addr, f"{e}比如：/todo 周五前给客户发报价", reply_to)
                    return
                await self.channel.send_text(addr, f"已加到待办，{'排在第一个' if r['first'] else '排在最后'}：{r['item']['text']}", reply_to)
                return
        if text.startswith("/") and not paths and not queued:
            if await commands.handle(self, chat, text, reply_to, inc.sender_id):
                return
        prompt = text
        if new_topic and inc.root_id and inc.root_id != inc.message_id:
            root = await self.channel.get_text(inc.root_id)
            if root:
                prompt = f"（用户针对下面这条消息开了一个话题，接下来在话题里讨论它）\n「{root[:800]}」\n\n{prompt}"
        if paths:
            prompt += ("\n\n" if prompt else "") + "用户发来了文件，已保存到：\n" + "\n".join(paths)
        if inc.speaker is not None:             # 多人群聊（#419）：这句按说话的人的权限跑
            from .session import Speaker
            prompt = Speaker(prompt, inc.speaker.get("fence"))
        if inc.speaker is None or inc.raw:
            prompt = translate.said(prompt, text if inc.raw is None else inc.raw, inc.message_id, guest_of(self),   # 中英翻译（#966）
                                    getattr(chat, "agent", None), self.app_translate(addr))
        if chat.busy and not queued:
            await self._ask_followup(chat, addr, prompt, text, reply_to, inc)
            return
        ahead = chat.submit(prompt, reply_to, inc.message_id, **({"came": inc.came} if inc.came else {}))
        if ahead > 0:
            await self.channel.send_text(addr, f"收到，前面还有 {ahead} 条在处理，轮到它再开始。", reply_to)

    # ----- 任务进行中又来了一条：和 Claude Code 一样，直接补充给正在做的任务；想打断就先发 /stop -----

    async def _ask_followup(self, chat, addr, prompt, text, reply_to, inc):
        t = chat.turn
        if not await chat.inject(prompt, reply_to):
            ahead = chat.submit(prompt, reply_to, inc.message_id)  # 前面的刚好做完，或者助手不接受中途补充：照常排队
            if ahead > 0:
                await self.channel.send_text(addr, "收到，手头这件做完就处理这条。", reply_to)
            return
        react = asyncio.create_task(self.channel.add_reaction(inc.message_id))   # 表示收到了，这一轮做完去掉
        t.on_end.append(lambda: self._bg(chat._unreact(react)))

    def _bg(self, coro):
        task = asyncio.create_task(coro)
        self.background.add(task)
        task.add_done_callback(self.background.discard)
        return task

    async def on_action(self, act):
        v = act.value or {}
        if v.get("ccim") == "followup":           # 旧版本发出的「立即发送」卡片
            return None, "这条已经处理过了"
        if v.get("ccim") != "approve":
            return None, None
        if act.operator_id != self.owner():
            return None, "只有机器人的主人能批准"
        card = self.approvals.resolve(v.get("id"), v.get("choice"))
        return (card, None) if card else (None, "这个请求已经处理过了")

    async def on_bot_added(self, chat_id):
        log.info("被拉进群 %s", chat_id)
        chat = self.chats.pop(chat_id, None)
        if chat:
            await chat.reset()
        self.save(chat_id, session_id=None)
        tip = "@我 就能让我干活。" if self.entry.get("group") == "all" else "我只响应主人的 @。"
        await self.channel.send_text(chat_id, f"我是「{self.name}」项目的 Claude。{tip}发 /help 看看能做什么。")

    async def handoff(self, req):
        """把主人的私聊接到 Claude Code 里正在进行的那个对话上（分支），并主动发消息给主人。"""
        owner = self.owner()
        if not owner:
            return {"ok": False, "error": "机器人还没认主人"}
        title = req.get("title") or "桌面端的对话"
        lines = [f"已接上「{title}」，直接在这里接着说。"]
        if req.get("last_reply"):
            lines.append("\n**刚才说到**：\n" + _clip(req["last_reply"], 600))
        text = "\n".join(lines)
        chats = self.store.read()
        p2p = sorted((k for k, c in chats.items() if c.get("type") == "p2p" and "|" not in k),
                     key=lambda k: chats[k].get("last_active", ""), reverse=True)
        if p2p:
            chat_id = p2p[0]
        elif req.get("silent"):               # 微信刚扫码：私聊就是和主人的，消息留到用户开口后再发
            chat_id = owner
        else:                                 # 还没私聊过：先主动发一条，顺便拿到私聊的 chat_id
            chat_id = await self.channel.send_to_user(owner, text)
            text = None
        chat = self.chat(chat_id, "p2p")
        await chat.attach(req["session_id"], req.get("at"), bool(req.get("link")))
        changes = {k: req[k] for k in ("model", "effort") if req.get(k)}
        if changes:
            chat.set(**changes)
        # 记下从哪个对话、什么时候转过来的，ccim handback 接回去时用
        self.save(chat_id, type="p2p", last_active=registry.now(), handoff_from=req["session_id"],
                  handoff_time=time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()))
        if req.get("silent"):
            return {"ok": True, "text": text}
        if text:
            await self.channel.send_text(chat_id, text)
        log.info("已把对话 %s 转到%s私聊", req["session_id"][:8], self.channel.label)
        return {"ok": True}

    # ----- agent 派的任务（ccim ask） -----

    def ask(self, req, target=None):
        """收下一个任务：在对应的聊天里发出来、排进队列，做完写结果。马上返回，不等做完。
        target：(对话地址, 类型)，不写就按请求里的 to 找。"""
        return self._bg(self._ask(req, target))

    async def _ask(self, req, target):
        tid = req["id"]
        try:
            addr, chat_type = target or await self._ask_target(req.get("to"))
            await self.run_task(addr, chat_type, req)
        except Exception as e:
            log.warning("任务 %s 没接下：%s", tid, e)
            asks.mark(self.home, tid, state="error", error=str(e))

    async def _ask_target(self, to):
        """--to 指的是哪个对话：不写就是主人的私聊；也可以写群名、对话编号（ccim show 里的）。"""
        chats = self.store.read()
        if not to or to in ("私聊", "p2p"):
            p2p = sorted((k for k, c in chats.items() if c.get("type") == "p2p" and "|" not in k),
                         key=lambda k: chats[k].get("last_active", ""), reverse=True)
            if p2p:
                return p2p[0], "p2p"
            if not self.owner():
                raise ValueError("机器人还没认主人")
            return None, "p2p"                # 还没私聊过：发任务时顺便开启私聊
        hits = [k for k, c in chats.items() if c.get("name") == to or k == to] or \
               [k for k, c in chats.items() if len(to) >= 4 and any((c.get(x) or "").startswith(to)
                                                                    for x in ("session_id", "codex_session_id"))]
        if len(hits) != 1:
            names = "、".join(c.get("name") or k for k, c in chats.items() if c.get("type") == "group") or "没有"
            raise ValueError(("有好几个对话都对得上" if hits else f"找不到「{to}」这个对话") + f"。群聊：{names}")
        return hits[0], chats[hits[0]].get("type") or "p2p"

    async def run_task(self, addr, chat_type, req):
        from .session import Task
        who = req.get("from") or "Agent"
        task = Task(f"[{who} 派的任务] {req['task']}")
        if addr:                              # 聊天里的人也看得到派了什么
            await self.channel.send_text(addr, _clip(task, 1500))
        else:
            addr = await self.channel.send_to_user(self.owner(), _clip(task, 1500))
        chat = self.chat(addr, chat_type)
        ahead = chat.submit(task)
        asks.mark(self.home, req["id"], state="queued", chat=addr, ahead=ahead)
        log.info("← [%s 派的任务] %s", who, req["task"][:80])
        state, answer = await task.future
        asks.done(self.home, req["id"], state, answer)

    async def shutdown(self):
        for c in list(self.chats.values()):
            if getattr(c, "left_to_keeper", False):   # 留给托管进程了，新的平台来接（#1151）
                continue
            await c.stop(quitting=True)
            if getattr(c, "link", None):
                c.link.end()
            if c.worker:
                c.worker.cancel()
        await asyncio.sleep(0.2)
