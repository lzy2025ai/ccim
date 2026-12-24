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
        if not a or a.get("account") or a.get("staff"):
            raise ValueError("请选当前电脑上可用的 Agent。")
        return {"agent": aid, "name": a["name"], "base": a.get("base") or "claude", "model": a.get("model")}
    base, model = raw.get("base"), raw.get("model") or ""
    if base not in registry.BASES or not isinstance(model, str) or (model and not re.fullmatch(r"[\w.\[\]-]{1,128}", model)):
        raise ValueError("请重新选择底座和模型。")
    from .web import EFFORTS, CODEX_EFFORTS
    effort = raw.get("effort") or None
    if effort and effort not in {"claude": EFFORTS, "codex": CODEX_EFFORTS}.get(base, ()):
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
    """从临时 Agent 的回答 row 分叉时带哪些记录（下标）：到它答的那一问为止，这一问别人的回答也带，后来问的不带。
    「再问其他模型」和答得晚的记录排在后来的问题后面，所以按问题归，不按先后。"""
    asks = [i for i, r in enumerate(rows) if r.get("type") == "user"]
    at = next((i for i in asks if rows[i].get("id") == row.get("msg")), None)
    if at is None:
        return []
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


def _resume(pf, rec, old, sub, rows, last, whole):
    """子会话接到 last 这份回答：Claude Code 按记下的位置分；Codex 只能分整个会话，后面没再问过才行；其余在第一次追问时写成文字。"""
    base = pf._effective(old)["base"]
    node = last.get("node") or next((a.get("fork") for a in reversed(pf.channel.logs.read(sub)) if a.get("type") == "answer"
                                     and last["at"] <= a.get("at", 0) <= (last.get("done_at") or 0)), None) or {}
    sid = node.get("sid") or old.get(registry.sid_key(base))
    if base == "claude" and sid and node.get("at"):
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


async def send(pf, body, account=None):
    """append 指向已发的问题；追问只接受本临时对话产生的 sub。"""
    from .platform import check_message, title_text
    cid, append = body.get("id"), body.get("append")
    if account or not isinstance(cid, str) or share.chat_owner(pf, cid):
        raise ValueError("请在自己的电脑上使用多模型对话。")
    m = pf.meta(cid)
    own = m.get("agent")                      # Agent 的对话（含它的群聊）也能拉临时 Agent（#855）
    if (own and not agents.get(own)) or (not own and (not m.get("temp") or m["temp"].get("app") or m.get("members"))) or any(m.get(k) for k in (
            "account", "people", "mention_of", "side_of", "helper", "company", "staff", "pocket", "schedule", "app")):
        raise ValueError("多模型对话只在普通临时对话中使用。")
    targets = body.get("targets")
    if own and any(isinstance(t, dict) and t.get("agent") for t in targets or []):
        raise ValueError("临时 Agent 不能和其他 Agent 一起问。")
    call_main = bool(body.get("call")) and not append
    if not isinstance(targets, list) or not 1 <= len(targets) <= MAX_TARGETS - call_main:
        raise ValueError(f"每次请选择 1–{MAX_TARGETS} 位回答者。")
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
    if not append and len(jobs) == 1 and not call_main and not targets[0].get("sub") and not body.get("temporary"):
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
                                **({"call": True} if call_main else {})})
        pf.channel._emit(cid, user)
    names = [v.get("name") or v.get("model") or v["base"] for v, *_ in jobs]
    host = (agents.get(own) or {}).get("name") if own else None
    # 临时 Agent 的工具只有发文件、读群里回复和 Skill（#893）：用户要它做不了的事时，说清原因和该交给谁
    limits = ("你在这台电脑上自己的工作目录里能读写文件、运行命令；没有操作用户其他电脑、交给别的 Agent、查其他对话的工具。"
              "用户要你做这些时，直接说明临时 Agent 没有这个权限，建议交给" + (f"群主「{host}」" if host else "能做的正式 Agent") + "去做。")
    for i, (t, sub, seed, copied) in enumerate(jobs):
        who = t.get("agent") or sub[len(f"m-{cid}-"):]
        rid = f"{mid}:{who}"
        others = (["当前对话的助手"] if call_main else []) + names[:i] + names[i + 1:]
        also = "（本题也交给了" + "、".join(others) + "，各自独立回答。）" if others else ""
        before = "" if append or seed and not copied else mentions.shared(cid, chats[sub].get("seen_upto", 0), sub, rows=history)
        prompt = (before + also + "【独立回答】链接、视频或附件无法读取时，说明实际读到了什么。"
                  "不要查看其他对话或让别人代答，不改原文件。" + limits + "\n\n" + seed + text + _files_note(files))
        mentions.running.add(rid)
        mentions.where[rid] = (cid, who, sub)
        rec = {"type": "mention", "multi": True, "target": t, "id": rid, "msg": mid,
               "agent": who, "chat": sub, "state": "queued"}
        if original and not existing and i == 0:
            rec["original"] = original
        pf.channel._emit(cid, log.append(cid, rec))
        task = asyncio.create_task(mentions._run(cid, rid, sub, prompt, user["at"], text, files=files))
        pf.background.add(task)
        task.add_done_callback(pf.background.discard)
    if call_main:
        mentions.call_main(cid, mid, text, raw_files, names)
    return {"id": mid, "chats": [sub for _, sub, *_ in jobs]}
