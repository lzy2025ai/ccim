"""还欠着结果的活（#1169）：派来的任务（对话 meta 的 jobs_in，见 jobs.py）、群里 @ 的（ats，见 mentions.py）。

每件一条，按编号记在做它的那个对话的 meta 里，平台重启后靠它知道「正在做的是哪件、排着的是哪几件」，按编号接着做、各自交回。
一条里有：
  start   什么时候交过来的
  prompt  交给 Agent 的原话，没做完才留着：还没轮到的，重启后照它开一轮
  text    给人看的原话（群里的），接着做时用它说清是哪一件，不用再带一遍群里之前的内容
  turns   做过的几段 [[开始, 结束]]，空的就是还没轮到；最后一段没有结束就是正在做。老记录没有这一项
  paused  停在额度上，等刷新
  cut     平台退出时把它停在半路的时刻
  more    做的时候补充进来的话
"""
import time

from . import registry

FIRST = "刚才在做的是这件：\n"
MORE = "做的时候还补充了：\n"


def get(pf, cid, key, wid):
    return ((pf.chats().get(cid) or {}).get(key) or {}).get(wid)


def put(pf, cid, key, wid, e):
    """记下一件。返回记下了没有（对话删掉了就没有）。"""
    chats = pf.chats()
    if cid not in chats:
        return False
    chats[cid].setdefault(key, {})[wid] = e
    pf.store.write(chats)
    return True


def edit(pf, cid, key, wid, fn):
    """改一件的记录。没有这一件就不动。"""
    chats = pf.chats()
    e = ((chats.get(cid) or {}).get(key) or {}).get(wid)
    if e is not None:
        fn(e)
        pf.store.write(chats)
    return e


def drop(pf, cid, key, wid):
    """有着落了，不用再记。"""
    chats = pf.chats()
    if wid in ((chats.get(cid) or {}).get(key) or {}):
        del chats[cid][key][wid]
        pf.store.write(chats)


def _close(e):
    if e.get("turns") and e["turns"][-1][1] is None:
        e["turns"][-1][1] = time.time()


def began(e):
    """轮到它了。"""
    _close(e)
    e.pop("paused", None)
    e.pop("cut", None)
    e.setdefault("turns", []).append([time.time(), None])


def paused(e):
    _close(e)
    e["paused"] = True


def cut(e):
    """平台要退出了，把它停在半路：不算做完，重启后接着做。还没轮到的不用动。"""
    _close(e)
    if doing(e):
        e["cut"] = time.time()


def done(e, state):
    _close(e)
    for k in ("prompt", "text", "paused", "cut", "more"):
        e.pop(k, None)
    e.update(state=state, done_at=time.time())


def doing(e):
    return bool(e.get("turns")) and not e.get("paused")


def can_go_on(e):
    """重启时没记到「被打断」名单里，也能放心接着做：还没轮到的、停在额度上的、平台正常退出时停在半路的。
    做到一半平台突然没了的不算：可能就是它弄的，一起来又接着做会没完没了。"""
    return "turns" in e and (not doing(e) or bool(e.get("cut")))


def within(e, at):
    """这个时刻是不是在做它。"""
    return any(a <= at <= (b or float("inf")) for a, b in e.get("turns") or [])


def leaving(pf):
    """平台正在重启：停在半路的活不是谁让停的，留着重启后接着做。用户自己关停的不算。"""
    return bool(getattr(pf, "quitting", False)) and not registry.read_state(pf.home).get("quit")


def left(pf, cid, key, running):
    """没做完、这个进程里也没人在做的：[(编号, 记录)]。被打断的那件在最前面，停在额度上的其次，排着的按先后。"""
    es = [(w, e) for w, e in ((pf.chats().get(cid) or {}).get(key) or {}).items() if not e.get("state") and w not in running]
    return sorted(es, key=lambda x: (0 if doing(x[1]) else 1 if x[1].get("paused") else 2, x[1].get("start") or 0))


def again(head, what, more=()):
    """接着做某一件时交给 Agent 的话：说清是哪一件，一个对话里排着几件时不会做错。"""
    return "\n\n".join([head, *([FIRST + what] if what else []), *([MORE + "\n".join("- " + x for x in more)] if more else [])])
