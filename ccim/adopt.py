"""老对话归给第一条 @ 的 Agent（#1124 第三轮）。

#1124 之前，新对话第一条就 @ 了 Agent，开的仍是临时对话：主人是底座，Agent 在隐藏的子会话里答，每条都要 @。
这里把从头到尾只有它答过的转成和它的对话：接着它在子会话里的会话，@ 的回答改成普通回答。
底座、别的 Agent 也答过的不转，归给谁都不准。只转第一次启动这个版本之前开的；那时还在干活的留到下次启动。

子会话留着不删：它的文件、别处记下的引用还能打开。转之前的记录和状态备份在 <平台目录>/adopt-backup/。
顺序：备份 → 一次写好状态（连同要改写哪些记录）→ 改写记录。中途断了、哪个没改成，下次启动接着改写；只动还是老样子的那几条，之后新说的话不受影响。"""
import json
import logging
import os
import shutil
import time

from . import agents, registry

log = logging.getLogger(__name__)

KEY = "adopt_first_at"                        # 平台 state：{"wait": [下次再试的], "todo": [状态写好了、记录还没改写的]}
SKIP = ("agent", "mention_of", "side_of", "helper", "pocket", "app", "account", "people", "members", "schedule", "project", "bg_task",
        "company", "work_members", "called_in", "busy", "limit")
SUB_SKIP = ("multi", "work_root", "side_at", "busy", "limit", "mention_machine")
TAKE = ("cwd", "model", "effort", "ctx", "issues", "left_sids", "kb_dirs", "tr_en", "turn_free", "chapters")   # 从子会话接过来的
SIDS = tuple(dict.fromkeys(registry.sid_key(b) for b in registry.BASES))


def _dir(pf):
    return os.path.join(registry.pdir(pf.home), "adopt-backup")


def owner(rows):
    """从头到尾只和哪个 Agent 聊（没有就 None）：每条用户消息都只 @ 它，回答也都是它的。"""
    aid = None
    for r in rows:
        t = r.get("type")
        if t == "answer" or r.get("multi") or r.get("machine"):
            return None
        if t == "user":
            to = r.get("to") or []
            if len(to) != 1 or any(r.get(k) for k in ("call", "by", "person", "from_chat", "sched", "at_out")) or aid not in (None, to[0]):
                return None
            aid = to[0]
    return aid if aid and all(r.get("agent") == aid for r in rows if r.get("type") == "mention") else None


def convert(rows, answers, aid):
    """answers：子会话里的回答，位置（fork、prompt）从那里取，退回、分叉要用。
    回答排到它答完的时候：平时的对话里，中途发的文件、补充的话都在回答前面。"""
    left, out = list(answers), []
    for r in rows:
        r = dict(r)
        t = r.get("type")
        if t == "user" and r.get("to") == [aid]:
            r.pop("to")
            r.pop("names", None)
        elif t == "mention" and r.get("agent") == aid:
            done = r.get("done_at") or r.get("at") or 0
            same = [a for a in left if a.get("text") == r.get("text") and a.get("state") == r.get("state")]
            a = min(same, key=lambda a: abs((a.get("at") or 0) - done), default=None)
            if a:
                left.remove(a)
            r = {"type": "answer", "text": r.get("text") or "", "steps": r.get("steps") or [], "state": r.get("state"),
                 **{k: r[k] for k in ("elapsed", "said", "said_zh", "tid", "tr") if r.get(k) is not None}, "at": done}
            node = (a or {}).get("fork")
            if node:
                r["fork"] = node
            if (a or {}).get("prompt"):
                r["prompt"] = a["prompt"]
        r.pop("sub", None)
        out.append(r)
    last, when = 0, []
    for r in out:                             # 没记时间的跟着前一条
        last = r.get("at") or last
        when.append(last)
    return [r for _, r in sorted(zip(when, out), key=lambda x: x[0])]


def _sub(chats, cid, aid):
    """它在这个对话里唯一的子会话；还有别的子会话（别人也被叫过）、在独立副本里干活的都不转。"""
    subs = [k for k, m in chats.items() if m.get("mention_of") == cid]
    if len(subs) != 1:
        return None
    m = chats[subs[0]]
    return subs[0] if m.get("agent") == aid and not any(m.get(k) for k in SUB_SKIP[:3] + SUB_SKIP[5:]) and any(m.get(k) for k in SIDS) else None


def run(pf):
    """启动时调，那时没有对话在跑。返回转了几个。"""
    st = registry.read_state(pf.home)
    mine = st.get(KEY)
    logs = pf.channel.logs
    todo = [cid for cid in (mine or {}).get("todo") or [] if not _try(pf, cid)]   # 上次没改写成的
    chats = pf.chats()
    cut = set((st.get("restart_cut") or {}).get("chats") or [])   # 被重启打断、马上要接着做的
    wait = []
    for cid in list(chats) if mine is None else mine.get("wait") or []:
        m = chats.get(cid)
        if not m or "temp" not in m or any(m.get(k) for k in SKIP[:-2]) or (m["temp"] or {}).get("app"):
            continue
        rows = logs.read(cid)
        aid = owner(rows)
        sub = agents.get(aid) and _sub(chats, cid, aid)
        if not sub:
            continue
        s = chats[sub]
        if m.get("busy") or m.get("limit") or s.get("busy") or s.get("limit") or {cid, sub} & cut or any(r.get("state") == "queued" for r in rows):
            wait.append(cid)
            continue
        _backup(pf, cid, m, sub, s)
        for k in ("temp", "ctx_upto", "member_ctx", "fork_from", "fork_at", "model", "effort", "ctx", *SIDS):
            m.pop(k, None)
        m.update({k: s[k] for k in TAKE + SIDS if s.get(k)}, agent=aid, via_chats=True, mention_seen=time.time())
        todo.append(cid)
    if todo or mine is None or mine.get("todo") or wait != (mine.get("wait") or []):   # 状态和「要改写哪些」一起写：分两次写，中间断了就对不上
        registry.write_state(pf.home, **({"chats": chats} if todo else {}), **{KEY: {"wait": wait, "todo": todo}})
        pf.store.ver += 1
    left = [cid for cid in todo if not _try(pf, cid)]
    if todo:
        registry.write_state(pf.home, **{KEY: {"wait": wait, "todo": left}})
        log.info("老对话归给第一条 @ 的 Agent：转了 %d 个，%d 个下次启动再试", len(todo) - len(left), len(wait) + len(left))
    return len(todo)


def _try(pf, cid):
    try:
        _rewrite(pf, cid)
        return True
    except Exception:
        log.exception("老对话的记录没改成，下次启动再试：%s", cid)
        return False


def _backup(pf, cid, m, sub, s):
    d = _dir(pf)
    os.makedirs(d, exist_ok=True)
    shutil.copy2(pf.channel.logs._f(cid), os.path.join(d, cid + ".jsonl"))
    with open(os.path.join(d, cid + ".json"), "w", encoding="utf-8") as f:
        json.dump({"chat": m, "sub": sub, "sub_chat": s}, f, ensure_ascii=False)


def _rewrite(pf, cid):
    """分叉出去的对话记着是从哪条回答分的（按时间），跟着改成新的时间。"""
    logs, chats = pf.channel.logs, pf.chats()
    aid = (chats.get(cid) or {}).get("agent")
    if not aid:                               # 这期间删掉了
        return
    sub = next((k for k, m in chats.items() if m.get("mention_of") == cid and m.get("agent") == aid), None)
    rows = logs.read(cid)
    mine = [r for r in rows if r.get("type") == "mention" and r.get("agent") == aid]
    if not mine:
        return
    logs.replace(cid, convert(rows, [r for r in logs.read(sub) if r.get("type") == "answer"] if sub else [], aid))
    moved = {r["at"]: r.get("done_at") or r["at"] for r in mine}
    kids = [c for c in chats.values() if c.get("parent") == cid and c.get("fork_row") in moved]
    for c in kids:
        c["fork_row"] = moved[c["fork_row"]]
    if kids:
        pf.store.write(chats)
