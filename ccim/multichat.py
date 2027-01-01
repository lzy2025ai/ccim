"""临时对话：同一条消息独立问多个模型或 Agent，用各自的子会话追问。"""
import asyncio
import os
import re
import uuid

from . import agents, registry, share

MAX_TARGETS = 6


def _target(raw):
    if not isinstance(raw, dict):
        raise ValueError("请重新选择回答者。")
    aid = raw.get("agent")
    if aid:
        a = agents.get(aid) if isinstance(aid, str) else None
        if not a or a.get("account"):
            raise ValueError("请选当前电脑上可用的 Agent。")
        return {"agent": aid, "name": a["name"], "base": a.get("base") or "claude", "model": a.get("model")}
    base, model = raw.get("base"), raw.get("model") or ""
    if base not in registry.BASES or not isinstance(model, str) or (model and not re.fullmatch(r"[\w.\[\]-]{1,128}", model)):
        raise ValueError("请重新选择底座和模型。")
    from .web import EFFORTS
    from . import models
    effort = raw.get("effort") or None
    ok = models.codex_effort_ok(effort, model, long=False) if base == "codex" else effort in {"claude": EFFORTS}.get(base, ())
    if effort and not ok:
        raise ValueError("该底座不支持这个思考等级。")
    return {"base": base, "model": model or None, **({"effort": effort} if effort else {})}


def _key(t):
    return t.get("agent") or (t["base"], t.get("model"), t.get("effort"))


def _question(rows, mid):
    q = next((r for r in rows if r.get("type") == "user" and r.get("id") == mid), None)
    if not q or any(q.get(k) for k in ("by", "from_chat", "sched", "dispatch", "to", "quiet")):
        raise ValueError("请在自己的问题上点「再问其他模型」。")
    return q


def _original_answer(rows, q):
    for r in rows[rows.index(q) + 1:]:
        if r["type"] == "user" and not (r.get("by") or r.get("to") or r.get("multi")):
            break
        if r["type"] == "answer" and not r.get("run_chat"):
            return r


def _copied(rows, sub):
    """分叉时带过来的回答（#855）：它在这里没有自己的会话，把带过来的问答写给它。这里没有它的回答就返回空。"""
    out = []
    for r in rows:
        if r.get("type") == "mention" and r.get("chat") == sub and r.get("text"):
            q = next((x for x in rows if x.get("type") == "user" and x.get("id") == r.get("msg")), {})
            out.append(f"你此前收到的问题：{q.get('text') or ''}{_files_note(q.get('files') or [])}\n你此前的回答：{r['text']}\n")
    return "".join(out) + "本次追问：\n" if out else ""


def round_rows(rows, row):
    """从临时 Agent、群成员的回答 row 分叉时带哪些记录（下标）：到它答的那一问为止，这一问别人的回答也带，后来问的不带。
    「再问其他模型」和答得晚的记录排在后来的问题后面，所以按问题归，不按先后。"""
    asks = [i for i, r in enumerate(rows) if r.get("type") == "user"]
    ids = {row.get("msg"), *(row.get("joined") or [])}   # 群成员干活时又补充进来的（#304），答的是最后那句
    at = max((i for i in asks if rows[i].get("id") in ids), default=None)
    if at is None and row.get("multi"):
        return []
    if at is None:                            # 群成员自己开的一轮（派出去的活做完来汇报）：前面没有问题，按位置算
        at = max((i for i in asks if i < rows.index(row)), default=-1)
    end = next((i for i in asks if i > at), len(rows))
    asked = {rows[i].get("id") for i in asks if i <= at}
    keep = set(range(end))
    for i in range(end, len(rows)):
        r = rows[i]
        if r.get("type") == "mention" and r.get("msg") in asked or r.get("type") == "answer" and r.get("reply_to") in asked:
            keep.add(i)
    last = {}                                 # 每个子会话最近一条 @ 带不带：它发的文件跟着走
    for i, r in enumerate(rows):
        if r.get("type") == "mention":
            last[r.get("chat")] = i in keep
        elif r.get("type") == "file" and last.get(r.get("sub")):
            keep.add(i)
    return sorted(keep)


def fork_subs(pf, chats, new, rows, kept):
    """分叉出来的对话里，带过来的临时 Agent 各另开一个子会话，接着它自己到那一问的会话（#855）。写进 chats，返回 {原来的: 新的}。"""
    out, inside = {}, set(kept)
    for i in kept:
        r = rows[i]
        if r.get("type") != "mention" or not r.get("multi"):
            continue
        for sub in filter(None, (r.get("chat"), (r.get("original") or {}).get("chat"))):
            old = chats.get(sub)
            if sub in out or not old or not old.get("multi"):
                continue
            rec = {k: old[k] for k in ("type", "multi", "agent", "temp", "cwd", "title", "title_set", "model", "effort") if k in old}
            rec.update(mention_of=new, created=registry.now(), last_active=registry.now())
            if rec.get("temp") and not rec["temp"].get("dir"):   # 会话记录按目录存
                rec["temp"] = dict(rec["temp"], scratch=rec["temp"].get("scratch") or sub)
            mine = [j for j, x in enumerate(rows) if x.get("type") == "mention" and x.get("chat") == sub]
            done = [j for j in mine if j in inside and rows[j].get("state") == "done"]
            if done:
                _resume(pf, rec, old, sub, rows, rows[done[-1]], whole=done[-1] == mine[-1])
            elif sub == (r.get("original") or {}).get("chat"):
                rec["seed_question"] = r.get("msg")   # 原回答还没追问过：和原来那边一样，第一次追问时补上
            out[sub] = f"m-{new}-multi-{uuid.uuid4().hex[:12]}"
            chats[out[sub]] = rec
    return out


def _of_member(r, aid=None):
    return r.get("type") == "mention" and not r.get("multi") and r.get("agent") and aid in (None, r["agent"])


def _asked(rows, r):
    ids = {r.get("msg"), *(r.get("joined") or [])}
    return [q for q in rows if q.get("type") == "user" and q.get("id") in ids]


def fork_members(pf, chats, new, rows, kept):
    """分叉出来的群里，带过来的群成员各接着自己到那一问的会话（#855 第六轮）。写进 chats，返回 {原来的子会话: 新的}。
    接不过去的（在别的电脑上、底座不能从中间分、在自己的副本里干活）不建子会话，第一次 @ 它时把它之前的问答写给它。
    各成员怎么接记在新群的 member_fork，第一次 @ 时用掉（member_first）。"""
    out, how, inside = {}, {}, set(kept)
    g = chats[new]
    for aid in dict.fromkeys(rows[i]["agent"] for i in kept if _of_member(rows[i])):
        mine = [j for j, r in enumerate(rows) if _of_member(r, aid)]
        done = [j for j in mine if j in inside and rows[j].get("state") == "done" and rows[j].get("text")]
        if not done or aid == g.get("agent"):
            continue
        how[aid] = "text"
        last = rows[done[-1]]
        src = last.get("chat")
        old = chats.get(src)
        if last.get("machine") or not old or not agents.get(aid) or old.get("work_root"):
            continue
        rec = {k: old[k] for k in ("agent", "cwd", "title", "title_set", "model", "effort") if k in old}
        rec.update(type="p2p", mention_of=new, created=registry.now(), last_active=registry.now())
        _resume(pf, rec, old, src, rows, last, whole=done[-1] == mine[-1])
        if rec.get("seed_copied"):
            continue
        rec["seen_upto"] = max([q.get("at") or 0 for j in done for q in _asked(rows, rows[j])] or [0])
        how[aid] = "session"
        out[src] = pf.mentions.sub(new, aid)
        chats[out[src]] = rec
        logs = pf.channel.logs                # 它自己的记录也带过去：单独聊时看得到，再分叉时找得到位置
        for r in logs.read(src):
            if r.get("type") in ("user", "answer", "file", "chatlog", "appcard", "note") and (r.get("at") or 0) <= (last.get("done_at") or last["at"]):
                logs.append(out[src], dict(r, from_chat=new) if r.get("from_chat") else r)
    if how:
        g["member_fork"] = how
    return out


def member_first(pf, cid, aid, rows, fresh=False):
    """分叉出来的群里第一次 @ 这个成员：返回放在消息前面的说明，会话接不过来的把它之前的问答写上。不是第一次返回空。
    fresh：这次给它另开了副本，用不上带过来的会话。"""
    from .mentions import CONTEXT_LIMIT
    from .platform import FORK_NOTE
    m = pf.chats_view().get(cid) or {}
    how = (m.get("member_fork") or {}).get(aid)
    if not how:
        return ""
    sub = pf.mentions.sub(cid, aid)
    chats = pf.chats()
    src = chats[sub].pop("fork_whole", None) if sub in chats else None
    if src:
        if not _whole_ok(pf, src):
            how = "text"
            chats[sub].update(fork_from=None, seen_upto=0)
            chats[cid]["member_fork"][aid] = how
        pf.store.write(chats)
    note = FORK_NOTE.format(title=(chats.get(m.get("parent")) or {}).get("title") or "原对话")
    if how != "text" and not fresh:
        return note
    talk = "\n\n".join("\n".join(f"问你的：{pf.mentions.public_question(q)}" for q in _asked(rows, r)) + f"\n你答的：{r['text']}"
                       for r in rows if _of_member(r, aid) and r.get("state") == "done" and r.get("text"))
    return note + (f"（你在这个群里之前的问答：）\n{talk[-CONTEXT_LIMIT:]}\n\n——\n\n" if talk else "")


def member_used(pf, cid, aid):
    chats = pf.chats()
    how = (chats.get(cid) or {}).get("member_fork") or {}
    if how.pop(aid, None):
        if not how:
            chats[cid].pop("member_fork")
        pf.store.write(chats)


def _resume(pf, rec, old, sub, rows, last, whole):
    """子会话接到 last 这份回答：按记下的位置分（Codex 以前的回答没记，只能分整个会话，后面没再问过才行）；其余在第一次追问时写成文字。"""
    base = pf._effective(old)["base"]
    node = last.get("node") or next((a.get("fork") for a in reversed(pf.channel.logs.read(sub)) if a.get("type") == "answer"
                                     and last["at"] <= a.get("at", 0) <= (last.get("done_at") or 0)), None) or {}
    sid = node.get("sid") or old.get(registry.sid_key(base))
    if base in ("claude", "codex") and sid and node.get("at"):   # Codex 的 at 是轮次编号（#1018）
        rec.update(fork_from=sid, fork_at=node["at"])
    elif base == "codex" and sid and whole and not old.get("busy"):
        rec.update(fork_from=sid, fork_whole={"chat": sub, "done": last.get("done_at")})
    else:
        rec["seed_copied"] = True
        return
    rec["seen_upto"] = next((q.get("at") or 0 for q in rows if q.get("type") == "user" and q.get("id") == last.get("msg")), 0)


def _whole_ok(pf, src):
    """Codex 到第一次追问时才真的分会话：这期间原来那边又问过它，就会多带内容。"""
    m = pf.chats_view().get(src["chat"]) or {}
    rows = pf.channel.logs.read(m["mention_of"]) if m.get("mention_of") else []
    return not any(r.get("type") == "mention" and r.get("chat") == src["chat"]
                   and (r.get("state") == "queued" or (r.get("done_at") or 0) > (src["done"] or 0)) for r in rows)


def moved(r, subs):
    """带到分叉里的记录：子会话换成新的。"""
    r = dict(r, **{k: subs[r[k]] for k in ("chat", "sub") if r.get(k) in subs})
    o = r.get("original") or {}
    return dict(r, original=dict(o, chat=subs[o["chat"]])) if o.get("chat") in subs else r


def _new_sub(chats, cid, target, title, now, folder=None):
    sub = f"m-{cid}-multi-{uuid.uuid4().hex[:12]}"
    data = {"type": "p2p", "mention_of": cid, "multi": target, "created": now, "last_active": now,
            "title": "多模型 · " + title[:32], "title_set": True}
    if target.get("agent"):
        data["agent"] = target["agent"]
        data["cwd"] = os.path.join(registry.HOME, "scratch", sub)
    else:
        data["temp"] = {"base": target["base"], "model": target.get("model"), "effort": target.get("effort"),
                        **({"dir": folder} if folder else {})}   # Agent 对话里的临时 Agent：在它的项目目录里看材料
    chats[sub] = data
    return sub


def _files_note(files):
    return "".join(f"\n（附件：{f['path']}）" for f in files)


async def send(pf, body, account=None, *, by=None, depth=0):
    """append 指向已发的问题；追问只接受本临时对话产生的 sub。
    by：群里的成员用 pass_to_member 转过来的（#1064）：{"who", "name", "target", "chat"}，群里记成它说的话；depth 是转了几层。"""
    from .platform import check_message, title_text
    cid, append = body.get("id"), body.get("append")
    if account or not isinstance(cid, str) or share.chat_owner(pf, cid):
        raise ValueError("请在自己的电脑上使用多模型对话。")
    m = pf.meta(cid)
    own = m.get("agent")                      # Agent 的对话（含它的群聊）也能拉临时 Agent（#855）
    # 应用、桌面助理开的对话，首页助理、侧边对话、定时任务的对话也能用（#1077）
    if (own and not agents.get(own)) or (not own and (not m.get("temp") or m.get("members"))) or any(m.get(k) for k in (
            "account", "people", "mention_of", "helper")):
        raise ValueError("多模型对话只在普通临时对话中使用。")
    targets = body.get("targets")
    call_main = bool(body.get("call")) and not append
    if not isinstance(targets, list) or not 1 <= len(targets) <= MAX_TARGETS - call_main:
        raise ValueError(f"每次请选择 1–{MAX_TARGETS} 位回答者。")
    asked, crew = targets, []                 # crew：一起问的群成员（#1124），用它在群里自己的会话，交给 mentions
    if own:
        from . import groups
        crew = list(dict.fromkeys(t["agent"] for t in targets if isinstance(t, dict) and t.get("agent")))
        if crew and (append or not all(a in groups.members(m) for a in crew)):
            raise ValueError("先把它拉进群，才能和临时 Agent 一起问。")
        targets = [t for t in targets if not (isinstance(t, dict) and t.get("agent"))]
    log, chats, mentions = pf.channel.logs, pf.chats(), pf.mentions
    now = registry.now()
    if append and not isinstance(append, str):
        raise ValueError("请重新选择原问题。")
    mid = append or "u-" + uuid.uuid4().hex[:12]
    original = None
    existing = []
    if append:
        rows = log.read(cid)
        user = _question(rows, mid)
        text, files = mentions.public_question({"text": user.get("text")}), user.get("files") or []
        check_message(pf, text, [dict(f, key=f["path"]) for f in files])
        existing = [r for r in rows if r.get("multi") and r["type"] == "mention" and r.get("msg") == mid]
        original = next((r["original"] for r in existing if r.get("original")), None)
        if not user.get("multi") and not original:
            answer = _original_answer(rows, user)
            if not answer:
                raise ValueError("请等原回答结束后再追加。")
            # 兼容旧记录：原回答仍留在原处，第一次追问时只补这一问一答。
            t = _target(user.get("asked_model") or pf._effective(m, m))
            sub = _new_sub(chats, cid, t, text, now, folder=pf.chat_view(cid).get("dir") if own else None)
            chats[sub]["seed_question"] = mid
            original = {"target": t, "chat": sub, "at": answer["at"]}
    else:
        text, raw_files = (body.get("text") or "").strip(), body.get("files") or []
        check_message(pf, text, raw_files)
        files = [{"name": f["name"], "path": os.path.realpath(f["key"]), "size": f.get("size")} for f in raw_files]
    keys = {_key(r["target"]) for r in existing}
    if original:
        keys.add(_key(original["target"]))
    if len(existing) + bool(original) + len(targets) > MAX_TARGETS:
        raise ValueError(f"同一题最多 {MAX_TARGETS} 位回答者。")
    jobs = []
    for raw in targets:
        sub = raw.get("sub") if isinstance(raw, dict) else None
        seed, copied = "", False
        if sub:
            child = chats.get(sub) if isinstance(sub, str) else None
            if child and not append and child.get("mention_of") != cid and child.get("multi"):   # 分叉出来的群聊：回答是从原来那边带过来的
                seed = _copied(log.read(cid), sub)
                if seed:
                    copied = True
                    t = _target(child["multi"])
                    sub = _new_sub(chats, cid, t, text, now, folder=pf.chat_view(cid).get("dir") if own else None)
                    child = chats[sub]
            if append or not child or child.get("mention_of") != cid or not child.get("multi"):
                raise ValueError("找不到这份回答，请重新选择。")
            t = _target(child["multi"])
            src = child.pop("fork_whole", None)
            if src and child.get("fork_from") and not _whole_ok(pf, src):
                child.update(fork_from=None, seed_copied=True, seen_upto=0)
            if child.pop("seed_copied", None):   # 会话接不到分叉的位置（#855）：把带过来的问答写给它
                seed, copied = _copied(log.read(cid), sub), True
            if child.get("seed_question"):
                rows = log.read(cid)
                q = _question(rows, child.pop("seed_question"))
                a = _original_answer(rows, q)
                if not a:
                    raise ValueError("找不到原回答。")
                seed = f"你此前收到的问题：{q.get('text') or ''}{_files_note(q.get('files') or [])}\n你此前的回答：{a.get('text') or ''}\n本次追问：\n"
            child["last_active"] = now
        else:
            t = _target(raw)
            sub = _new_sub(chats, cid, t, text, now, folder=pf.chat_view(cid).get("dir") if own else None)
        if _key(t) in keys:
            raise ValueError("同一个回答者不用选两次。")
        keys.add(_key(t))
        jobs.append((t, sub, seed, copied))
    if not append and len(jobs) == 1 and not call_main and not crew and not targets[0].get("sub") and not body.get("temporary"):
        raise ValueError("请至少选两位，或使用普通对话。")
    if re.match(r"^/worktree(?:\s|$)", text):
        raise ValueError("请给项目中的已有 Agent 使用 /worktree。")
    history = log.read(cid) if not append else []
    chats[cid]["last_active"] = now
    if not m.get("title"):
        chats[cid]["title"] = title_text(text)[:30] or "多模型对话"
    pf.store.write(chats)
    if not append:
        user = log.append(cid, {"type": "user", "id": mid, "text": text, "files": files, "multi": True,
                                **({"call": True} if call_main else {}),
                                **({"by": by["who"], "by_name": by["name"], "by_target": by["target"], "by_chat": by["chat"]} if by else {})})
        pf.channel._emit(cid, user)
    names = [v.get("name") or v.get("model") or v["base"] for v, *_ in jobs]
    mates = [mentions._agent_name(a) for a in crew]
    host = (agents.get(own) or {}).get("name") if own else None
    # 临时 Agent 的工具只有发文件、读群里回复和 Skill（#893）：用户要它做不了的事时，说清原因和该交给谁
    limits = ("你在这台电脑上自己的工作目录里能读写文件、运行命令；没有操作用户其他电脑、查其他对话的工具。"
              "用户要你做这些时，直接说明临时 Agent 没有这个权限，建议交给" + (f"群主「{host}」" if host else "能做的正式 Agent") + "去做。")
    # 群里的成员互相转（#1064）：用户要你找群里别人、或确实需要别人接手时用；转过来的这一轮不能再转
    relay = ("需要群里别的成员接着做时，用 pass_to_member 在群里转给它，群里的人都看得到。" if not by else
             f"这件事是群成员「{by['name']}」在群里转给你的，你的回答群里的人都看得到。这一轮不能再转给别人，需要别人帮忙就在回答里说明，由用户决定。")
    for i, (t, sub, seed, copied) in enumerate(jobs):
        who = t.get("agent") or sub[len(f"m-{cid}-"):]
        rid = f"{mid}:{who}"
        others = (["当前对话的助手"] if call_main else []) + mates + names[:i] + names[i + 1:]
        also = "（本题也交给了" + "、".join(others) + "，各自独立回答。）" if others else ""
        before = "" if append or seed and not copied else mentions.shared(cid, chats[sub].get("seen_upto", 0), sub, rows=history)
        prompt = (before + also + ("" if by else "【独立回答】") + "链接、视频或附件无法读取时，说明实际读到了什么。"
                  "不要查看其他对话，不改原文件。" + limits + relay + "\n\n" + seed + text + _files_note(files))
        mentions.running.add(rid)
        mentions.where[rid] = (cid, who, sub)
        rec = {"type": "mention", "multi": True, "target": t, "id": rid, "msg": mid,
               "agent": who, "chat": sub, "state": "queued"}
        if original and not existing and i == 0:
            rec["original"] = original
        pf.channel._emit(cid, log.append(cid, rec))
        task = asyncio.create_task(mentions._run(cid, rid, sub, prompt, user["at"], text, depth, files=files))
        pf.background.add(task)
        task.add_done_callback(pf.background.discard)
    if crew:
        await mentions.send(cid, text, crew, raw_files, call_main=call_main, logged=user, history=history, others=names)
    elif call_main:
        mentions.call_main(cid, mid, text, raw_files, names)
    subs = iter([sub for _, sub, *_ in jobs])
    return {"id": mid, "chats": [None if t.get("agent") and crew else next(subs) for t in asked]}


def members(pf, cid):
    """群里答过题的成员（临时 Agent 和拉进来的 Agent）：子对话 → 回答者。"""
    out = {}
    for r in pf.channel.logs.read(cid):
        if r.get("type") == "mention" and r.get("multi") and r.get("chat") and r.get("target"):
            out[r["chat"]] = r["target"]
    return out


async def pass_to(pf, sub, to, text, depth):
    """群里的成员把一件事转给另一位成员（#1064）：群里记成它说的话，对方马上开始，回答在群里。返回对方的名字。"""
    m = pf.meta(sub)
    cid = m.get("mention_of")
    if not cid or not m.get("multi"):
        raise ValueError("只有群里的成员能转给别的成员。")
    to, text = (to or "").strip().lstrip("@＠").strip(), (text or "").strip()
    if not to or not text:
        raise ValueError("to 和 text 都要写。")
    gm = pf.meta(cid)
    flat = lambda s: re.sub(r"\s+", "", s or "").lower()
    names = {s: pf.mentions._reply_name(gm, {"type": "mention", "target": t, "agent": t.get("agent")})
             for s, t in members(pf, cid).items()}
    others = {s: n for s, n in names.items() if s != sub}
    hit = [s for s, n in others.items() if flat(to) in (flat(n), flat(n.split("·")[0]))]
    if len(hit) != 1:
        listed = "、".join(dict.fromkeys(others.values())) or "没有别的成员"
        raise ValueError(("群里有好几位叫「%s」，" % to if hit else "群里没有「%s」，" % to) + "可以转给：" + listed + "。")
    me = members(pf, cid).get(sub) or m["multi"]
    by = {"who": me.get("agent") or sub[len(f"m-{cid}-"):], "name": names.get(sub) or pf.mentions._reply_name(gm, {"target": me}),
          "target": me, "chat": sub}
    await send(pf, {"id": cid, "text": text, "targets": [{"sub": hit[0]}], "temporary": True}, by=by, depth=depth)
    return others[hit[0]]
