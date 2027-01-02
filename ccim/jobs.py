"""主对话派出去的任务（#586、#960）：群主把事交给别的 Agent（或自己）新开的任务对话，自己的对话里只有一张卡片。

派出的一方（主对话在的电脑）：卡片（type=work，带 task）、每件一个 follow 盯着，做完 hand_back 交回主对话，卡住了也告诉它。
还没交回的记在主对话 meta 的 jobs（任务 → 任务对话、在哪台电脑、第几层），重启后 recover 接着盯。
做的一方（Agent 在的电脑，可能是同一台）：任务对话 meta 的 jobs_in（任务 → 开始时间、结果状态），begin 开始、state 查进度和结果。
两边在同一台时直接调，不在同一台时走 /api/peer/job、/api/peer/job_state。
"""
import asyncio
import json
import logging
import re
import time
import uuid

from . import agents, limits, registry

log = logging.getLogger("ccim")

CAP = "jobs"                                  # 别的电脑看这台能不能接任务（/api/state 的 caps）
POLL = 2                                      # 隔多久看一次任务有没有做完、卡住（秒）
FAR_POLL = 3
SOON = 8                                      # 卡住这么久才告诉群主：用户正看着、马上点了的不用说
GAP = 60                                      # 同一件任务两次「卡住了」至少隔这么久，免得一串批准刷屏
GRACE = 180                                   # 重启后这么久还没人接着做，才算没做完（被打断的对话是一个个唤醒的）
KEEP_IN = 10                                  # 任务对话里留最近几件的记录
HOW = {"done": "做完了", "error": "出错了", "stopped": "被停下了"}
STUCK = ("[派出去的任务卡住了，用户不一定看得到那张任务卡片，你在这里告诉他一声：哪个任务、卡在哪、要他做什么（点任务卡片进去处理）。"
         "一两句话就够；你不能替用户批准，这一轮也不用派新的、不用做别的。]\n\n")


def _problem(text):
    from .platform import Problem
    return Problem(text)


# ---------- 谁走任务 ----------

def can_dispatch(m):
    """这个对话的 Agent 能不能往外派任务：和 Agent 的私聊、它当群主的群聊；不是侧边对话、子对话、任务对话、访客的。"""
    return bool(m.get("agent")) and not any(m.get(k) for k in (
        "mention_of", "side_of", "side_at", "remote_project", "project", "dispatched_from", "account", "helper"))


def takes(pf, aid, machine=None):
    """这个 Agent 能不能接任务。machine：它在哪台电脑，不写就是本机的。"""
    a = agents.get(aid)
    if a:
        return True
    return bool(machine) and CAP in ((pf.peers.cache.get(machine) or {}).get("caps") or [])


# ---------- 派出的一方 ----------

def _title(title, text):
    return " ".join((title or text).split())[:30] or "新任务"


def previous(pf, src, cid):
    """src 派出去过的任务对话 cid：返回最近一张卡片。"""
    cid = str(cid or "").strip()
    return next((r for r in reversed(pf.channel.logs.read(src)) if r.get("type") == "work" and r.get("task") and r.get("chat") == cid), None)


def _head(pf, src, again):
    where = (pf.chat_view(src).get("title") if src in pf.chats() else None) or "另一个对话"
    back = "做完把结果写清楚（做了什么、怎么验收、要对方做什么），会自动交回那个对话"
    return f"[对话「{where}」接着交代，还是之前这件事；{back}] " if again else f"[对话「{where}」派你做这件事，新开这个对话来做；{back}] "


def _open(pf, src, card, depth):
    """记下派出去了、放卡片、开始盯。"""
    chats = pf.chats()
    if src in chats:
        chats[src]["last_active"] = registry.now()
        chats[src].setdefault("jobs", {})[card["id"]] = {k: card.get(k) for k in ("chat", "agent", "title", "machine")} | {"depth": depth}
        pf.store.write(chats)
    pf.channel._emit(src, pf.channel.logs.append(src, card))
    _spawn(pf, follow(pf, src, card, depth))


def _spawn(pf, coro):
    t = asyncio.ensure_future(coro)
    pf.background.add(t)
    t.add_done_callback(pf.background.discard)


def dispatch(pf, src, text, title=None, agent=None, depth=1, again=None):
    """派给本机的 Agent（不写就是自己）。again：接着哪个任务对话做。返回 (任务对话, 标题)。在主循环里调。"""
    sm = pf.meta(src)
    aid = agent or sm.get("agent")
    a = agents.get(aid) if aid else None
    if not sm.get("agent") or sm.get("remote_project") or sm.get("dispatched_from") or not a:
        raise _problem("这里不能新开对话去做。" if not a or not sm.get("agent") else "只能交给这台电脑上的 Agent。")
    title = _title(title, text)
    wid = "k-" + uuid.uuid4().hex[:10]
    extra = {}
    if sm.get("cwd") and aid == sm["agent"] and sm["cwd"] != agents.cwd(a):   # 在主对话的目录里看的，就在那里做
        extra["cwd"] = sm["cwd"]
    cid = begin(pf, wid, aid, title, text, _head(pf, src, again), depth, src, sm.get("agent"), again=again,
                account=sm.get("account"), parent=src if sm.get("agent") == aid else None, extra=extra)
    _open(pf, src, {"type": "work", "id": wid, "chat": cid, "agent": aid, "title": title, "state": "working", "task": True}, depth)
    return cid, title


async def dispatch_far(pf, src, text, agent, machine, title=None, depth=1, again=None):
    """派给别的电脑上的 Agent。返回 (任务对话, 标题)。"""
    from .peers import Offline
    title = _title(title, text)
    wid = "k-" + uuid.uuid4().hex[:10]
    body = {"id": wid, "agent": agent, "title": title, "text": text, "head": _head(pf, src, again), "depth": depth, "of": src,
            "of_title": pf.chat_view(src).get("title") or "群聊", "by": pf.meta(src).get("agent"), "again": again,
            "machine": pf.peers.me["id"]}
    for last in (False, True):                # 发过去了但回包丢了：再发一次，那边按任务编号认，不会开两份
        try:
            r = await _call(pf, machine, "/api/peer/job", body)
            break
        except Offline:
            if last:
                raise _problem("它所在的电脑现在连不上，过一会儿再派。")
            await asyncio.sleep(1)
    if src not in pf.chats():
        raise _problem("这个对话已经删掉了。")
    _open(pf, src, {"type": "work", "id": wid, "chat": r["chat"], "agent": agent, "title": title, "state": "working", "task": True,
                    "machine": machine}, depth)
    return r["chat"], title


async def _call(pf, machine, path, body):
    status, _, data = await asyncio.to_thread(pf.peers.forward, machine, "POST", path, json.dumps(body).encode(),
                                              {"Content-Type": "application/json"})
    try:
        r = json.loads(data or b"{}")
    except ValueError:
        r = {}
    if status != 200:
        raise _problem(r.get("error") or f"那台电脑没接（{status}）")
    return r


async def _probe(pf, card):
    """任务现在怎样；一时问不到（离线、那边出错）返回 None，下次再问，不能让盯着的这一条断掉。"""
    if not card.get("machine"):
        try:
            return state(pf, card["id"], card["chat"])
        except Exception:
            log.exception("看任务进度出错")
            return None
    from .peers import Offline
    try:
        return await _call(pf, card["machine"], "/api/peer/job_state", {"id": card["id"], "chat": card["chat"]})
    except Offline:
        return None
    except Exception as e:
        log.info("问任务进度出错：%s", e)
        return None


async def follow(pf, src, card, depth):
    """盯着一件派出去的任务，直到交回。"""
    wid = card["id"]
    pf.works.add(wid)
    now_stuck, since, told, last, was = None, 0, set(), 0, ""
    try:
        while True:
            if src not in pf.chats():
                return
            st = await _probe(pf, card)
            if st and st.get("done"):
                break
            if st:
                s = st.get("stuck") or None
                if (s or {}).get("key") != (now_stuck or {}).get("key"):
                    was = (now_stuck or {}).get("text") or was
                    now_stuck, since = s, time.monotonic()
                    card = dict(card, stuck=s and s["text"])
                    pf.channel._emit(src, pf.channel.logs.append(src, card))
                t = time.monotonic()
                if s and s["key"] not in told and t - since >= SOON and (not last or t - last >= GAP):
                    told.add(s["key"])
                    last = t
                    _tell_stuck(pf, src, card, s, depth, lambda k=s["key"]: (now_stuck or {}).get("key") == k)
            run = None if card.get("machine") else pf.job_runs.get(wid)
            if run:
                await asyncio.wait({run["wait"]}, timeout=POLL)
            else:
                await asyncio.sleep(FAR_POLL if card.get("machine") else POLL)
        now_stuck = None
        if src in pf.chats():
            _finish(pf, src, card, st, depth, was)
    finally:
        pf.works.discard(wid)


def _private(pf, src):
    """群里还有别的真人：命令这类细节不写给他们看。"""
    from . import people
    return src in people.visible_map(pf)


def _name(pf, aid):
    a = agents.get(aid)
    return a["name"] if a else pf.mentions._agent_name(aid)


def _tell_stuck(pf, src, card, s, depth, still):
    detail = s["text"] if _private(pf, src) else s.get("detail") or s["text"]
    rec = {"type": "report", "chat": card["chat"], "agent": card["agent"], "title": card["title"], "task": True, "state": "stuck",
           "work": card["id"], "stuck": s["text"], "text": "", **({"machine": card["machine"]} if card.get("machine") else {})}
    pf.hand_back(src, rec, f"【任务「{card['title']}」（{_name(pf, card['agent'])}）卡住了】{detail}", depth, still=still)


def _finish(pf, src, card, st, depth, was=""):
    """was：中间卡住过、已经过去了的，告诉群主一声，免得它还当没处理。"""
    how, files, text = st.get("state") or "error", st.get("files") or [], st.get("text") or ""
    chats = pf.chats()
    jobs = chats[src].get("jobs") or {}
    jobs.pop(card["id"], None)
    if not jobs:
        chats[src].pop("jobs", None)
    pf.store.write(chats)
    pf.channel._emit(src, pf.channel.logs.append(src, dict(card, state=how, stuck=None, done_at=time.time())))
    rec = {"type": "report", "chat": card["chat"], "agent": card["agent"], "title": card["title"], "task": True, "state": how,
           "work": card["id"], "text": text[:20000], **({"machine": card["machine"]} if card.get("machine") else {}),
           **({"files": files, "files_chat": card["chat"]} if files else {})}
    att = "".join(f"\n- {f['name']}（{f['path']}）" for f in files)
    pf.hand_back(src, rec, f"【任务「{card['title']}」（{_name(pf, card['agent'])}）{HOW.get(how, '没做完')}】那边最后的回答"
                 + ("和发出的文件" if files else "") + "：\n\n" + (text[:8000] or "（没有回答）")
                 + (f"\n\n发出的文件（已经附在这里，用户看得到）：{att}" if files else "")
                 + (f"\n\n（中间「{was}」那一步已经过去了，不用再提）" if was else "")
                 + f"\n\n（任务编号 {card['chat']}：还要它接着改、接着做这件事，用 start_work 写上 task；编号不用告诉用户）", depth)


def recover(pf):
    """重启后：还没交回的接着盯。在主循环里调。"""
    for src, m in list(pf.chats().items()):
        for wid, j in list((m.get("jobs") or {}).items()):
            card = {"type": "work", "id": wid, "chat": j.get("chat"), "agent": j.get("agent"), "title": j.get("title") or "任务",
                    "state": "working", "task": True, **({"machine": j["machine"]} if j.get("machine") else {})}
            pf.works.add(wid)
            _spawn(pf, follow(pf, src, card, int(j.get("depth") or 1)))


# ---------- 做的一方 ----------

def begin(pf, wid, aid, title, text, head, depth, of, by, again=None, account=None, parent=None, extra=None):
    """在这台电脑上开始一件任务：新开（或接着 again）任务对话，把话交给 Agent。返回任务对话。"""
    from .session import Task
    chats = pf.chats()
    if again:
        m = chats.get(again)
        if not m or m.get("agent") != aid or m.get("dispatched_from") != of:
            raise _problem("找不到之前那个任务对话，可能已经删掉了，新派一件吧。")
        cid = again
    else:
        cid = pf.new_chat(agent=aid, title=title, account=account, parent=parent)
        chats = pf.chats()
        chats[cid].update(extra or {}, dispatched_from=of, dispatched_by=by)   # 谁派的（#888）
    start = time.time()
    jobs = dict(chats[cid].get("jobs_in") or {})
    jobs[wid] = {"start": start}
    chats[cid]["jobs_in"] = dict(list(jobs.items())[-KEEP_IN:])
    chats[cid]["last_active"] = registry.now()
    chats[cid].pop("archived", None)          # 标为已完成的，又交代了就接着做
    pf.store.write(chats)
    pf.channel._emit(cid, pf.channel.logs.append(cid, {"type": "user", "id": "u-" + uuid.uuid4().hex[:10], "text": text,
                                                       "files": [], "from_chat": of, "dispatch": True}))
    task = Task(head + text)
    task.depth, task.job = depth, wid
    pf._bridge(cid).chat(cid, "p2p").submit(task)
    _watch(pf, wid, cid, task, start)
    return cid


def begin_far(pf, b):
    """别的电脑派来的（/api/peer/job）。同一个编号再来一次就回原来那个对话。"""
    wid, of, machine = str(b.get("id") or ""), str(b.get("of") or ""), str(b.get("machine") or "")
    text = str(b.get("text") or "").strip()
    if not re.fullmatch(r"k-[0-9a-f]{10}", wid) or not re.fullmatch(r"w-[\w-]+", of) or not machine or not text:
        raise _problem("任务内容不对。")
    had = next((c for c, m in pf.chats().items() if wid in (m.get("jobs_in") or {})), None)
    if had:
        return {"chat": had}
    if not takes(pf, b.get("agent")):
        raise _problem("这台电脑上没有这个 Agent。")
    again = b.get("again") or None
    if again and (pf.chats().get(again) or {}).get("dispatched_machine") != machine:
        raise _problem("找不到之前那个任务对话，可能已经删掉了，新派一件吧。")
    from .platform import taken
    taken(pf, "别的电脑派来了任务")
    head = str(b.get("head") or "") + pf._far_note(machine)
    cid = begin(pf, wid, b["agent"], _title(str(b.get("title") or ""), text), text, head, int(b.get("depth") or 1), of,
                str(b.get("by") or ""), again=again,
                extra={"dispatched_title": str(b.get("of_title") or "群聊")[:60], "dispatched_machine": machine})
    return {"chat": cid}


def _watch(pf, wid, cid, task, start):
    run = pf.job_runs[wid] = {"chat": cid, "task": task, "start": start}

    async def wait():
        try:
            how, answer = await task.future
        except Exception as e:
            how, answer = "error", str(e)
        how = {"ok": "done"}.get(how, how)
        run["text"] = answer or ""
        chats = pf.chats()
        j = ((chats.get(cid) or {}).get("jobs_in") or {}).get(wid)
        if j is not None:
            j.update(state=how, done_at=time.time())
            if how == "done":                 # 结果由群主告诉用户，任务对话不再另外提醒一次
                chats[cid]["seen_at"] = time.time()
            pf.store.write(chats)
        run["state"] = how
    run["wait"] = asyncio.ensure_future(wait())
    pf.background.add(run["wait"])
    run["wait"].add_done_callback(pf.background.discard)


def resumed(pf, cid, task):
    """任务对话被重启打断、接着做了（或者重启后等到额度刷新）：没交回的几件由这一轮接上。"""
    for wid, j in ((pf.chats().get(cid) or {}).get("jobs_in") or {}).items():
        if not j.get("state") and wid not in pf.job_runs:
            _watch(pf, wid, cid, task, j.get("start") or time.time())


def state(pf, wid, cid):
    """任务做到哪了：{done, state, text, files} 或 {done: False, stuck}。在主循环里调。"""
    m = pf.chats().get(cid)
    j = ((m or {}).get("jobs_in") or {}).get(wid)
    if not j:
        return {"done": True, "state": "lost", "text": "那个任务对话已经删掉了。" if not m else ""}
    run = pf.job_runs.get(wid)
    if not j.get("state"):
        if not run and not m.get("limit") and not m.get("busy") and time.time() - getattr(pf, "born", 0) > GRACE:
            return {"done": True, "state": "lost", "text": "ccim 重启过，这件没做完。"}
        return {"done": False, "stuck": stuck(pf, cid)}
    end = j.get("done_at") or time.time()
    rows = [r for r in pf.channel.logs.read(cid) if j["start"] <= r.get("at", 0) <= end + 5]
    last = next((r for r in reversed(rows) if r.get("type") == "answer"), {})
    files = [{"name": r["name"], "path": r["path"], "size": r.get("size")} for r in rows if r.get("type") == "file"][-10:]
    return {"done": True, "state": j["state"], "text": (run or {}).get("text") or last.get("text") or "", "files": files}


def stuck(pf, cid):
    """任务对话现在卡在哪：等批准、等授权、等额度、有一步很久没动静。{key, text（卡片上写的）, detail（告诉群主的）}，没卡住是 None。"""
    for b in list(pf.bridges.values()):
        for p in list(b.approvals.pending.values()):
            if p.chat_id == cid and not p.future.done():
                from .progress import describe_request
                return {"key": "ask:" + p.id, "text": "等你批准",
                        "detail": f"在等用户批准一个操作（10 分钟内没人处理会当作拒绝）：\n{describe_request(p.name, p.inp)[:600]}"}
    for sid, (c, fut) in list(pf.channel.secrets.items()):
        if c == cid and not fut.done():
            return {"key": "sec:" + sid, "text": "等你授权", "detail": "在等用户授权一条需要管理员权限的命令。"}
    m = pf.chats().get(cid) or {}
    if isinstance(m.get("limit"), dict) and not m.get("busy"):
        line = limits.text(m["limit"].get("until") or 0)
        return {"key": f"limit:{m['limit'].get('at')}", "text": line, "detail": f"{line}，不用用户做什么，着急的话可以换个模型或换人做。"}
    s = pf._stall(cid)
    if s:
        return {"key": f"stall:{s.get('step')}", "text": "有一步很久没动静",
                "detail": f"「{str(s.get('step'))[:80]}」这一步已经 {int((s.get('secs') or 0) // 60)} 分钟没有动静，用户可以进去看看，结束这一步或接着等。"}
    return None
