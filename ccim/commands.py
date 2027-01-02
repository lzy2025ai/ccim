"""斜杠命令：ccim 自己处理的几个；其余原样交给 Claude（skill、/compact 都能用）。"""
import asyncio, re, time

from claude_agent_sdk import list_sessions

from . import registry, translate
from .progress import clock

MODELS = ["opus", "sonnet", "haiku", "fable"]   # 简称交给本机 claude 对应到具体版本
EFFORTS = ["low", "medium", "high", "xhigh", "max"]

HELP = """\
**直接发消息**就是在「{name}」项目里和 Claude 对话，项目里的 skill 和斜杠命令都能用。

/new　开始新对话
/resume　接上这个项目里的其他对话（包括在终端里开的）
/stop　停下正在做的事
/skip　某一步卡住了：结束这一步，接着做
/queue 内容　排在后面：手头这件做完再处理（不加的话，干活时发的消息会直接补充进去）
/diary 内容　记一笔日记，不打断手头的事
/todo 内容　加一条待办，排在第一个；说「放最后」就追加到最后
/restart　重启这个机器人（升级到新代码时用）
/status　当前状态
/usage　额度和用量：5 小时、每周还剩多少
/model 名字　换模型：opus、sonnet、haiku、fable；/model 默认 回到默认
/effort 等级　思考深度：low、medium、high、xhigh、max；/effort 默认 回到默认
/cn2en　这个对话开、关中英翻译；后面写底座名就只对它生效；/cn2en 默认 跟随设置
/help　显示这段说明

也可以发图片和文件给我。"""


LONG_NOTE = "持续工作会一直做到把事情做完，最长 24 小时，额度消耗比 max 多得多；随时可以发 /stop 停下。"
CODEX_HELP = """\
**直接发消息**就是在「{name}」项目里和 Codex 对话。它干活时再发的消息，会等手头这件做完再处理。

/new　开始新对话
/stop　停下正在做的事
/diary 内容　记一笔日记，不打断手头的事
/todo 内容　加一条待办，排在第一个；说「放最后」就追加到最后
/restart　重启这个机器人
/status　当前状态
/usage　额度还剩多少
/model 名字　换模型；/model 默认 回到默认
/effort 等级　思考深度，可选的档位跟着模型走，发 /effort 查看；/effort 默认 回到默认
/fast　开、关极速：出字约快 2 倍，额度消耗更快；/fast 默认 跟随 Codex 设置
/cn2en　这个对话开、关中英翻译；/cn2en 默认 跟随设置
/help　显示这段说明

也可以发图片和文件给我。"""


def _effort_name(e):
    return "持续工作（persistent）" if e == "persistent" else e


def _model_name(m):
    """具体型号正好是某个简称现在指向的，就显示简称；别的型号（旧版本）照原样显示。"""
    return {v: k for k, v in registry.aliases().items()}.get((m or "").split("[")[0], m)


def _ctx(c):
    """上下文占用：已用 / 上限（百分比）。"""
    return f"{_k(c['used'])} / {_k(c['max'])} token（{round(c.get('pct') or 0)}%）"


def _k(n):
    if n >= 1000000:
        return f"{n / 1000000:.1f}M".replace(".0M", "M")
    return f"{n / 1000:.1f}k".replace(".0k", "k") if n < 100000 else f"{round(n / 1000)}k"


def _setting(chat):
    """「模型 · 思考深度」，没单独设置的标明跟随 Claude Code 设置。"""
    m, e, m_set, e_set = chat.effective()
    who = registry.base_name(getattr(chat, "agent", None))
    follow = f"（跟随 {who} 设置）" if not (m_set or e_set) else ""
    speed = "　**速度**：极速" if getattr(chat, "fast_on", None) and chat.fast_on() else ""
    return f"**模型**：{_model_name(m)}　**思考深度**：{e}{speed}{follow}"


async def _quota(path, agent=None):
    from . import usage
    if agent == "codex":
        return await asyncio.to_thread(usage.codex_status)
    if agent == "dsh" or agent in registry.ACP_BASES:
        return None
    if usage.stale():                         # 缓存只在对话跑过一轮时更新，旧了先刷新
        await usage.refresh(path)
    return usage.short_status()


def _title(info):
    t = info.custom_title or info.summary or info.first_prompt or "（空对话）"
    return " ".join(t.split())[:28]


async def _resume(bridge, chat, arg, say):
    sessions = await asyncio.to_thread(list_sessions, directory=bridge.path)
    where_of = {c.get("session_id"): where for where, _, c in registry.all_chats(bridge.path)}
    sessions = [x for x in sessions if x.session_id != chat.session_id]
    if not arg:
        if not sessions:
            await say("这个项目里还没有别的对话。")
            return
        lines = ["**最近的对话**（发 /resume 编号 接上）："]
        for x in sessions[:8]:
            when = time.strftime("%m-%d %H:%M", time.localtime(x.last_modified / 1000))
            where = where_of.get(x.session_id, "终端")
            lines.append(f"`{x.session_id[:8]}`　{_title(x)}　{when} · {where}")
        await say("\n".join(lines))
        return
    hits = [x for x in sessions if x.session_id.startswith(arg.lower())]
    if not hits:
        await say(f"找不到编号以 {arg} 开头的对话，发 /resume 看看有哪些。")
    elif len(hits) > 1:
        await say(f"编号 {arg} 对应了 {len(hits)} 个对话，多写几位。")
    else:
        await chat.attach(hits[0].session_id)
        await say(f"已接上「{_title(hits[0])}」，之前的内容都在，接着说就行。原来那边的对话不受影响。")


NAMES = {"/help", "/new", "/clear", "/resume", "/restart", "/usage", "/stop", "/skip", "/跳过", "/status", "/model", "/effort", "/fast"}
FAST_ON, FAST_OFF = ("开", "on", "打开", "极速"), ("关", "off", "关闭", "标准")
TRANSLATE = {"/cn2en", "/中译英"}
NAMES |= TRANSLATE
HIS_ONLY = "只能停下你自己叫它做的。"


def ours(text):
    """是 handle 自己处理的命令（#823）：网页平台据此不在前面拼说明，免得命令不在开头、被当成普通消息交给 Agent。"""
    return (text or "").partition(" ")[0].lower() in NAMES


def is_translate(text):
    return (text or "").strip().partition(" ")[0].lower() in TRANSLATE


BASE_WORDS = {"claude code": "claude", "claudecode": "claude", "kimi code": "kimi", "deepseek harness": "dsh", "deepseek": "dsh",
              **{v.lower(): k for k, v in registry.BASE_NAMES.items()}}


def _bases_in(arg):
    """「codex、Claude Code」→ ["codex", "claude"]；有认不出的返回 None。"""
    for word in sorted(BASE_WORDS, key=len, reverse=True):
        arg = arg.replace(word, BASE_WORDS[word])
    out = [w for w in re.split(r"[\s,，、+]+", arg) if w]
    return out if all(w in registry.BASES for w in out) else None


def _translate(bridge, chat, arg):
    """/cn2en（#973）：这个对话单独开关中英翻译，优先于设置里的。群聊里发管所有成员；@ 成员发的在成员自己的对话上执行，只管它。"""
    from . import agents
    cid, saved = chat.chat_id, bridge.saved(chat.chat_id)
    pf = getattr(bridge.channel, "platform", None)
    if pf and translate.of_app(pf.chats_view(), cid):
        return "没有改：这个对话是应用开的，翻译由应用决定。"
    group = pf and saved.get("members") and not saved.get("mention_of")
    here = {getattr(chat, "agent", None) or "claude"}          # 这个对话里用到的底座
    if group:
        for a in saved["members"]:
            here.add((agents.get(a) or pf.mentions.far_agent(a) or {}).get("base") or "claude")
    word, _, rest = arg.lower().strip().partition(" ")
    names = lambda bs: "、".join(registry.base_name(b) for b in bs)
    if word in ("默认", "default"):
        val = None
    elif word in ("关", "关闭", "off"):
        val = {"on": False}
    else:
        bases = _bases_in(rest if word in ("开", "打开", "on") else arg.lower())
        if bases is None:
            return "没看懂。发 /cn2en 打开或关掉，/cn2en 默认 跟随设置；只对某个底座生效就写它的名字，比如 /cn2en codex。"
        if bases and not here & set(bases):
            return f"没有改：这个{'群里没有用' if group else '对话用的不是'} {names(bases)}" + (" 的 Agent。" if group else f"，是 {names(sorted(here))}。")
        if not arg.strip() and chat._tr_on():
            val = {"on": False}
        else:
            val = {"on": True, "bases": bases or None}
    bridge.save(cid, translate=val)
    if group:                                 # 对整个群重新设：成员以前单独设的不再算
        chats = pf.chats()
        for s in pf.mentions.member_subs(cid):
            chats[s].pop("translate", None)
        pf.store.write(chats)
    if pf:                                    # 开着的网页重新取，显示跟着变
        bridge.channel.events.publish({"type": "group", "chat": saved.get("mention_of") or cid})
    one = pf and saved.get("mention_of")      # 输入框会带着上次 @ 的成员：说清楚只管它，免得以为整个群都开了
    who = "群里" if group else f"「{bridge.name}」" if one else "这个对话"
    more = "群里其他成员不变，要对整个群生效，去掉 @ 再发。" if one else ""
    if val is None:
        return f"{who}不再单独设，跟随{'群里的' if one else ''}设置，现在是{'开' if chat._tr_on() else '关'}着的。"
    if not val["on"]:
        return f"已关掉{who}的中英翻译。{more}"
    part = f"，只对 {names(val['bases'])} 生效" if val["bases"] and (group or len(val["bases"]) > 1) else ""
    return f"已打开{who}的中英翻译{part}：你发的中文译成英文，回答译成中文。{more or '再发一次 /cn2en 关掉。'}"


def _translate_state(bridge, chat):
    own = bridge.app_translate(chat.chat_id)
    if own and own.get("on") and own.get("bases"):
        return "只对 " + "、".join(registry.base_name(b) for b in own["bases"]) + " 开着"
    return ("开" if chat._tr_on() else "关") + ("" if own else "（跟随设置）")


async def handle(bridge, chat, text, reply_to, sender=None, say=None):
    """处理了就返回 True；不认识的命令返回 False，交给 Claude。
    say：回复写到哪；群里 @ 成员发的命令（#794）把回复收回群里，不发到成员自己的对话。"""
    cmd, _, arg = text.partition(" ")
    cmd, arg = cmd.lower(), arg.strip()
    say = say or (lambda s: bridge.channel.send_text(chat.chat_id, s, reply_to))

    from . import diary
    note = diary.parse(text)
    if note is not None:                      # /diary（#363）：记进日记，不交给助手
        if sender != bridge.owner():
            await say("只有主人能记日记。")
            return True
        try:                                  # 几台电脑时写到存日记的那台（#376）
            r = await asyncio.to_thread(diary.record, note, f"{bridge.channel.label or '聊天'} · {bridge.name}")
        except ValueError as err:
            await say(str(err))
        except OSError:
            await say("日记没记上：文稿文件夹写不进去。")
        else:
            await say(f"已记下。存日记的电脑现在离线，连上后记到 {r['date']} 的日记（{r['time']}）。" if r.get("pending")
                      else f"已记到 {r['date']} 的日记（{r['time']}）。")
        return True

    pf = getattr(getattr(bridge, "channel", None), "platform", None)
    if pf and ours(cmd):                      # 网页：能用哪些看说话的人（#1186），和接口一致（people.MEMBER_POST）
        from . import people
        member = people.role(pf, chat.chat_id, sender) == "member"
        if member and cmd not in people.MEMBER_COMMANDS:
            await say("这个命令只有建群的人能用。")
            return True
        if member and cmd in ("/skip", "/跳过") and chat.turn and not people.his(chat, sender):
            await say(HIS_ONLY)
            return True
        if cmd == "/resume" and bridge.entry.get("lent"):   # 别人共享来的 Agent：那个目录里的对话不是他的
            await say("这个命令只有 Agent 的主人能用。")
            return True
        if cmd == "/stop":                    # 和点停止是同一件事
            from .platform import Problem
            try:
                await say("正在停下。" if await pf.stop_chat(chat.chat_id, sender) else "现在没有在做的事。")
            except Problem as e:
                await say(str(e))
            return True
    agent = getattr(chat, "agent", None)
    codex = agent in ("codex", "dsh") or agent in registry.ACP_BASES
    if cmd == "/resume" and codex or cmd == "/usage" and agent != "codex" and codex:
        await say(f"这个项目用的是 {registry.base_name(chat.agent)}，没有这个功能。")
        return True
    if cmd == "/help":
        await say((HELP if not codex else CODEX_HELP).format(name=bridge.name) + bridge.help_extra)
    elif cmd in ("/new", "/clear"):           # /clear：Claude Code 自己清会换会话，ccim 接不上（#663）
        await chat.reset()
        await say("已开始新对话。")
    elif cmd == "/resume":
        await _resume(bridge, chat, arg, say)
    elif cmd == "/restart":
        if sender != bridge.owner():
            await say("只有主人能重启。")
        else:
            from . import runtime
            await say("好，马上重启，大约半分钟后回来告诉你结果。新版本起不来的话，会先用稳定版顶上。")
            runtime.schedule_restart(bridge.home, delay=3, target=arg.lower() if arg.lower() in ("dev", "stable") else None)
    elif cmd == "/usage":
        from . import usage
        await say(await asyncio.to_thread(usage.codex_report) if agent == "codex" else await usage.report(bridge.path))
    elif cmd == "/stop":
        await say("正在停下。" if await chat.stop() else "现在没有在做的事。")
    elif cmd in ("/skip", "/跳过"):
        if codex:
            await say("这个项目用的是 Codex，没有这个功能，可以用 /stop 停下。")
        elif not await chat.skip():
            await say("现在没有在等结果的一步。" if chat.busy else "现在没有在做的事。")
    elif cmd == "/status":
        if chat.turn:
            n = len(chat.turn.steps)
            state = f"工作中 {clock(time.monotonic() - chat.turn.start)}" + (f"，已做 {n} 步" if n else "")
        else:
            state = "空闲"
        waiting = sum(1 for item in chat.queue._queue if isinstance(item[0], str))
        lines = [f"**项目**：{bridge.name}" + ("（Codex）" if codex else ""),
                 f"**状态**：{state}" + (f"，还有 {waiting} 条排队" if waiting else ""),
                 _setting(chat),
                 *([f"**额度**：{q}"] if (q := await _quota(bridge.path, agent)) else []),
                 *([f"**上下文**：{_ctx(c)}"] if agent != "dsh" and agent not in registry.ACP_BASES and (c := bridge.saved(chat.chat_id).get("ctx")) else []),
                 *([f"**中英翻译**：{_translate_state(bridge, chat)}"] if bridge.app_translate(chat.chat_id) or chat._tr_on() else []),
                 f"**对话**：{chat.session_id[:8] if chat.session_id else '新对话'}"]
        await say("\n".join(lines))
    elif cmd in TRANSLATE:
        await say(_translate(bridge, chat, arg))
    elif cmd in ("/model", "/effort") and arg.lower() in ("默认", "default"):
        key = "model" if cmd == "/model" else "effort"
        chat.follow(key)
        m, e, _, _ = chat.effective()
        await say(f"好，这个聊天不再单独设置，{'模型' if key == 'model' else '思考深度'}回到默认：" +
                  (_model_name(m) if key == "model" else e) + "。")
    elif cmd == "/model" and codex:
        if not arg:
            await say(f"现在用的是 {chat.effective()[0]}。要换的话发 /model 加模型名。")
        elif not re.fullmatch(r"[A-Za-z0-9._\-]+", arg):
            await say("模型名不对。")
        else:
            own = bridge.saved(chat.chat_id).get("effort")
            chat.set(model=arg)
            back = own and not bridge.saved(chat.chat_id).get("effort")
            await say(f"好，接下来用 {arg}。" + (f"这个模型没有 {_effort_name(own)}，思考深度回到默认。" if back else ""))
    elif cmd == "/model":
        if not arg:
            await say(f"现在用的是 {_model_name(chat.effective()[0])}。可选：{'、'.join(MODELS)}，或者完整的模型名。")
        elif not re.fullmatch(r"[a-z0-9.\-\[\]]+", arg.lower()):
            await say("模型名不对。可选：" + "、".join(MODELS))
        else:
            chat.set(model=arg.lower() if arg.lower() in MODELS else arg)
            await say(f"好，接下来用 {_model_name(chat.model)}。")
    elif cmd == "/effort":
        from . import models
        levels = models.codex_efforts(chat.model, bridge.path) if agent == "codex" else \
            list(models.CODEX_BASIC) if codex else EFFORTS
        if arg.lower() not in levels:
            names = [f"{x}（持续工作）" if x == "persistent" else x for x in levels]
            await say(f"现在是 {_effort_name(chat.effective()[1])}。可选：{'、'.join(names)}")
        else:
            chat.set(effort=arg.lower())
            long = chat.effort == "persistent"
            await say(f"好，思考深度改成 {_effort_name(chat.effort)}。" + (LONG_NOTE if long else ""))
    elif cmd == "/fast":                      # 极速（#1120），只有 Codex 对话能切
        a = arg.lower()
        if agent != "codex":
            await say("只有 Codex 对话能切极速。")
        elif not chat.fast_tier():
            await say(f"{chat.effective()[0]} 没有极速档。")
        elif a in ("默认", "default"):
            chat.follow("fast")
            await say(f"好，这个聊天不再单独设置，跟随 Codex 设置：{'极速' if chat.fast_on() else '标准'}。")
        elif a and a not in FAST_ON + FAST_OFF:
            await say("发 /fast 切换，/fast 开、/fast 关，/fast 默认 跟随 Codex 设置。")
        else:
            on = (a in FAST_ON) if a else not chat.fast_on()
            chat.set(fast=on)
            await say("好，接下来用极速，出字约快 2 倍，额度消耗更快。" if on else "好，接下来用标准速度。")
    else:
        return False
    return True
