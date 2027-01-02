"""网页对话里 @ 其他 Agent（#11）：一条消息交给一个或几个 Agent 回答，结果放在这个对话里，方便对比。

每个被 @ 的 Agent 在这个对话里有自己的网页对话 m-<对话>-<Agent>（meta 里 mention_of，不进对话列表），
再被 @ 时接着它自己的会话，只补上它上次之后对话里新增的内容。
对话记录里：用户消息带 to；每个 Agent 一条 mention（id = <消息>:<Agent>，同一个 id 后来的覆盖前面的）。
群里共享用户的问题和附件。回答只带索引，引用只给当次收件人。
对话有工作目录时被 @ 的 Agent 在这个目录里干活，没有就在它自己的工作区。
群聊（#15）也走这里：被 @ 的不在群里就顺手拉进来；在别的电脑上的 Agent 交给那台电脑开子对话（/api/peer/task），
各人上次看到哪（ctx_upto）记在主对话的 meta 里，本机、别的电脑一样。
还没答完的（本机成员）按编号记在子对话 meta 的 ats 里（见 owed.py），重启后是哪一条就接哪一条。
用户 @ 的 Agent 正在做这个对话交给它的活：补充进它这一轮（#304），和直接跟主 Agent 说话一样；开头写 /queue 照旧排队。
"""
import asyncio, logging, os, re, subprocess, time, uuid
from urllib.parse import quote

from . import agents, appcard, multichat, owed, registry, share, translate
from .peers import OWNER

log = logging.getLogger(__name__)

CONTEXT_LIMIT = 12000                         # 带过去的之前的内容，最多这么多字（取最近的）
SEEN_LIMIT = 6000
ASSISTANT = "assistant"                       # 记录里 by 是它：没选 Agent 的对话里的助手自己 @ 的（#179）                             # 交给原来助手的每份回答最多这么多字
FAR_CTX_WAITS = (3, 9)                        # 别的电脑上的成员答完后隔几秒去取它的占用；第一次还没更新就再取一次
GIT_TIMEOUT = 120                             # 仓库的提交前检查、签名密码提示可能卡住：最多等这么久


def _newer(a, b):
    """两份上下文占用里新的那份；没有的不算。"""
    return max((x for x in (a, b) if x), key=lambda x: str(x.get("at") or ""), default=None)


def _git(d, *args, check=True):
    from .platform import Problem
    try:
        r = subprocess.run(["git", "-C", d, *args], capture_output=True, text=True, timeout=GIT_TIMEOUT,
                           stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise Problem("git 等了太久没反应（可能在等密码或提交前检查）。")
    if check and r.returncode != 0:
        raise Problem((r.stderr or r.stdout).strip().splitlines()[-1] if (r.stderr or r.stdout).strip() else "git 出错了")
    return r


def is_git(d):
    return bool(d) and os.path.isdir(d) and _git(d, "rev-parse", "--is-inside-work-tree", check=False).returncode == 0


def _worktree(d, tid, aid, start="HEAD"):
    """给一个成员开一份 Git 副本（~/.ccim/worktrees/mentions/<任务>-<Agent>，分支 ccim/<任务>-<Agent>）。
    返回 (副本目录, 分支, Agent 在副本里的工作目录)。d 是仓库里的子目录时，Agent 在副本里对应的子目录干活。"""
    from .platform import Problem
    top = _git(d, "rev-parse", "--show-toplevel").stdout.strip()
    branch = f"ccim/{tid}-{aid}"
    wt = os.path.join(registry.HOME, "worktrees", "mentions", f"{tid}-{aid}")
    os.makedirs(os.path.dirname(wt), exist_ok=True)
    try:
        _git(d, "worktree", "add", "-b", branch, wt, start)
    except Problem as e:
        raise Problem(f"没能给它开一份副本：{e}")
    rel = os.path.relpath(os.path.realpath(d), os.path.realpath(top))
    return wt, branch, os.path.normpath(os.path.join(wt, rel))


def _drop_tree(repo, wt, branch=None):
    """删掉副本目录；branch 给了就连分支一起删（派活没成功时）。"""
    if repo and os.path.isdir(repo):
        _git(repo, "worktree", "remove", "--force", wt, check=False)
        if branch:
            _git(repo, "branch", "-D", branch, check=False)


def _upto(m):
    """群聊里各成员看到哪（ctx_upto，按 Agent 分）。子对话自己也能成群聊，老版本在子对话的 ctx_upto 里存的是一个时间，不算。"""
    v = m.get("ctx_upto")
    return v if isinstance(v, dict) else {}


def _seen(sub):
    """子对话上次看到主对话哪里。老版本存在 ctx_upto 里。"""
    sub = sub or {}
    v = sub.get("seen_upto", sub.get("ctx_upto"))
    return v if isinstance(v, (int, float)) else 0


def _join(a, b):
    """额度用完前后几轮的步骤接成一份（#563）：said 里记的是第几步之后说的，后一轮的要往后挪。"""
    if not a:
        return {"steps": list(b.get("steps") or []), "said": b.get("said"), "elapsed": b.get("elapsed")}
    n = len(a.get("steps") or [])
    said = [list(x) for x in a.get("said") or []] + [[x[0] + n, x[1]] for x in b.get("said") or []]
    el = [x for x in (a.get("elapsed"), b.get("elapsed")) if x]
    return {"steps": list(a.get("steps") or []) + list(b.get("steps") or []), "said": said or None,
            "elapsed": round(sum(el), 1) if el else None}


# 别的 Agent @ 它的（#576）：回答会自动交回去；回答里写「@名字」只是文字，网页上显示成普通文字，像是 @ 没成功
# 个人空间群聊的自由讨论（#1102）：没 @ 谁的话交给每个员工，没话说的回这句，群里不留回答
PASS = "[不用回]"
FREE_NOTE = (f"（群里开着自由讨论：这句话没有 @ 谁，群里每个员工都收到了。和你有关、你有值得说的再回答；"
             f"没有就只回复「{PASS}」这几个字，不要别的。）")


def is_pass(text):
    return (text or "").strip().strip("。.!！").strip() in (PASS, PASS.strip("[]"))


AT_HINT = "（你的回答会自动交回给它，回答里不用 @ 它；要别的 Agent 接手用 ask_agent，回答里写的 @ 只是文字，对方收不到）"


class Mentions:
    def __init__(self, pf):
        self.pf = pf
        self.running = set()                  # 正在做或排着队的 mention id
        self.where = {}                       # mention id → (群聊, 成员, 子对话)：列表、任务面板里显示群里谁在干活（#192）
        self.tasks = {}                       # mention id → (子对话, session.Task)
        self.waiters = {}                     # mention id → future，对话里的助手自己 @ 别人时等回答（ask_agent 工具）
        self.joined = {}                      # mention id → [(补充那条消息, 成员, session.Task, 原话)]：补充进它这一轮的 @（#304）
        self.asker = {}                       # mention id → 谁用 ask_agent 派的（Agent 编号），对方在等它的回答（#488）
        self.far_progress = {}                # 子对话 → 别的电脑上的成员这一轮的进度，取结果时带回来（#833）

    @staticmethod
    def sub(cid, aid):
        return f"m-{cid}-{aid}"

    def _active(self, cid, aid, chats=None):
        if chats is None:
            chats = self.pf.chats_view() if hasattr(self.pf, "chats_view") else self.pf.chats()
        sub = ((chats.get(cid) or {}).get("work_members") or {}).get(aid)
        if sub and (chats.get(sub) or {}).get("mention_of") == cid and chats[sub].get("agent") == aid:
            return sub
        return self.sub(cid, aid)

    async def workspaces(self, cid, members, root, force=False, *, main=False):
        """同一 Git 目录并行工作时，从同一个已提交版本开副本。后续追问继续用原副本。"""
        from . import share
        from .platform import Problem
        if share.chat_owner(self.pf, cid):
            if force:
                raise Problem("请在自己的项目里使用 /worktree。")
            return {}
        dirs = [root or (agents.get(a) or {}).get("dir") for a in members]
        # 群主沿用原会话的目录，和它共用目录的成员仍需各自的副本。
        roots = [os.path.realpath(d) for d in dirs if d]
        if main and root:
            roots.append(os.path.realpath(root))
        if not roots or (not force and len(set(roots)) == len(roots)):
            if force:
                raise Problem("请先选择 Git 项目目录。")
            return {}
        if force and (len(set(roots)) != 1 or not all(dirs)):
            raise Problem("请为 /worktree 选择同一个 Git 项目目录。")
        tid = "task-" + uuid.uuid4().hex[:10]
        result = {}
        try:
            for d in dict.fromkeys(roots):
                if not force and roots.count(d) < 2:
                    continue
                git = await asyncio.to_thread(is_git, d)
                if force and not git:
                    raise Problem("所选目录不是 Git 项目，未派发任务。")
                version = await asyncio.to_thread(_git, d, "rev-parse", "HEAD") if git else None
                for a, path in zip(members, dirs):
                    if not path or os.path.realpath(path) != d:
                        continue
                    prev = self.pf.chats().get(self._active(cid, a)) or {}
                    if not force and prev.get("work_root") == d and os.path.isdir(prev.get("cwd") or ""):
                        continue
                    sub = f"m-{cid}-{tid}-{a}"
                    data = {"mention_of": cid, "type": "p2p", "agent": a, "work_root": d, "created": registry.now()}
                    if git:
                        wt, branch, cwd = await asyncio.to_thread(_worktree, d, tid, a, version.stdout.strip())
                        data.update(cwd=cwd, worktree=wt, work_branch=branch)
                    else:
                        data["cwd"] = os.path.join(registry.HOME, "scratch", sub)
                    result[a] = (sub, data)
        except (Exception, asyncio.CancelledError):
            for _, data in result.values():
                if data.get("worktree"):
                    await asyncio.to_thread(_drop_tree, data["work_root"], data["worktree"], data["work_branch"])
            raise
        return result

    def far_agent(self, aid):
        """别的电脑上的 Agent：上次汇总时它的信息（名字、底座、模型……），没有返回 None。"""
        for mid, s in list(self.pf.peers.cache.items()):
            if "|" in mid:
                continue
            for x in s.get("agents") or []:
                if x.get("id") == aid:
                    return x
        return None

    def known_name(self, aid):
        """Agent 的名字，别的电脑上的也算；已经删掉的、不认识的是 None。"""
        a = agents.get(aid)
        if a:
            return a["name"]
        for s in list(self.pf.peers.cache.values()):
            for x in s.get("agents") or []:
                if x.get("id") == aid:
                    return x.get("name")
        return None

    def _agent_name(self, aid):
        return self.known_name(aid) or "另一个 Agent"

    def _who(self, cid, by):
        """消息是谁发的：by 是 Agent 编号，ASSISTANT 是没选 Agent 的对话里的助手（ask_agent 工具，#179），没有就是用户。"""
        if not by:
            return "用户"
        if by == ASSISTANT:
            return self._name(self.pf.meta(cid), {})
        return self._agent_name(by)

    def _name(self, m, rec):
        if rec.get("type") == "mention":
            return self._agent_name(rec.get("agent"))
        a = agents.get(m.get("agent")) if m.get("agent") else None
        if a:
            return a["name"]
        # 没选 Agent 的对话（#177）：写明是对话原本的助手和它的底座。笼统写「助手」、或只写「这个对话里的 Claude」，
        # 被 @ 的 Agent 底座也是 Claude 时会当成自己说过的话
        e = self.pf._effective(m, m)
        return f"对话原本的助手（{registry.base_name(e['base'])}" + (f" · {e['model']}" if e.get("model") else "") + "）"

    @staticmethod
    def public_question(r):
        # 网页引用可能在开头，也可能夹在多段批注中。转发时只保留用户自己写的部分。
        text = "\n".join(l for l in (r.get("text") or "").splitlines() if not l.lstrip().startswith(">")).strip()
        files = [f["path"] for f in r.get("files") or [] if f.get("path")]
        return "\n".join(([text] if text else []) + [f"（用户附件：{path}）" for path in files])

    @staticmethod
    def _reply_key(r):
        return r.get("id") or "answer-" + str(r.get("at"))

    def _reply_name(self, m, r):
        t = r.get("target") or {}
        name = t.get("name") or t.get("model") or self._name(m, r)
        return name + (" · " + t["effort"] if t.get("effort") else "")

    async def read_reply(self, sub, key):
        """只查当前所在对话的已完成回答。不能用传入的编号换群，也不返回用户原话和引用。
        群在别的电脑上（#1002）：去群那台按编号取，那台核对这个成员确实在群里。返回 (文字, 读不到的原因)。"""
        m = self.pf.meta(sub)
        if m.get("side_of") or m.get("side_at") or not key:
            return None, ""
        cid = m.get("mention_of") or sub
        if m.get("mention_machine"):
            if not m.get("mention_of") or not m.get("remote_project"):
                return None, ""
            mid = m["mention_machine"]
            d = await self._ask_far("/api/peer/reply", mid, {"chat": cid, "sub": sub, "agent": m.get("agent"), "key": key})
            if d is None:
                name = (next((x for x in self.pf.peers.machines() if x.get("id") == mid), None) or {}).get("name") or "群所在的电脑"
                return None, f"群在「{name}」上，那台现在连不上或版本较旧，读不到。"
            return d.get("text") or None, ""
        return self.find_reply(cid, key), ""

    def find_reply(self, cid, key, far=False):
        rows = self.pf.channel.logs.read(cid)
        for i, r in enumerate(rows):
            if r.get("type") not in ("answer", "mention") or r.get("by") or r.get("state", "done") != "done":
                continue
            if key == self._reply_key(r) and r.get("text"):
                files = self._turn_files(rows, i)
                where = f"，文件在「{self.pf.peers.me['name']}」上，要用时用 run_on_machine 取" if far else ""
                sent = f"\n\n这一轮发的文件（图片可以直接读取查看{where}）：\n" + "\n".join(f"- {f['name']}：{f['path']}" for f in files) if files else ""
                return self._reply_name(self.pf.meta(cid), r) + "（仅作参考）\n" + r["text"] + sent
        return None

    def reply_far(self, cid, sub, aid, key):
        """别的电脑上的群成员按编号读这个群里的回答（#1002）。只给这个群的成员，查法和本机成员一样。"""
        from . import groups
        from .platform import Problem
        m = self.pf.chats().get(cid)
        if not m or aid not in groups.known(m) or sub != self.sub(cid, aid) and not str(sub).startswith(f"m-{cid}-"):
            raise Problem("找不到这个群聊，或者它已经不在这个群里了。")
        return {"text": self.find_reply(cid, str(key or ""), far=True)}

    @staticmethod
    def _turn_files(rows, i):
        """成员这一轮发到群里的文件（记录带 sub），到它下一轮为止；和网页里画进回答卡片的是同一批。"""
        sub, out = rows[i].get("chat"), []
        if rows[i].get("type") != "mention" or not sub:
            return out
        for x in rows[i + 1:]:
            if x.get("type") == "mention" and x.get("chat") == sub:
                break
            if x.get("type") == "file" and x.get("sub") == sub and x.get("path"):
                out.append(x)
        return out

    def shared(self, cid, since, aid=None, *, main=False, exclude=None, rows=None):
        """普通群聊和临时对话。只补发用户问题，其他人的回答给出可按需读取的索引。"""
        m = self.pf.meta(cid)
        lines = []
        if rows is None:
            rows = self.pf.channel.logs.read(cid)
        # 自己写成「你」；别人和自己同名（都是 opus · medium 这种）时加「另一位」，免得把别人的回答当成自己的
        own = self._reply_name(m, {"type": "mention", "target": (self.pf.chats_view().get(aid) or {}).get("multi") or {}, "agent": aid}) if aid else None

        def label(r, mine=False):
            if mine:
                return "你"
            n = self._reply_name(m, r)
            return n + "（另一位）" if n == own else n

        to = {}   # 每条用户消息交给了谁：用户原话里不带 @ 的名字，单独写出来
        for r in rows:
            if r.get("by"):
                continue
            mine = aid and (r.get("agent") == aid or r.get("chat") == aid)
            if r.get("type") == "mention" and not r.get("report"):
                for q in [r.get("msg")] + list(r.get("joined") or []):
                    to.setdefault(q, []).append(label(r, mine))
            elif r.get("type") == "answer" and r.get("reply_to"):
                to.setdefault(r["reply_to"], []).append(label(r, main))
        for r in rows:
            # by_name：多模型群聊里成员转给别的成员的话（#1064），按它说的写进背景
            if (r.get("by") and not r.get("by_name")) or r.get("from_chat") or r.get("dispatch") or r.get("sched"):
                continue
            kind = r.get("type")
            if (r.get("done_at") or r.get("at") or 0) <= since:
                continue
            if kind == "user":
                if (exclude and r.get("id") == exclude) or (main and (r.get("call") or not (r.get("to") or r.get("multi")))):
                    continue
                if r.get("quiet") and main:
                    continue
                text = self.public_question(r)
                if text:
                    who = (r.get("person") or {}).get("name") or ("你" if aid and r.get("by_chat") == aid else r.get("by_name")) or "用户"
                    names = list(dict.fromkeys(to.get(r.get("id")) or []))
                    if r.get("at_out"):
                        text = f"（点名了不在群里的{'、'.join(self._agent_name(a) for a in r['at_out'])}）{text}"
                    lines.append(f"{who} → {'、'.join(names)}：{text}" if names else f"{who}：{text}")
            elif kind in ("answer", "mention") and not (main and kind == "answer"):
                if aid and (r.get("agent") == aid or r.get("chat") == aid):
                    continue
                if r.get("state", "done") == "done" and r.get("text"):
                    if main and r.get("report"):   # 主动交付给主对话的结果
                        lines.append(self._reply_name(m, r) + " 交付：" + r["text"][:SEEN_LIMIT])
                    else:
                        lines.append(f"〔{label(r)} 已回答，编号 {self._reply_key(r)}〕")
                elif r.get("state") == "queued":
                    lines.append(f"〔{label(r)} 正在处理〕")
        if not lines:
            return ""
        body = "\n\n".join(lines)[-CONTEXT_LIMIT:]
        return ("（群聊记录，仅作背景。「→」后面是这条消息交给了谁，交给你的写成「你」，其他名字都是别的成员，"
                "和你同名的标了「另一位」；你自己的回答不在这里列出。默认独立回答。只有用户明确要求看某份回复、评审它或接着它的成果工作时，"
                "才用 read_group_reply 读取对应编号；「你怎么看」只针对原问题。没有此工具时请用户引用。"
                "不要从其他会话搜集回复。）\n" + body + "\n\n")

    def _context(self, cid, since, aid=None):
        """侧边对话沿用查看主对话进展的语义，不带出引用。"""
        m = self.pf.meta(cid)
        lines = []
        for r in self.pf.channel.logs.read(cid):
            # @ 的回答在记录里沿用排上队的时间（同一个 id 合并），按答完的时间算：先排队、在 since 之后才答完的也要带（#867）
            when = max(r.get("at", 0), r.get("done_at") or 0) if r.get("type") == "mention" else r.get("at", 0)
            if when <= since or not (r.get("text") or "").strip():
                continue
            if r.get("multi"):
                continue
            if aid and (r.get("by") == aid or (r.get("type") == "mention" and r.get("agent") == aid)):
                continue
            if r.get("type") == "user":
                lines.append(f"{(r.get('person') or {}).get('name') or self._who(cid, r.get('by'))}：{self.public_question(r)}")
            elif r.get("type") == "answer" or (r.get("type") == "mention" and r.get("state") == "done"):
                lines.append(f"{self._name(m, r)}：{r['text']}")
            elif r.get("type") == "chatlog":
                lines.append(f"{self._name(m, r)}发了一份聊天记录：\n{r['text']}")
            elif r.get("type") == "appcard":
                lines.append(f"{self._name(m, r)}发了一张应用卡片：\n{r['text']}")
        text = "\n\n".join(lines)
        return text[-CONTEXT_LIMIT:] if len(text) > CONTEXT_LIMIT else text

    def _ensure(self, cid, aid, cwd, title, side=False):
        sub = self._active(cid, aid)
        self.pf.store.deleted.discard(sub)
        chats = self.pf.chats()
        if sub not in chats:
            chats[sub] = {"type": "p2p", "agent": aid, "mention_of": cid, "cwd": cwd, "title": title,
                          "created": registry.now(), "last_active": registry.now(), "seen_upto": 0,
                          **({"side_at": True} if side else {})}
            self.pf.store.write(chats)
        return sub

    async def send(self, cid, text, to, files=(), by=None, depth=0, person=None, quiet=False, mark=None, call_main=False, back=None,
                   outside=(), free=False, logged=None, history=None, others=()):
        """在主循环里调。by：是对话里的助手自己 @ 的（ask_agent 工具），不是用户。
        depth：被 @ 的人是第几层派出来的（#179），交给它的任务带上，它再往下派时按这个拦。
        back：交回问题的回答（handback，#867），交给它的话换成这段，没人等它的回答。
        call_main：群主也收这条；outside：同时点名的、不在群里的 Agent（#957），它们收不到，由群主看要不要找。
        free：个人空间群聊的自由讨论（#1102），没 @ 谁的话交给每个人，各自决定回不回；不开独立工作区。
        logged：这句话已经记过了（同时 @ 了临时 Agent，由 multichat 记的，#1124），history 是记它之前的记录，others 是一起回答的临时 Agent。"""
        from . import groups
        m = self.pf.meta(cid)
        to = [a for a in dict.fromkeys(to or []) if a != m.get("agent")]
        me = self.pf.peers.me["id"]
        home = {}
        for a in to:
            home[a] = me if agents.get(a) else await asyncio.to_thread(self.pf.peers.agent_home, a)
        to = [a for a in to if home[a]]
        from .platform import Problem
        if not to:
            raise Problem("找不到要 @ 的 Agent。")
        if person and person["id"] != OWNER and any(home[a] != me for a in to):   # 访客的权限带不到别的电脑上（#419）
            raise Problem("群里的访客只能 @ 这台电脑上的 Agent。")
        from . import commands
        if not by and commands.is_translate(text) and any(home[a] != me for a in to):
            raise Problem("它在别的电脑上，不能单独开关。直接在群里发 /cn2en 对所有成员生效，或者后面写上底座的名字。")
        side = m.get("side_of")               # 侧边对话里 @（#290）：被 @ 的只读，带上主对话的内容，不拉进群
        if side:
            for a in to:
                caps = (self.pf.peers.cache.get(home[a]) or {}).get("caps") or []
                if home[a] != me and "side_at" not in caps:
                    raise Problem(f"{self._agent_name(a)}所在的电脑要升级 ccim 后，才能在侧边对话里 @ 它。")
        elif m.get("agent"):                  # 找不在群里的来帮忙：回答照样在这个对话里，不算进群（#957），进群只能拉
            groups.note_asked(self.pf, cid, [a for a in to if a not in groups.members(m)])
        view = self.pf.chat_view(cid)
        from .bridge import QUEUE
        head = re.match(r"(?:>[^\n]*\n)*\s*", text).end()   # 网页的引用拼在最前面，跳过它再认
        q = None if by or side else QUEUE.match(text[head:])
        plain = text[:head] + text[head + q.end():] if q else text
        mid = logged["id"] if logged else "u-" + uuid.uuid4().hex[:10]
        shown = [{"name": f["name"], "size": f.get("size"), "path": os.path.realpath(f["key"])} for f in files]
        force = not by and re.match(r"^/worktree(?:\s+|$)", plain[head:], re.I)
        local = [a for a in to if home[a] == me]
        if force:
            if side or person or len(local) != len(to):
                raise Problem("/worktree 只支持本机的普通对话。")
            plain = plain[:head] + plain[head + force.end():]
            if not plain.strip() and not files:
                raise Problem("请在 /worktree 后写下任务。")
        spaces = {}
        if not (side or by or person or free) and (force or len(local) + call_main > 1):
            spaces = await self.workspaces(cid, local, view.get("dir"), bool(force), main=call_main)
            if spaces:
                chats = self.pf.chats()
                if cid not in chats:
                    raise Problem("对话已删除。")
                for a, (sub, data) in spaces.items():
                    data["title"] = m.get("title") or plain[:30]
                    chats[sub] = data
                    chats[cid].setdefault("work_members", {})[a] = sub
                self.pf.store.write(chats)
        # 之前的内容在记下这条消息之前取，不把它自己算进去
        upto = _upto(m)
        log = self.pf.channel.logs
        history = history if logged else log.read(cid) if not side else []
        ctx, first = {}, {}
        for aid in to:
            if not side:                      # 分叉出来的群里第一次 @ 它（#855）：可能改它看到哪，要在取之前的内容前面
                first[aid] = multichat.member_first(self.pf, cid, aid, history, aid in spaces)
            seen = 0 if aid in spaces else upto.get(aid) or _seen(self.pf.chats().get(self._active(cid, aid)))
            ctx[aid] = self._context(cid, seen, aid) if side else self.shared(cid, seen, aid, rows=history)
        user = logged or log.append(cid, {"type": "user", "id": mid, "text": text, "files": shown, "to": to,
                                **({"by": by} if by else {}), **({"person": person} if person else {}),   # 多人群聊里谁说的（#419）
                                **({"call": True} if call_main else {}),
                                **({"quiet": True} if quiet else {}), **({"free": True} if free else {}),
                                **(mark or {})})   # mark：动态里 @ 的（#537）
        if not logged:
            self.pf.channel._emit(cid, user)
        att = "".join(f"\n（附件：{f['key']}）" for f in files)
        text = plain
        chats = self.pf.chats()
        if cid in chats:
            chats[cid]["last_active"] = registry.now()
            if not chats[cid].get("title"):
                chats[cid]["title"] = text[:30] or "新对话"
            self.pf.store.write(chats)
        title = (chats.get(cid) or m).get("title") or "新对话"
        chats = self.pf.chats()
        if cid in chats:                      # 各人看到哪了
            chats[cid]["ctx_upto"] = dict(_upto(chats[cid]), **{aid: user["at"] for aid in to})
            self.pf.store.write(chats)
        if not (by or side or q or files or head or call_main or logged) and len(to) == 1 and home[to[0]] == me and re.match(r"/\S", text):
            rid = await self._command(cid, to[0], mid, text, view.get("dir"), title, person)
            if rid:                           # 斜杠命令（#794）：按这个成员自己的对话执行，结果回到群里
                return {"id": mid, "rids": [rid]}
        main = self._main_ctx(cid, m, to) if side else {}
        words = None                          # 要译成英文的话（#973）：几个成员共用，只译一次
        rids = []
        for aid in to:
            sub = self._active(cid, aid)
            also = [self._agent_name(a) for a in to if a != aid] + list(others)   # 同时 @ 了别人（#331）：话里分了工的只做自己那份
            if call_main and not (mark or {}).get("call_auto"):
                also.insert(0, self._agent_name(m["agent"]) if m.get("agent") else "当前对话的助手")
            also = FREE_NOTE if free else (f"（这条同时 @ 了{'、'.join(also)}，你们是同时回答的，看不到彼此这一轮的回答：话里给各人分了工的，只做点到你的那份；"
                    f"没分工的，各自完整回答。要问他们、要他们回答的，用 ask_agent 问，回答里写 @ 对方收不到）"
                    if also else "")
            if also and not (side or by or person or free):
                also += ("（若用户明确要求先后协作，上游完成后用 ask_agent 把成果和分工交给下游；"
                         "下游收到成果后再执行。独立提问不要互相转交。）")
            if outside:
                also += (f"（这条还点名了{'、'.join(self._agent_name(a) for a in outside)}，不在群里、收不到，"
                         f"和它们有关的部分由{self._agent_name(m.get('agent'))}处理，你只做自己的）")
            if side:
                prompt = main[aid] + (f"（侧边对话里之前的内容，每段开头写的是谁说的，都不是你；「对话原本的助手」也不是你；你自己说过的在你的记忆里）\n{ctx[aid]}\n\n"
                                      if ctx[aid] else "") + f"[用户在侧边对话里 @ 了你]{also} {text}{att}"
            else:
                from . import people
                if first[aid]:
                    multichat.member_used(self.pf, cid, aid)
                prompt = first[aid] + groups.note_prefix(self.pf, cid, aid) + (people.note(self.pf, cid) if person else "") + \
                    (f"（下面是这个对话之前的内容，供参考。你是「{self._agent_name(aid)}」，每段开头写的是谁说的，都不是你；"
                     f"「对话原本的助手」是这个对话自己的会话，也不是你；你自己在这个对话里说过的在你的记忆里，没再列出来）\n{ctx[aid]}\n\n" if ctx[aid] else "") + \
                    (back or f"[{(person or {}).get('name') or self._who(cid, by)}在对话里 @ 了你]{also}{AT_HINT if by else ''} {text}{att}")
                if person:                    # 多人群聊（#419）：这一轮按 @ 它的人的权限跑
                    from .session import Speaker
                    prompt = Speaker(prompt, people.fence_for(self.pf, cid, person["id"]))
            workspace = self.pf.chats().get(sub) or {}
            branch = workspace.get("work_branch")
            tr = not by and self._tr_on(cid, aid, sub, bool(person))
            if workspace.get("work_root") and not person:
                if branch:
                    prompt = f"（已为你创建独立工作区，分支 {branch}。仅在当前副本中开发，保留改动，不合入原目录。）\n" + prompt
                else:
                    prompt = f"（并行任务。只从 {workspace['work_root']} 读取原材料，产出写在当前独立目录。）\n" + prompt
            if tr:
                words = words or translate.Want(text.strip(), mid, cid, self._last_said(cid))
                prompt = translate.said(prompt, text, app={"on": True}, same=words)
            if not (by or side or q) and home[aid] == me:
                into = await self._inject(cid, aid, mid, prompt, text, user["at"], depth, shown)
                if into:
                    rids.append(into)
                    continue
            rid = f"{mid}:{aid}"
            rids.append(rid)
            self.running.add(rid)
            self.where[rid] = (cid, aid, sub)
            remote = home[aid] != me
            self.pf.channel._emit(cid, log.append(cid, {"type": "mention", "id": rid, "msg": mid, "agent": aid,
                                                        "chat": sub, "state": "queued", **({"by": by} if by else {}),
                                                        **({"work_branch": branch} if branch else {}),
                                                        **({"machine": home[aid]} if remote else {})}))
            if remote:                        # 在别的电脑上：交给那台电脑开子对话
                t = asyncio.create_task(self._run_remote(cid, rid, sub, prompt, home[aid], aid, title, text, depth, bool(side)))
            else:
                self._ensure(cid, aid, view.get("dir"), title, bool(side))
                t = asyncio.create_task(self._run(cid, rid, sub, prompt, user["at"], text, depth, by=by, files=shown))
            self.pf.background.add(t)
            t.add_done_callback(self.pf.background.discard)
            if by and not back:
                self.waiters[rid] = asyncio.get_running_loop().create_future()
                self.asker[rid] = by
        if call_main:
            names = [self._agent_name(a) for a in to] + list(others)
            auto = (mark or {}).get("call_auto")   # 用户没 @ 群主，只因为点了不在群里的才交给它
            self.call_main(cid, mid, text if force else user["text"], files, () if auto or free else names, (person or {}).get("id"),
                           FREE_NOTE if free else self.outside_note(m, outside, names if auto else (), also=not auto) if outside else "")
        return {"id": mid, "rids": rids}

    def outside_note(self, m, outside, answering=(), also=False):
        """用户点了不在群里的 Agent（#957）：告诉群主点了谁，由它看要不要找。answering：同时 @ 了、会自己回答的群成员；
        also：群主自己也被 @ 了。"""
        from . import jobs
        who = "、".join(self._agent_name(a) for a in outside)
        task = jobs.can_dispatch(m)           # 派不了任务的对话（任务对话里、访客的）照旧用 ask_agent
        tool = "start_work 派给它（agent 写它的名字）" if task else "ask_agent 转给它"
        return ((f"（用户这条还 @ 了{who}，" if answering or also else f"（用户这条 @ 的是{who}，")
                + "但它不在这个对话里、收不到，所以交到了你这里。"
                + (f"{'、'.join(answering)}也收到了，会自己回答，你只管和{who}有关的部分。" if answering else "")
                + f"用户想让{who}做的、问{who}的，用 {tool}，写清来龙去脉和要做什么，不要自己替它做，哪怕你也会；"
                + ("接着之前派给它的那件事说的，写上任务编号（task）；" if task else "") +
                  f"只是提到{who}、没有要它做什么的，才由你直接处理。）")

    def call_main(self, cid, mid, text, files, names, who=None, more=""):
        # 复用主会话和同一条用户消息，成员各自的任务已提交，互不等待。
        note = (f"（这条同时 @ 了{'、'.join(names)}，有分工时只做自己的部分，没分工时各自独立回答。）" if names else "") + more
        self.pf.bg(self.pf.send(cid, text, files, who=who, call=True, logged=mid, hidden=note))

    def _last_said(self, cid):
        """群里最近一条回答的结尾：译用户的话时用来看懂「这个」指什么。代码块不带。"""
        r = next((r for r in reversed(self.pf.channel.logs.read(cid)) if r.get("type") in ("answer", "mention") and r.get("text")), None)
        return translate.FENCE.sub("", r["text"]).strip()[-800:] if r else ""

    def _told_far(self, cid, aids):
        chats = self.pf.chats()
        if cid in chats:
            chats[cid]["tr_far"] = aids
            self.pf.store.write(chats)

    def _tr_on(self, cid, aid, sub=None, crowd=False):
        """群里这个成员开没开中英翻译（#973）：它自己的 /cn2en > 群聊的 > 账号的设置。
        crowd：几个人的群聊，各人设置不一样，只看群里有没有用命令打开。"""
        chats = self.pf.chats()
        own = self.pf.app_translate(sub if sub in chats else cid)
        if crowd and own is None:
            return False
        base = (agents.get(aid) or self.far_agent(aid) or {}).get("base") or "claude"
        return translate.on(share.chat_owner(self.pf, cid), base, own)

    def _read_zh(self, cid, upd, sub, last=None):
        """成员的回答是英文：先照原文放进群里，译好了再换上，和主 Agent 的回答一样。返回要不要译。"""
        from . import people
        if upd.get("state") != "done" or upd.get("multi") or not translate.english(upd.get("text") or "") \
                or not self._tr_on(cid, upd.get("agent"), sub, cid in people.visible_map(self.pf)):
            return False
        upd.update(tid="a-" + uuid.uuid4().hex[:10], tr={"wait": True})
        if any((last or {}).get("said_zh") or []):
            upd["said_zh"] = last["said_zh"]
        return True

    async def _command(self, cid, aid, mid, text, cwd, title, person):
        """@ 一个成员发的是它认识的斜杠命令：在它的对话上执行，回复记成这条 @ 的回答；不认识的返回 None，照常交给它。"""
        from . import commands
        sub = self._ensure(cid, aid, cwd, title)
        b = self.pf._bridge(sub)
        chat = b.chat(sub, "p2p")
        out = []

        async def say(s):
            out.append(s)
        sender = b.owner() if not person or person["id"] == OWNER else person["id"]
        if not await commands.handle(b, chat, text.strip(), None, sender, say=say):
            return None
        rid = f"{mid}:{aid}"
        self._settle(cid, {"type": "mention", "id": rid, "msg": mid, "agent": aid, "chat": sub, "state": "done",
                           "text": "\n\n".join(out), "steps": [], "done_at": time.time()})
        return rid

    def _chat(self, sub):
        for b in self.pf.bridges.values():
            if sub in b.chats:
                return b.chats[sub]
        return None

    async def _inject(self, cid, aid, mid, prompt, text, upto, depth, files=()):
        """成员正在做这个对话交给它的活：这条补充进它这一轮（#304），回答合在那一条里。
        补上了返回那条 mention 的 id；它没在做（或刚好做完）返回 None，照常排队。"""
        sub = self._active(cid, aid)
        c = self._chat(sub)
        rid = next((r for r, (s, t) in self.tasks.items() if s == sub and c and c.current and c.current[0] is t), None)
        if not rid:
            return None
        from .progress import short
        from .session import Task
        task = translate.carry(Task(self.pf.doc_word_note(sub) + prompt if isinstance(prompt, str) else prompt), prompt)   # 来晚了、Claude 没接着处理时会单独排一轮，到时候按它自己的回答记；还在 Word 里开着的文档（#515）
        if hasattr(prompt, "fence"):          # 多人群聊（#419）：权限不一样的不补进去（Chat.inject 会拒），照常排队
            task.fence = prompt.fence
        task.depth = depth
        task.group = cid
        if not await c.inject(task):
            return None
        if c.turn and c.turn.steps:           # 进度里写用户的原话，不写拼上去的之前的内容
            c.turn.steps[-1] = "收到补充：" + short(text, 40)
        self.joined.setdefault(rid, []).append((mid, aid, task, text))
        owed.edit(self.pf, sub, "ats", rid, lambda e: e.setdefault("more", []).append(text))
        chats = self.pf.chats()
        if sub in chats:
            chats[sub]["seen_upto"] = upto
            self.pf.store.write(chats)
        log = self.pf.channel.logs
        self.pf.channel._emit(sub, log.append(sub, {"type": "user", "text": text, "files": list(files), "from_chat": cid}))
        self.pf.channel._emit(cid, log.append(cid, {"type": "mention", "id": rid, "joined": [j[0] for j in self.joined[rid]]}))
        return rid

    def awake(self, sub):
        """群成员的会话自己开了一轮（后台任务做完，#873）：这一轮也属于群聊，和群里 @ 它的那一轮一样登记、显示、能停。
        群在这台电脑上：群里记一条它的回答（前面没有用户消息）；群在别的电脑上：告诉那台，由那台来取结果。
        返回这一轮的 Task（session 用它当这一轮，做完 finish）；不是群成员的会话返回 None。在主循环里调。"""
        from .session import Task
        chats = self.pf.chats()
        m = chats.get(sub) or {}
        cid, aid = m.get("mention_of"), m.get("agent")
        if not cid or not aid or m.get("side_at"):
            return None
        task = Task("")
        task.group = cid
        if cid in chats:
            rid = f"u-{uuid.uuid4().hex[:10]}:{aid}"
            extra = {"msg": rid.split(":")[0], "agent": aid, "chat": sub, "report": True, "auto": True}
            self.running.add(rid)
            self.where[rid] = (cid, aid, sub)
            self.pf.channel._emit(cid, self.pf.channel.logs.append(cid, dict(extra, type="mention", id=rid, state="queued")))
            t = asyncio.create_task(self._run(cid, rid, sub, None, None, "", extra=extra, task=task))
        elif m.get("remote_project") and m.get("mention_machine"):
            self._far_turn(sub, task)
            return task
        else:
            return None
        self.pf.background.add(t)
        t.add_done_callback(self.pf.background.discard)
        return task

    def _far_turn(self, sub, task):
        """群在别的电脑上的群成员这边有一轮不是群里 @ 来的（自己开的、派出去的任务做完来汇报，#873、#875）：
        记个编号，告诉群那台，由那台在群里记一条它的回答、来取进度和结果。"""
        m = self.pf.chats().get(sub) or {}
        token = self.pf.peer_watch(sub, task)
        t = asyncio.create_task(self._tell_far("/api/peer/awake", m["mention_machine"],
                                               {"chat": m["mention_of"], "sub": sub, "agent": m.get("agent"), "token": token}))
        self.pf.background.add(t)
        t.add_done_callback(self.pf.background.discard)

    def report_far(self, sub, prompt):
        """群在别的电脑上的群成员派出去的任务做完了（#875）：交回它在群里的会话跑一轮汇报，这一轮照 _far_turn 交给群那台。"""
        from .session import Task
        m = self.pf.chats().get(sub) or {}
        if not m.get("mention_of") or not m.get("mention_machine"):
            return
        task = Task(prompt)
        task.group = m["mention_of"]
        task.depth = 1
        self.pf._bridge(sub).chat(sub, "p2p").submit(task)
        self._far_turn(sub, task)

    WORK_STATES = ("working", "done", "error", "stopped", "lost")

    def work_far(self, cid, sub, aid, card, mid):
        """别的电脑上的群成员开了任务、任务状态变了（#875）：群里放（更新）那张任务卡片，点了去那台电脑打开任务对话。"""
        from . import groups
        from .platform import Problem
        m = self.pf.chats().get(cid)
        if not m or aid not in groups.known(m):
            raise Problem("找不到这个群聊，或者它已经不在这个群里了。")
        card = card if isinstance(card, dict) else {}
        wid, chat, state = str(card.get("id") or ""), str(card.get("chat") or ""), card.get("state")
        if not re.fullmatch(r"k-[0-9a-f]{10}", wid) or not re.fullmatch(r"w-[\w-]+", chat) or state not in self.WORK_STATES:
            raise Problem("任务卡片不对。")
        rec = {"type": "work", "id": wid, "chat": chat, "agent": aid, "title": str(card.get("title") or "新任务")[:60],
               "state": state, "machine": mid, "sub": sub}
        if state != "working":
            rec["done_at"] = time.time()
        self.pf.channel._emit(cid, self.pf.channel.logs.append(cid, rec))
        return {}

    async def _tell_far(self, path, mid, payload):
        """告诉群所在的电脑这边群成员的事（#873）。那台离线或是旧版本：照旧只记在这边的子会话里。"""
        import json
        from .peers import Offline
        try:
            status, _, data = await asyncio.to_thread(self.pf.peers.forward, mid, "POST", path,
                                                      json.dumps(dict(payload, machine=self.pf.peers.me["id"])).encode(),
                                                      {"Content-Type": "application/json"})
        except Offline:
            return False
        if status != 200:
            log.info("群所在的电脑没接 %s（%s）", path, status)
        return status == 200

    async def _ask_far(self, path, mid, payload):
        """问群所在的电脑要东西，返回它给的 JSON；那台离线、旧版本、报错都返回 None。"""
        import json
        from .peers import Offline
        try:
            status, _, data = await asyncio.to_thread(self.pf.peers.forward, mid, "POST", path,
                                                      json.dumps(dict(payload, machine=self.pf.peers.me["id"])).encode(),
                                                      {"Content-Type": "application/json"})
        except Offline:
            return None
        if status != 200:
            log.info("群所在的电脑没接 %s（%s）", path, status)
            return None
        try:
            d = json.loads(data or b"{}")
        except ValueError:
            return None
        return d if isinstance(d, dict) else None

    async def awake_far(self, cid, sub, aid, mid, token):
        """别的电脑上的群成员自己开了一轮（#873）：群里记一条它的回答，照跨电脑 @ 它的取法去那台取进度和结果。"""
        from . import groups
        m = self.pf.chats().get(cid)
        if not m or aid not in groups.known(m) or sub != self.sub(cid, aid) and not str(sub).startswith(f"m-{cid}-"):
            from .platform import Problem
            raise Problem("找不到这个群聊，或者它已经不在这个群里了。")
        rid = f"u-{uuid.uuid4().hex[:10]}:{aid}"
        extra = {"msg": rid.split(":")[0], "agent": aid, "chat": sub, "report": True, "auto": True, "machine": mid}
        self.running.add(rid)
        self.where[rid] = (cid, aid, sub)
        self.pf.channel._emit(cid, self.pf.channel.logs.append(cid, dict(extra, type="mention", id=rid, state="queued")))
        t = asyncio.create_task(self._run_remote(cid, rid, sub, None, mid, aid, "", "", token=token, extra=extra))
        self.pf.background.add(t)
        t.add_done_callback(self.pf.background.discard)
        return {"rid": rid}

    def note_far(self, cid, sub, aid, text, mid):
        """别的电脑上的群成员这一轮之外的通知（重启后的说明等，#873）：记到群里，和本机成员的一样（#869）。"""
        from . import groups
        m = self.pf.chats().get(cid)
        if not m or aid not in groups.known(m):
            from .platform import Problem
            raise Problem("找不到这个群聊，或者它已经不在这个群里了。")
        self.pf.channel._emit(cid, self.pf.channel.logs.append(cid, {"type": "note", "text": str(text or ""), "sub": sub,
                                                                     "agent": aid, "machine": mid}))
        return {}

    def card_far(self, cid, sub, aid, card, mid):
        """别的电脑上的群成员这一轮弹的确认卡片（#890）：群里放一份，记下是哪台电脑、哪个子会话的，
        网页里点按钮直接交给那台处理；同一张卡片再来就是更新。群里还有别的真人时不放（和本机的 #601 一样）。"""
        from . import groups, people
        m = self.pf.chats().get(cid)
        if not m or aid not in groups.known(m):
            from .platform import Problem
            raise Problem("找不到这个群聊，或者它已经不在这个群里了。")
        if people.visible_map(self.pf).get(cid) or not isinstance(card, dict) or not str(card.get("id") or "").startswith("card-"):
            return {}
        rec = {k: v for k, v in card.items() if k not in ("type", "sub", "machine")}
        self.pf.channel._emit(cid, self.pf.channel.logs.append(cid, dict(rec, type="card", sub=sub, machine=mid)))
        return {}

    def resumed(self, sub, task, rid):
        """群成员的对话被重启打断（或者重启后等到额度刷新），task 是接着做的那一轮（#825、#1169）：
        群里 rid 那条改回干活中，等这一轮的结果。"""
        cid = (self.pf.chats().get(sub) or {}).get("mention_of")
        e = owed.get(self.pf, sub, "ats", rid) or {}
        task.job = rid
        task.group = cid                      # 这一轮发的东西群里也记（#409）
        task.depth = e.get("depth") or 0
        if "fence" in e:                      # 多人群聊（#419）：还按当时 @ 它的人的权限跑
            task.fence = e["fence"]
        self.running.add(rid)
        self.where[rid] = (cid, self.pf.chats()[sub].get("agent"), sub)
        if not e.get("paused"):               # 停在额度上的照旧写着几点继续，轮到它再清
            self.pf.channel._emit(cid, self.pf.channel.logs.append(cid, {"type": "mention", "id": rid, "state": "queued",
                                                                         "text": "", "done_at": None, "limit": None}))
        t = asyncio.create_task(self._run(cid, rid, sub, None, None, e.get("text") or "", extra=e.get("extra"), task=task))
        self.pf.background.add(t)
        t.add_done_callback(self.pf.background.discard)

    def left(self, sub):
        """群成员的这个对话里，重启前群里 @ 它、还没答完的：[(记录, 怎么把接着做的那一轮交给它)]，顺序见 owed.left。"""
        m = self.pf.chats().get(sub) or {}
        if m.get("mention_of") not in self.pf.chats():
            return []
        todo = owed.left(self.pf, sub, "ats", self.running) if "ats" in m else self._left_old(sub, m["mention_of"])
        return [(e, lambda task, rid=rid: self.resumed(sub, task, rid)) for rid, e in todo]

    def _left_old(self, sub, cid):
        """升级前留下的，没按编号记：从群里的记录找。上一条答完之后、重启时还没完的几条里，最早的那条当作被打断的，后面的照原话去做。"""
        from . import board
        if board.summary(self.pf.channel.logs, sub).get("direct"):   # 断的是用户在它对话里直接说的那一轮
            return []
        rows, tail = self.pf.channel.logs.read(cid), []
        for r in reversed(rows):
            if r.get("type") == "mention" and r.get("chat") == sub:
                if r.get("state") not in ("queued", "stopped", "lost"):
                    break
                tail.insert(0, r)
        tail = [r for r in tail if r["id"] not in self.running]
        now = time.time()
        hot = [r for r in tail if r["state"] == "queued" or r["state"] == "lost" and now - (r.get("done_at") or 0) < 900]
        said = {r.get("id"): r.get("text") or "" for r in rows if r.get("type") == "user"}
        out = []
        for r in hot or tail[-1:]:
            text = said.get(r.get("msg"), "")
            if out and not text:
                continue
            out.append((r["id"], {"start": r.get("at"), "prompt": f"[用户在对话里 @ 了你] {text}" if text else "", "text": text,
                                  "turns": [] if out else [[r.get("at") or 0, None]]}))
        return out

    def give_up(self, sub, every=False):
        """重启前没答完、没人接着做的：群里记成没做完。every：还能接着做的也算（Agent 删掉了）。"""
        cid = (self.pf.chats().get(sub) or {}).get("mention_of")
        for rid, e in owed.left(self.pf, sub, "ats", self.running):
            if every or not owed.can_go_on(e):
                owed.drop(self.pf, sub, "ats", rid)
                if cid in self.pf.chats():
                    self.pf.channel._emit(cid, self.pf.channel.logs.append(cid, {"type": "mention", "id": rid, "state": "lost",
                                                                                 "done_at": time.time(), "limit": None}))

    def _watch(self, cid, rid, sub, task):
        """按编号记着这条：轮到它、停在额度上。返回记着「什么时候轮到它」的那份，没轮到过是 None。"""
        mark = {"went": None}

        def on_turn(t):
            self.tasks[rid] = (sub, t)        # 接着做的可能换了一段话
            mark["went"] = time.time()
            was = (owed.get(self.pf, sub, "ats", rid) or {}).get("paused")
            owed.edit(self.pf, sub, "ats", rid, owed.began)
            if was and cid in self.pf.chats():
                self.pf.channel._emit(cid, self.pf.channel.logs.append(cid, {"type": "mention", "id": rid, "limit": None}))

        def on_limit(until, snap=None):
            owed.edit(self.pf, sub, "ats", rid, owed.paused)
            self._limited(cid, rid, until, snap)
        task.job, task.on_turn, task.on_limit = rid, on_turn, on_limit
        self.tasks[rid] = (sub, task)
        return mark

    def _unjoin(self, cid, rid, sub):
        """那一轮做完了：补充进去、却被单独排成一轮的，改成自己的一条回答。"""
        left = self.joined.pop(rid, [])
        c = self._chat(sub)
        alone = [j for j in left if j[2].future.done() or c and (c.current and c.current[0] is j[2]
                                                                  or any(i[0] is j[2] for i in c.queue._queue))]
        if not alone:
            return
        log = self.pf.channel.logs
        self.pf.channel._emit(cid, log.append(cid, {"type": "mention", "id": rid,
                                                    "joined": [j[0] for j in left if j not in alone]}))
        for mid, aid, task, text in alone:
            rid2 = f"{mid}:{aid}"
            self.running.add(rid2)
            self.where[rid2] = (cid, aid, sub)
            self.pf.channel._emit(cid, log.append(cid, {"type": "mention", "id": rid2, "msg": mid, "agent": aid,
                                                        "chat": sub, "state": "queued"}))
            t = asyncio.create_task(self._run(cid, rid2, sub, None, None, text, task=task))
            self.pf.background.add(t)
            t.add_done_callback(self.pf.background.discard)

    def _main_ctx(self, cid, m, to):
        """侧边对话里 @ 人时带上的主对话内容（#290）：每人上次之后的（第一次带最近的），群聊连成员的回答一起；
        主对话正在进行的那一轮也带上。各人看到哪记在侧边对话 meta 的 main_upto。"""
        of = m["side_of"]
        title = self.pf.chat_view(of).get("title") if of in self.pf.chats() else "主对话"
        upto = dict(m.get("main_upto") or {})
        out = {}
        for aid in to:
            body = self._context(of, upto.get(aid) or 0)
            live = self.pf.live_of(of)
            head = (f"（用户在对话「{title}」旁边开了侧边对话，在那里 @ 了你。下面是主对话{'在你上次看过之后的新' if upto.get(aid) else '最近的'}内容，"
                    f"每段开头写的是谁说的；写着「{self._agent_name(aid)}」的是你在主对话里说的，你在这里不记得）\n")
            out[aid] = head + (body or "（没有新内容）") + (f"\n\n{live}" if live else "") + "\n\n" if body or live or not upto.get(aid) else ""
        rows = self.pf.channel.logs.read(of)
        at = max([r.get("at", 0) for r in rows] or [0])
        chats = self.pf.chats()
        if cid in chats:
            chats[cid]["main_upto"] = dict(upto, **{aid: at for aid in to})
            self.pf.store.write(chats)
        return out

    def report(self, cid, aid, prompt, extra):
        """侧边对话里被 @ 的 Agent 派出去的活做完了（#290）：把结果作为新的一轮交回它在侧边对话里的会话，
        由它自己在侧边栏里汇报（记录是一条 mention，report 标着，前面没有用户消息）。extra 合进这条记录（附上的文件）。在主循环里调。"""
        sub = self._active(cid, aid)
        if cid not in self.pf.chats() or sub not in self.pf.chats():
            return
        rid = f"r-{uuid.uuid4().hex[:10]}:{aid}"
        self.running.add(rid)
        self.where[rid] = (cid, aid, sub)
        rec = self.pf.channel.logs.append(cid, {"type": "mention", "id": rid, "msg": rid.split(":")[0], "agent": aid,
                                                "chat": sub, "state": "queued", "report": True})
        self.pf.channel._emit(cid, rec)
        t = asyncio.create_task(self._run(cid, rid, sub, prompt, rec["at"], "（派出去的活有结果了）", 1, dict(extra, report=True)))
        self.pf.background.add(t)
        t.add_done_callback(self.pf.background.discard)

    def member_subs(self, cid):
        """本机上这个群聊里各成员的子会话（不含侧边对话里被 @ 的）。"""
        chats = self.pf.chats()
        owner = (chats.get(cid) or {}).get("agent")
        return [s for s, x in chats.items() if x.get("mention_of") == cid and not x.get("side_at")
                and x.get("agent") and x.get("agent") != owner]

    def _perm_chat(self, cid):
        try:
            c = self.pf._bridge(cid).chat(cid, "p2p")
        except Exception:                     # Agent 删掉了、对话不在了：不管它
            return None
        return c if c is not None and getattr(c, "agent", "") == "claude" and c.perm_ok() else None

    async def sync_perm(self, cid, sub):
        """群聊的权限管所有成员（#855）：子会话的权限跟群聊一致。Codex 等没有这个开关的成员不变。"""
        g = self.pf.chats().get(cid)
        if g is None:
            return
        c = self._perm_chat(sub)
        if c is None:
            return
        perm = g.get("perm") if g.get("perm") in ("ask", "free") else None
        once = g.get("perm_once") is not False
        if c.perm != perm or c.perm_once != once:
            await c.set_perm(perm=perm, once=once)

    async def _round_end(self, cid, rid):
        """群聊权限选了「这一轮做完切回自动」：只 @ 了成员、群主没开口时，这一轮最后一个做完的成员把群聊切回自动。"""
        g = self.pf.chats().get(cid) or {}
        if not g.get("perm") or g.get("perm_once") is False or g.get("busy"):
            return
        if any(c == cid and r != rid and r in self.running for r, (c, _, _) in self.where.items()):
            return
        c = self._perm_chat(cid)
        if c is not None:
            await c.set_perm(perm=None)

    def member_ctx(self, cid, m):
        """群里各成员的上下文占用（#183）：主对话 meta 里记的 member_ctx 和本机子对话里的，取新的那份。"""
        if not m.get("members"):
            return {}
        chats, got = self.pf.chats(), m.get("member_ctx") or {}
        out = {aid: _newer(got.get(aid), (chats.get(self._active(cid, aid)) or {}).get("ctx"))
               for aid in m.get("members") or [] if aid != m.get("agent")}
        return {k: v for k, v in out.items() if v}

    def got_ctx(self, cid, aid, ctx, sub):
        """成员的占用是答完之后才取到的（#939），比它的回答晚到：取到了再记到群里，开着群聊的网页跟着更新（#964）。"""
        chats = self.pf.chats()
        g = chats.get(cid)
        if not g or not ctx or aid not in (g.get("members") or []) or self._active(cid, aid) != sub:
            return
        old = (g.get("member_ctx") or {}).get(aid)
        if old == ctx or _newer(old, ctx) != ctx:
            return
        g.setdefault("member_ctx", {})[aid] = ctx
        self.pf.store.write(chats)
        self.pf.channel._emit(sub, {"type": "ctx", "ctx": ctx, "of": cid, "by": aid})

    async def _far_ctx(self, cid, aid, mid, sub):
        """别的电脑上的成员：答完过一会儿去那台取它这一轮的占用。取不到就留着原来的，下次答完再取。"""
        import json
        for wait in FAR_CTX_WAITS:
            await asyncio.sleep(wait)
            try:
                status, _, data = await asyncio.to_thread(self.pf.peers.forward, mid, "GET", f"/api/chat/sig?id={quote(sub)}")
                ctx = json.loads(data or b"{}").get("ctx") if status == 200 else None
            except Exception:
                log.info("取 %s 的上下文占用失败", sub, exc_info=True)
                return
            old = ((self.pf.chats().get(cid) or {}).get("member_ctx") or {}).get(aid)
            if ctx and ctx != old:
                self.got_ctx(cid, aid, ctx, sub)
                return

    def crew(self, cid, group=None):
        """这个群聊里被 @ 了、正在干活或排队的成员。等额度时带 limit，其他时候带 doing。"""
        for rid in [r for r in self.where if r not in self.running]:
            self.where.pop(rid, None)
        out, seen = [], set()
        for rid, (c, aid, sub) in self.where.items():
            if c == cid and aid not in seen:
                seen.add(aid)
                # 用实际子对话（可能是工作副本）判断它在执行还是等额度，保留排队关系供恢复时使用。
                m = self.pf.chats_view().get(sub) or {}
                if m.get("limit") and not m.get("busy"):
                    out.append({"agent": aid, "limit": m["limit"]})
                else:
                    steps = (self.pf.channel.progress_of.get(sub) or {}).get("steps") or [None]
                    out.append({"agent": aid, "doing": steps[-1]})
        # 重启后 where 已清空，子对话的等待状态仍在。只找这个群的本机成员，私聊单列。
        from . import groups
        if not group or not groups.known(group):
            return out
        chats = self.pf.chats_view()
        for aid in groups.known(group):
            if aid in seen:
                continue
            sub = self._active(cid, aid, chats)
            m = chats.get(sub) or {}
            if (m.get("mention_of") == cid and m.get("agent") == aid and m.get("limit") and not m.get("busy")
                    and not (m.get("archived") or m.get("side_at") or m.get("remote_project"))):
                from . import board
                if not board.summary(self.pf.channel.logs, sub).get("direct"):
                    out.append({"agent": aid, "limit": m["limit"]})
                    seen.add(aid)
        return out

    def busy(self, cid, aid):
        """群 cid 里的成员 aid 手头有没有活（群里 @ 它的、排着的，或者有人在它的子对话里直接跟它聊）。"""
        if any(r in self.running and w[0] == cid and w[1] == aid for r, w in list(self.where.items())):
            return True
        sub = self._active(cid, aid)
        return any(getattr(b.chats.get(sub), "busy", False) for b in self.pf.bridges.values())

    def handback(self, cid, aid, by, name, f, depth):
        """群里的成员 aid 用 ask_agent 问了成员 by、没等（#867）：by 答完，在群里记成 by @ 它，交给它接着在群里说。
        不走 Platform.deliver：那样只进它自己的子对话，群里看不到。f 的结果是 (state, 回答)。在主循环里调（future 的回调）。"""
        if f.cancelled():
            return
        try:
            state, answer = f.result()
        except Exception as e:
            state, answer = "error", str(e)
        if state == "stopped" or cid not in self.pf.chats():   # 群里点了停止：不再接着说
            return
        from .session import _outcome
        # 回答要写在这里：群里那条回答记着 by=它，_context 当成它自己的（等着的时候是作为工具结果交给它的），不会带
        if state == "done":
            note = "回答了你的问题"
            back = (f"[你之前在群里用 ask_agent 问了{name}，它在群里回答了，回答如下。现在交给你接着在群里回应；"
                    f"这一轮不能再问别人，要说的直接写在回答里]\n\n{_outcome(name, state, answer)}")
        else:
            note = "没能回答你的问题"
            back = f"[你之前在群里用 ask_agent 问了{name}，它没有回答完，跟群里说一声]\n\n{_outcome(name, state, answer)}"
        t = asyncio.ensure_future(self.send(cid, note, [aid], by=by, depth=depth, back=back))
        self.pf.background.add(t)
        t.add_done_callback(self.pf.background.discard)

    def asked_by(self, sub, task):
        """子对话 sub 正在做的这一轮（task）是不是群里哪个 Agent 用 ask_agent 派来的：是就返回它的编号，
        这一轮的回答会自动交回给它（#488）。"""
        return next((self.asker[r] for r, (s, t) in self.tasks.items() if s == sub and t is task and r in self.asker), None)

    def _settle(self, cid, upd):
        self.asker.pop(upd["id"], None)
        if upd.get("state") == "done" and is_pass(upd.get("text")):   # 自由讨论里决定不回（#1102）：群里不显示、不算新消息
            upd.update(text="", **{"pass": True})
        chats = self.pf.chats()
        if upd.get("ctx") and upd.get("agent") and cid in chats:
            had = chats[cid].setdefault("member_ctx", {})
            had[upd["agent"]] = upd["ctx"] = _newer(had.get(upd["agent"]), upd["ctx"])
            self.pf.store.write(chats)
        if cid in self.pf.chats():
            self.pf.channel._emit(cid, self.pf.channel.logs.append(cid, upd))
            if upd.get("state") == "done" and upd.get("text") and not upd.get("pass") and getattr(self.pf.channel, "on_answer", None):
                self.pf.channel.on_answer(cid)    # 成员答完：一句话进度按它的回答写（#192）
        f = self.waiters.get(upd["id"])
        if f and not f.done():
            f.set_result(upd)
        elif f:
            self.waiters.pop(upd["id"], None)

    def _limited(self, cid, rid, until, snap=None):
        """成员额度用完、在等刷新（#563）：群里那条写上几点继续，带上停下前做过的步骤（刷新后接着做的那一轮只有后半截）。
        接着做完时 _settle 清掉 limit，步骤接在前面。"""
        from . import limits
        if cid not in self.pf.chats():
            return
        rec = {"type": "mention", "id": rid, "limit": {"until": until, "text": limits.text(until)}}
        if snap:                              # 群里那条已经记着的（之前撞上过）在前，这一轮的接在后面；重启后也还在
            rec.update(_join(self._before(cid, rid), snap))
        self.pf.channel._emit(cid, self.pf.channel.logs.append(cid, rec))

    def _before(self, cid, rid):
        """群里这条在等额度时记下的步骤（还没做完的才有）。"""
        r = next((x for x in reversed(self.pf.channel.logs.read(cid)) if x.get("type") == "mention" and x.get("id") == rid), None)
        return r if r and r.get("state") == "queued" and r.get("steps") else None

    async def _run(self, cid, rid, sub, prompt, upto, text, depth=0, extra=None, task=None, by=None, files=()):
        """task：已经交给它的（补充进去后被单独排成一轮的，#304；重启后接着做的，#825），只等结果。
        files：群里这句话带的附件，它的对话里也显示（#825）。"""
        from .session import Task
        start, last, over = time.time(), None, False
        upd = {"type": "mention", "id": rid, **(extra or {})}

        def note(task):
            """这一条欠着结果：重启后照这份接着做。重启后接着做的已经记着了。"""
            if not owed.get(self.pf, sub, "ats", rid):
                owed.put(self.pf, sub, "ats", rid, {"start": start, "prompt": str(task), "text": text, "depth": depth, "turns": [],
                                                    **({"fence": task.fence} if hasattr(task, "fence") else {}),
                                                    **({"extra": extra} if extra else {})})
            return self._watch(cid, rid, sub, task)
        try:
            if task is None:
                chats = self.pf.chats()
                if sub in chats:
                    chats[sub]["seen_upto"] = upto
                    self.pf.store.write(chats)
                b = self.pf._bridge(sub)
                chat = b.chat(sub, "p2p")
                await self.sync_perm(cid, sub)    # 按群聊当前的权限跑（#855）
                # 它的对话里只显示用户说的那句，带过去的之前的内容不重复显示
                self.pf.channel._emit(sub, self.pf.channel.logs.append(sub, {"type": "user", "text": text, "files": list(files), "from_chat": cid,
                                                                          **({"from_by": by} if by else {})}))
                task = translate.carry(Task(self.pf.doc_word_note(sub) + prompt if isinstance(prompt, str) else prompt), prompt)   # 还在 Word 里开着的文档（#515）
                if hasattr(prompt, "fence"):  # 多人群聊（#419）：按 @ 它的人的权限跑
                    task.fence = prompt.fence
                task.depth = depth
                task.group = cid              # 群里 @ 它的这一轮：发的东西群聊里也记（#409）
                task.came = None if depth or extra or by else upto   # 用户自己 @ 的：从他发出来算等了多久（#1164）
                mark = note(task)
                chat.submit(task)
            else:
                mark = note(task)
                c = self._chat(sub)
                if c and c.current and c.current[0] is task:   # 已经轮到它了：会话自己开的一轮、补充后单独排的
                    task.on_turn(task)
            state, answer = await task.future
            state = {"ok": "done"}.get(state, state)
            over = state != "done" and owed.leaving(self.pf)   # 平台要重启：不算做完，重启后接着做
            if not over:
                await self._round_end(cid, rid)
            # 没做完的也按这一轮的回答记录取步骤（#1053）：被重启打断时记下的那条（WebChannel.cut）标着 lost，
            # 群里写「没做完（ccim 重启过）」并留着步骤，接着做完时 _before 把前后两段接起来
            # 只认轮到它之后的：排着的时候前一条的回答、步骤不是它的。一直没轮到就没有
            went = mark["went"] or (start if state == "done" else None)
            last = next((r for r in reversed(self.pf.channel.logs.read(sub))
                         if r.get("type") == "answer" and went and r.get("at", 0) >= went), {})
            if over or state == "stopped" and last.get("state") == "lost":
                state = "lost"
            meta = self.pf.chats().get(sub) or {}
            upd.update(state=state, text=answer or (last.get("text") if state == "done" else "") or "",
                       agent=meta.get("agent") or sub[len(f"m-{cid}-"):],
                       ctx=meta.get("ctx"),
                       **_join(self._before(cid, rid), {"steps": last.get("steps") or [], "said": last.get("said"),
                                                        "elapsed": last.get("elapsed")}))
            if (last.get("fork") or {}).get("at"):
                # node：这份回答在它自己会话里的位置，从这里分叉用（#855）。不叫 fork：那是这个对话自己的会话，用量按它归
                upd["node"] = last["fork"]
            if meta.get("multi"):
                upd.update(ctx=None, multi=True,
                           elapsed=upd["elapsed"] or round(time.time() - start, 1))
        except Exception as e:
            upd.update(state="error", text=str(e))
        finally:
            upd["done_at"] = time.time()
            upd["limit"] = None
            self.running.discard(rid)
            self.tasks.pop(rid, None)
        if over:                              # 停在半路的先记下做到哪了；还没轮到的、停在额度上的，群里那条不动
            if mark["went"] and not (owed.get(self.pf, sub, "ats", rid) or {}).get("paused") and cid in self.pf.chats():
                self.pf.channel._emit(cid, self.pf.channel.logs.append(cid, upd))
            owed.edit(self.pf, sub, "ats", rid, owed.cut)
            return
        owed.drop(self.pf, sub, "ats", rid)
        zh = self._read_zh(cid, upd, sub, last)
        self._settle(cid, upd)
        if zh:
            self.pf.channel._read_zh(cid, upd)
        self._unjoin(cid, rid, sub)

    async def _run_remote(self, cid, rid, sub, prompt, mid, aid, title, text, depth=0, side=False, token=None, extra=None):
        """token：那台电脑已经在做的一轮（成员自己开的，#873），不用再交过去，直接去取结果。"""
        import json
        from .peers import Offline
        upd = {"type": "mention", "id": rid, **(extra or {})}
        self.tasks[rid] = ("remote", (mid, sub))
        hdr = {"Content-Type": "application/json"}

        async def call(path, payload):
            status, _, data = await asyncio.to_thread(self.pf.peers.forward, mid, "POST", path,
                                                      json.dumps(payload).encode(), hdr)
            return status, json.loads(data or b"{}")
        w = translate.want(prompt)
        if w:                                 # 在这台电脑上译好再交过去（#973），那台不用管翻译
            self.pf.channel.translated(cid, w.mid, {"wait": True})
            en = await w.start()
            self.pf.channel.translated(cid, w.mid, {"en": en} if en else {"fail": True})
            prompt = w.put(prompt, en) if en else str(prompt)
        told = (self.pf.chats().get(cid) or {}).get("tr_far") or []   # 对哪些别的电脑上的成员说过「用英文回答」
        if w and en and aid not in told:
            self._told_far(cid, told + [aid])
        elif prompt and not w and aid in told and not self._tr_on(cid, aid):   # 关掉了：告诉它不用再用英文了
            self._told_far(cid, [a for a in told if a != aid])
            prompt = str(prompt) + translate.BACK
        try:
            deadline = time.time() + 12 * 3600
            while token is None and rid in self.running:   # 那台电脑离线就等它上线
                try:
                    one = ((self.pf.chats().get(cid) or {}).get("member_set") or {}).get(aid) or {}
                    status, r = await call("/api/peer/task", {"chat": sub, "agent": aid, "prompt": prompt, "title": title,
                                                              "cfg": {"model": one.get("model"), "effort": one.get("effort")},
                                                              "kind": "mention", "of": cid, "of_machine": self.pf.peers.me["id"],
                                                              "shown": text, "depth": depth,
                                                              **({"side": True} if side else {})})
                except Offline:
                    if time.time() > deadline:
                        raise RuntimeError("那台电脑一直没上线。")
                    await asyncio.sleep(15)
                    continue
                if status != 200:
                    raise RuntimeError(r.get("error") or f"出错了（{status}）")
                token = r["token"]
            if token is None:
                upd.update(state="stopped", text="")
            opened = set()
            while token:
                await asyncio.sleep(2)
                try:
                    status, r = await call("/api/peer/result", {"token": token})
                except Offline:
                    continue
                if status != 200:
                    raise RuntimeError("那台电脑重启过，没做完。")
                for a in r.get("apps") or []:     # 它打开了那台电脑上的应用：在这个对话里打开（#337）
                    if a.get("app") and (a["app"], a.get("at")) not in opened:
                        opened.add((a["app"], a.get("at")))
                        self.pf.channel._emit(cid, self.pf.channel.logs.append(cid, {
                            "type": "app", "app": a["app"], "name": a.get("name") or "", "icon": a.get("icon") or "", "mid": mid}))
                for x in r.get("sent") or []:    # 它在那台电脑上发的文件、聊天记录（#357）：记到这里，打开时去那台电脑取
                    if x.get("type") in ("file", "chatlog", "appcard") and (x["type"], x.get("at")) not in opened:
                        opened.add((x["type"], x.get("at")))
                        rec = {k: x[k] for k in ("type", "path", "size", "source") + appcard.FIELDS if k in x}
                        self.pf.channel._emit(cid, self.pf.channel.logs.append(cid, dict(rec, mid=mid, sub=sub)))
                p = r.get("progress")
                if p and not r.get("done") and p != self.far_progress.get(sub):
                    self.far_progress[sub] = p
                    self.pf.channel.events.publish({"type": "far_progress", "chat": cid, "sub": sub, "progress": p})
                if r.get("done"):
                    upd.update(state=r.get("state") or "done", text=r.get("text") or "", steps=r.get("steps") or [],
                               said=r.get("said"), elapsed=r.get("elapsed"), agent=aid, ctx=r.get("ctx"))
                    break
        except Exception as e:
            upd.update(state="error", text=str(e))
        finally:
            upd["done_at"] = time.time()
            upd["limit"] = None
            self.running.discard(rid)
            self.tasks.pop(rid, None)
            self.far_progress.pop(sub, None)  # 网页上的等这条 @ 的结果到了再清，中间不空一下
        zh = self._read_zh(cid, upd, sub)
        self._settle(cid, upd)
        if zh:
            self.pf.channel._read_zh(cid, upd)
        if upd.get("state") == "done" and not side:
            t = asyncio.ensure_future(self._far_ctx(cid, aid, mid, sub))
            self.pf.background.add(t)
            t.add_done_callback(self.pf.background.discard)

    async def stop(self, rid):
        hit = self.tasks.get(rid, (None, None))
        if hit[0] == "remote":                # 别的电脑上的：在那边停；还在等它上线的不等了
            import json
            from .peers import Offline
            mid, sub = hit[1]
            self.running.discard(rid)
            try:
                await asyncio.to_thread(self.pf.peers.forward, mid, "POST", "/api/chat/stop",
                                        json.dumps({"id": sub}).encode(), {"Content-Type": "application/json"})
            except Offline:
                pass
            return True
        sub, task = hit
        if not task:
            return False
        for b in self.pf.bridges.values():
            c = b.chats.get(sub)
            if not c:
                continue
            mine = lambda p: p is task or getattr(p, "job", None) == rid   # 接着做的那一轮换了一段话，按编号认
            at = next((i for i, item in enumerate(c.queue._queue) if mine(item[0])), None)
            held = [p for p in getattr(c, "parked", None) or [] if mine(p)]
            if at is not None:
                del c.queue._queue[at]
                task.finish("stopped")
            elif held:                        # 停在额度上：不等了。正在做的是别的，不能去打断它
                c.parked = [p for p in c.parked if not mine(p)]
                task.finish("stopped")
                if not c.parked and not c.turn and not (c.b.saved(sub).get("limit") or {}).get("own"):
                    c.b.save(sub, limit=None)
            elif c.turn:
                await c._interrupt()
            return True
        return False

    async def stop_all(self, cid):
        hit = False
        mine = lambda r: (self.tasks[r][1][1] if self.tasks[r][0] == "remote" else self.tasks[r][0]).startswith(f"m-{cid}-")
        for rid in [r for r in list(self.tasks) if r.startswith("u-") and mine(r)]:
            hit = await self.stop(rid) or hit
        return hit

    def unseen(self, cid, exclude=None):
        """主助手只接收新问题与回复索引；侧边对话保留原来的协作语义。"""
        m = self.pf.meta(cid)
        seen = m.get("mention_seen", 0)
        now = time.time()
        rows = self.pf.channel.logs.read(cid)
        if m.get("side_of"):
            parts = ["【" + self._name(m, r) + "】\n" + r["text"][:SEEN_LIMIT] for r in rows
                     if r.get("type") == "mention" and not r.get("by") and r.get("state") == "done"
                     and r.get("text") and r.get("done_at", 0) > seen]
            text = "\n\n".join(parts) + "\n\n" if parts else ""
        else:
            text = self.shared(cid, seen, main=True, exclude=exclude, rows=rows)
        if text:
            chats = self.pf.chats()
            if cid in chats:
                chats[cid]["mention_seen"] = now
                self.pf.store.write(chats)
        return text

    def lost(self, log):
        for r in log:                         # 平台重启过：没做完的标出来
            if r.get("type") == "mention" and r.get("state") == "queued" and r["id"] not in self.running:
                r.update(state="lost")
        return log

    async def delete_subs(self, cid, auto=False):
        for sub in [c for c, x in self.pf.chats().items() if x.get("mention_of") == cid]:
            await self.pf.delete_chat(sub, auto=auto)
