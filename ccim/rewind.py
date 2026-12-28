"""退回时群成员的那一半（#630）：成员在群里各有自己的会话，撤掉一条消息，后面答过话的成员也要退到之前的位置。

群里每个子会话的一轮就是一条 mention。退回到第 i 条时，从那以后的轮次撤掉：之前还答过的，接到最后答完那轮的位置
（mention 的 node）；没有的重新开始。Codex 等底座不能接到中间，之前答过的退不了；在别的电脑上的也退不了，留着给确认框说明。
"""
import os

from . import groups, multichat


def turns(rows):
    """各子会话在群里的每一轮：{子会话: [(位置, 记录)]}。干活时又补充进去的（#304），位置按最后一句补充算：
    退回到那句补充，这一轮也要撤。斜杠命令的回复没经过它的会话，不算（没记用时的就是）。"""
    asks = {r["id"]: j for j, r in enumerate(rows) if r.get("type") == "user" and r.get("id")}
    slash = {x for x, j in asks.items() if (rows[j].get("text") or "").startswith("/")}
    out = {}
    for j, r in enumerate(rows):
        if r.get("type") != "mention" or not r.get("chat") or r.get("msg") in slash and r.get("state") == "done" and "elapsed" not in r:
            continue
        out.setdefault(r["chat"], []).append((max([j] + [asks.get(x, -1) for x in r.get("joined") or []]), r))
    return out


def _node(pf, sub, r):
    """这一轮的回答在它自己会话里的位置：老记录没有 node，去它的子对话里按时间找。"""
    return r.get("node") or next((a["fork"] for a in reversed(pf.channel.logs.read(sub)) if a.get("type") == "answer" and a.get("fork")
                                  and r["at"] <= a.get("at", 0) <= (r.get("done_at") or 0)), None) or {}


def plans(pf, rows, i, all_turns=None, chats=None, bases=None):
    """退回到第 i 条，哪些子会话要动。sid / at 是接到哪（都没有就重新开始），stuck 是退不了。
    all_turns、chats、bases：一次给整个对话的每条都算时共用，不用每条重来。"""
    chats = pf.chats_view() if chats is None else chats
    bases = {} if bases is None else bases
    out = []
    for sub, ts in (turns(rows) if all_turns is None else all_turns).items():
        cut = [r for p, r in ts if p >= i]
        if not cut:
            continue
        kept = [r for p, r in ts if p < i]
        p = {"sub": sub, "agent": cut[0].get("agent"), "row": cut[0], "cut": cut, "kept": kept, "last": None,
             "sid": None, "at": None, "stuck": False}
        m = chats.get(sub)
        if m and sub not in bases:
            bases[sub] = pf._effective(m)["base"]
        if cut[0].get("machine"):
            p["stuck"] = True
        elif not m:                           # 子对话已经删了：没有会话要退
            continue
        elif kept and bases[sub] != "claude":
            p["stuck"] = True
        else:
            # 没答完的轮次没有能接的位置，接到更早那份；中间没答完的问题，下次 @ 它时按「看到哪」补给它
            p["last"] = next((r for r in reversed(kept) if r.get("state") == "done"), None)
            if p["last"]:
                n = _node(pf, sub, p["last"])
                p.update(sid=n.get("sid"), at=n.get("at"), stuck=not n.get("at"))
        out.append(p)
    return out


def names(pf, m, ps):
    """退不了的成员叫什么：确认框里说明。"""
    return list(dict.fromkeys(pf.mentions._reply_name(m, p["row"]) for p in ps if p["stuck"]))


def busy(pf, cid):
    """群里还有人在答、排着队或在等额度。"""
    ms = pf.mentions
    return any(ms.where[r][0] == cid for r in ms.running if r in ms.where)


def _cut_log(pf, p):
    """子对话的记录分成留下的和撤掉的。排队的那句在前一轮答完之前就记下了，所以用户的话按排上队的时间分，其余按前一轮答完的时间分。"""
    start = p["cut"][0]["at"]
    end = max([r.get("done_at") or r["at"] for r in p["kept"]] or [start])
    keep, cut = [], []
    for r in pf.channel.logs.read(p["sub"]):
        (keep if r.get("at", 0) < start or r.get("type") != "user" and r.get("at", 0) <= end else cut).append(r)
    return keep, cut


def step(pf, p):
    """恢复文件用的：从哪条消息之前恢复、改过哪些文件。临时 Agent 不改原文件，不用管。"""
    rows = [] if p["row"].get("multi") else _cut_log(pf, p)[1]
    return {"chat": p["sub"], "files_at": next((r["prompt"] for r in rows if r.get("type") == "answer" and r.get("prompt")), None),
            "since": p["cut"][0]["at"], "touched": touched(rows)}


def touched(rows):
    """这些回答改过的文件，各自最早是什么时候改的。"""
    out = {}
    for r in rows:
        for f in r.get("changed") or [] if r.get("type") == "answer" else []:
            out.setdefault(os.path.realpath(f["path"]), r.get("at") or 0)
    return out


async def restore(pf, steps):
    """几个会话改过的文件都恢复。各自的快照只认自己那几轮，所以从后往前恢复；同一个文件几个人都改过的，
    以最早动它的那个恢复出来的为准。"""
    first, seen, keep = {}, set(), {}
    for s in steps:
        for f, at in s["touched"].items():
            if f in first:
                seen.add(f)
            if f not in first or at < first[f][0]:
                first[f] = (at, s["chat"])
    for s in sorted(steps, key=lambda s: s["since"], reverse=True):
        await pf._bridge(s["chat"]).chat(s["chat"], "p2p").rewind(s["files_at"], None, None, only_files=True)
        for f in seen:
            if first[f][1] == s["chat"]:
                keep[f] = _bytes(f)
    for f, data in keep.items():
        if data == _bytes(f):
            continue
        if data is None:
            os.remove(f)
        else:
            os.makedirs(os.path.dirname(f), exist_ok=True)
            with open(f, "wb") as fh:
                fh.write(data)


def _bytes(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


async def sessions(pf, ps):
    """各成员的会话退到该接的位置，它们自己的记录跟着截断。"""
    for p in ps:
        if p["stuck"]:
            continue
        sub, m = p["sub"], pf.chats().get(p["sub"]) or {}
        left = {m.get("session_id"), m.get("codex_session_id")} | {(r.get("node") or {}).get("sid") for r in p["cut"]}
        keep, _ = _cut_log(pf, p)
        await pf._bridge(sub).chat(sub, "p2p").rewind(None, p["sid"], p["at"])
        pf.channel.logs.replace(sub, keep)
        pf.channel.progress_of.pop(sub, None)
        pf._leave_sids(sub, left)


def forget(pf, cid, rows, ps):
    """「看到哪了」也退回去：撤掉的那几轮带给它的群聊内容、群聊说明，下次 @ 它时重新带上。"""
    chats = pf.chats()
    g = chats.get(cid)
    if not g:
        return
    for p in ps:
        sub, aid, last = p["sub"], p["agent"], p["last"]
        if p["stuck"] or sub not in chats:
            continue
        upto = 0
        if last:
            seen = p["kept"][:next(k for k, r in enumerate(p["kept"]) if r is last) + 1]
            upto = max([q.get("at") or 0 for r in seen for q in multichat._asked(rows, r)] or [0])
        chats[sub]["seen_upto"] = upto
        if p["row"].get("multi"):
            if not last:                      # 原回答还没追问过的那种：第一次追问时要把原来的问答补给它
                q = next((r.get("msg") for r in rows if (r.get("original") or {}).get("chat") == sub), None)
                if q:
                    chats[sub]["seed_question"] = q
            continue
        for k in ("ctx_upto", "main_upto"):
            if isinstance(g.get(k), dict) and aid in g[k]:
                g[k][aid] = min(g[k][aid], upto)
        (g.get("member_ctx") or {}).pop(aid, None)
        if (g.get("note_seen") or {}).get(aid, 0) > (last["at"] if last else 0):
            g["note_seen"].pop(aid)
        if last:
            continue
        work = g.get("work_members") or {}
        if work.get(aid) == sub:              # 撤掉的那句才给它开的副本：接着用之前的会话，副本留着
            work.pop(aid)
            old = next((r["chat"] for r in reversed(rows) if multichat._of_member(r, aid) and r.get("chat") != sub
                        and (chats.get(r.get("chat")) or {}).get("mention_of") == cid), None)
            if old and old != pf.mentions.sub(cid, aid):
                work[aid] = old
        if any(multichat._of_member(r, aid) and r.get("state") == "done" and (chats.get(r.get("chat")) or {}).get("mention_of") != cid
               for r in rows):                # 分叉过来的群，之前的问答是写成文字给它的：下次重新给
            g.setdefault("member_fork", {})[aid] = "text"
    pf.store.write(chats)


# ---------- 群主 ----------

def _to_host(r):
    """直接跟群主（没有群聊时就是这个对话的助手）说的话。"""
    return r.get("type") == "user" and not any(r.get(k) for k in ("by", "sched", "dispatch", "feed_run", "quiet")) and (
        r.get("call") or not (r.get("to") or r.get("multi")))


def host_in(rows):
    """这几条里有没有群主参与的：问它的，或者它答的（自己汇报的也算）。"""
    return any(r.get("type") == "answer" and not r.get("run_chat")
               or r.get("type") == "user" and (r.get("call") or not (r.get("to") or r.get("multi"))) for r in rows)


def host_forget(pf, cid, rows, anchor):
    """群主的会话接到 anchor 这份回答（None 是重新开始）之后：看过成员回答到哪、群聊说明退回去；
    anchor 之后还有没答完的问题的，会话里没有，记下来下次说话时补给它。rows 是留下的记录。"""
    from . import commands
    chats = pf.chats()
    m = chats.get(cid)
    if not m:
        return
    k = next((j for j, r in enumerate(rows) if r is anchor), -1)
    upto = max([r.get("at") or 0 for r in rows[:k + 1] if _to_host(r)] or [0])
    when = (anchor or {}).get("at") or 0
    if m.get("mention_seen", 0) > when:
        m["mention_seen"] = upto
    if (m.get("note_seen") or {}).get(groups.MAIN, 0) > when:
        m["note_seen"].pop(groups.MAIN)
    late = {r.get("reply_to") for r in rows[k + 1:] if r.get("type") == "answer"} - {None}
    lost = [pf.mentions.public_question(r) for j, r in enumerate(rows)
            if _to_host(r) and (j > k or r.get("id") in late) and not commands.ours(r.get("text") or "")]
    lost = "\n\n".join(x for x in lost if x)
    if lost:
        m["rewind_lost"] = lost
    else:
        m.pop("rewind_lost", None)
    pf.store.write(chats)


def lost_note(pf, cid):
    """退回之后第一次说话时带上，只带一次。"""
    from .mentions import CONTEXT_LIMIT
    chats = pf.chats()
    lost = (chats.get(cid) or {}).pop("rewind_lost", None)
    if not lost:
        return ""
    pf.store.write(chats)
    return f"（平台自动附上的：用户之前还跟你说过下面这些，当时没有答完，你的记忆里没有；可能已经做了一部分。）\n{lost[-CONTEXT_LIMIT:]}\n\n——\n\n"
