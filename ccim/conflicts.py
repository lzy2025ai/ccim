"""上线有冲突的需求一次交给一个 Agent 处理（#1117）：新开一个对话，带上每个需求的分支、冲突文件、main 上撞到的提交、原来的对话。

怎么处理由 Agent 判断：只有代码冲突的处理好直接重新上线；产品行为也撞上了的先不动，汇总成一次提问。
交给哪个对话记在上线队列那一项的 fix 上，合好了那一项就不再是没合上的；重新上线又撞上了的，还归原来那个对话。
"""
import os
import threading
import time

from . import agents, runtime

LOCK = threading.Lock()                       # 连点两下不开两个对话
STARTING = 20                                 # 刚交出去，这么多秒内还没开始干活也算在处理
MAX_COMMITS = 12                              # 每个需求最多列这么多条撞到的提交

GUIDE = """这些需求用户都点过上线，因为和 main 有冲突没合上，现在统一交给你处理。下面的清单是刚查的。

第一步，先评估，不改代码。逐个看：PR 说明和 issue、冲突的地方、main 上改了同样文件的提交是为什么改的，分成两类：
- 只有代码冲突：两边要的效果不矛盾，合起来以后这个需求和已经上线的功能都照原来说好的样子工作。
- 产品行为也有冲突：两边对同一个功能的做法或口径不一样；要的效果已经被后来的改动做掉或推翻了；或者合起来得改变其中一边用户看得到的行为。
没有文本冲突的地方也要看：main 上新加的写法、新的代码路径，这个需求是不是也得跟着覆盖到。
也看它们互相之间会不会撞上，定好先后顺序。拿不准属于哪一类的，按产品行为有冲突算。

第二步，只有代码冲突的直接处理：在它自己的工作目录里 rebase 到最新的 main（没有就按开发流程建一个），解决冲突，跑相关测试，推上去；
改了界面的，在无界面浏览器里截图看过。都好了用一次 ccim ship 带上这几个 PR 重新上线，不用再等用户验收。
工作目录里有没提交的改动，或者原来的对话正在干活的，先别动它，在回答里说明。

第三步，产品行为有冲突的不要自己定，也不要先改。其余的处理完后，在最后的回答里一次问完：每个写清楚撞在哪、有哪几种选法、你建议哪种。
回答先给结论：哪些已经处理好在上线，哪些等用户定。用户定了以后在这个对话里接着做完、上线。

清单：
"""


def _tag(x):
    return f"#{x.get('issue') or x['pr']}"


def owner(path):
    """负责这个代码目录的 Agent（工作目录就是它），没有返回 None。"""
    path = os.path.realpath(path)
    for aid in agents.all_agents():
        a = agents.get(aid)
        if a and not a.get("account") and a.get("dir") and os.path.realpath(a["dir"]) == path:
            return aid
    return None


def facts(x, branch, git):
    """一个需求撞在哪：冲突的文件、main 上改过这些文件的提交。git 是 (参数…) → 有 returncode、stdout 的结果。"""
    head = f"origin/{branch}"
    out = git("-c", "core.quotepath=off", "merge-tree", "--write-tree", "--name-only", "--no-messages", "origin/main", head)
    files = [f for f in out.stdout.splitlines()[1:] if f.strip()] if out.returncode == 1 else []
    base = git("merge-base", "origin/main", head).stdout.strip()
    commits = git("log", "--format=%h %s", f"{base}..origin/main", "--", *files).stdout.splitlines() if base and files else []
    return {"files": files, "commits": commits}


def brief(items):
    """清单：每个需求一段。"""
    out = []
    for x in items:
        L = [f"## {_tag(x)} {x.get('title') or ''}".rstrip(), f"- PR：{x.get('url') or '#' + str(x['pr'])}，分支 {x['branch']}"]
        if x.get("worktree"):
            L.append(f"- 工作目录：{x['worktree']}")
        chat = x.get("chat") or {}
        if chat.get("id"):
            L.append(f"- 原来的对话：「{chat.get('title') or '新对话'}」（{chat['id']}），当初怎么定的可以用 open_chat 去看")
        if x["files"]:
            L.append("- 冲突的文件：" + "、".join(x["files"]))
            more = len(x["commits"]) - MAX_COMMITS
            L += ["- main 上改过这些文件的提交：", *(f"  - {c}" for c in x["commits"][:MAX_COMMITS]),
                  *([f"  - 还有 {more} 条，按冲突的那几行用 git blame 找是哪条"] if more > 0 else [])]
        else:
            L.append("- 现在直接和 main 比已经没有冲突，核对后重新上线就行")
        out.append("\n".join(L))
    return "\n\n".join(out)


def hand_over(dev, prs):
    """把队列里因冲突没合上的 prs 交出去，返回新对话的编号。已经交出去、对话还在的不重复交。"""
    from . import devpanel, platform as P
    pf = dev.pf
    with LOCK:
        want = {int(n) for n in prs or []}
        view = {x["pr"]: x for x in dev.line_view() if x.get("conflict") and x["pr"] in want}
        if not view:
            raise ValueError("这几个现在没有冲突要处理。")
        todo = [x for x in view.values() if not x.get("fix")]
        if not todo:
            return {"chat": next(iter(view.values()))["fix"]["id"]}
        main = runtime._repo()
        aid = owner(main)
        if not aid:
            raise ValueError("没有工作目录是 ccim 代码目录的 Agent，先建一个。")
        info = {x["pr"]: x for x in (dev.cache or {}).get("review") or []}
        wts = {b: p for p, b in runtime.worktrees()[1:]}

        def git(*a):
            return devpanel._run(["git", "-C", main, *a], timeout=60)
        items = [dict(x, branch=info[x["pr"]]["branch"]) for x in todo if x["pr"] in info]
        if not items:
            raise ValueError("PR 已经关掉了。")
        r = git("fetch", "-q", "origin", "main", *(x["branch"] for x in items))
        if r.returncode != 0:
            raise RuntimeError("取不到最新的代码，稍后再试。")
        items = [dict(x, worktree=wts.get(x["branch"]), **facts(x, x["branch"], git)) for x in items]
        tags = "、".join(_tag(x) for x in items)
        cid = pf.call(pf.new_chat, agent=aid, title=f"处理上线冲突 {tags}"[:60])
        text = "这几个需求上线时有冲突，统一评估处理：\n" + "\n".join(f"- {_tag(x)} {x.get('title') or ''}".rstrip() for x in items)
        P.send(pf, cid, text, [], hidden=GUIDE + brief(items))
        dev.mark_fix([x["pr"] for x in items], cid)
        return {"chat": cid}


def view(pf, fix):
    """队列里那一项的 fix 给界面看的样子：对话删了的当没交过，能重新交。刚发出去、还没开始的也算在干活。"""
    cid = (fix or {}).get("id")
    m = pf.chats().get(cid) if cid else None
    return {"id": cid, "busy": bool(m.get("busy")) or time.time() - fix.get("at", 0) < STARTING} if m else None
