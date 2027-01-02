"""智能体平台：网页里和 Agent 对话、管理 Agent。

一个常驻进程，登记表里一条 kind=platform（路径 ~/.ccim/platform），daemon、安全重启都把它当项目路径用。
进程里：asyncio 主循环跑各个对话（复用 Bridge / Chat，和飞书、微信同一套排队、审批、打断、补充），
HTTP 服务跑在单独线程（ThreadingHTTPServer），接口要动对话时用 run_coroutine_threadsafe 交回主循环。

网页也是一个渠道（WebChannel）：cards=False、live=True。Chat 干活时每 0.3 秒把步骤和正在写的字推过来（progress），
做完先推最终步骤、再发回答（send_text），渠道把两者合成一条「回答」记下来。
每个网页对话一份记录：状态目录 web/<对话>.jsonl（用户消息、回答、提示、卡片、文件），打开时整份读出来；
干活中的进度在内存里，也通过 /api/events（SSE）实时推给浏览器。

对话：state.json 的 chats 里一条一个（agent 或 temp 设置、标题、session_id 等，Chat 自己也往里记）。
Agent 的对话用 Agent 的 Bridge（工作目录、角色、默认模型）；临时对话每个一个 Bridge（自己的底座、目录）。

安全：只监听 127.0.0.1；Host 必须是本机地址（挡 DNS rebinding）；接口要带 X-CCIM 头（别的网站跨域发不过来）。
"""
import asyncio, base64, contextlib, copy, glob, hashlib, json, logging, marshal, os, queue, re, shutil, subprocess, sys, threading, time, uuid
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, quote, urlparse

from . import agents, drain, registry
from .peers import Server, post_changes_state
from .lazy import Lazy
from . import appupdate, bases, devices, docs, storage, filesend, limits, multichat, origin, people, perf, profile, rewind, rowpush, share, textapi, tokens, translate, uselog, voice, workspace
from . import apps as apps_mod
from . import skills as skills_mod
from . import board as board_mod
from . import space as space_mod
from . import vault
from . import turnsnap
from . import multichat
from . import remote as remote_mod
from . import diary as diary_mod
from . import desk as desk_mod
from . import jobs
from . import appcard, appconn
from . import tags as tags_mod
from .schedules import feed_hidden, is_quiet as schedules_quiet, listed, own_session
from .channels.base import CardAction, Channel, Incoming, chatlog_text, inbox_path

log = logging.getLogger("ccim.platform")

PORT = 8977
SKILL_SYNC_EVERY = 300                        # 秒：平台 Skill 定时对一次清单的间隔，平时靠改动时的通知（#1047）
CHAT_PAGE = 50                                # 整体状态里带最近多少条对话，更早的每页多少条（#268）
OWNER = "web"
PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web.html")
STATIC = {"/manifest.webmanifest": "application/manifest+json", "/apple-touch-icon.png": "image/png",
          "/icon-192.png": "image/png", "/icon-512.png": "image/png",
          "/favicon.svg": "image/svg+xml"}    # 添加到主屏幕用（#17）
STATIC["/moment-2.30.1.js"] = "text/javascript; charset=utf-8"
STATIC["/codemirror-6.js"] = "text/javascript; charset=utf-8"   # 笔记的编辑器（#597），源头和版本见 deploy/codemirror
STATIC["/events-1.js"] = "text/javascript; charset=utf-8"   # 标签页共用的推送连接（#1123）
STATIC.update({f"/avatars/{name}.webp": "image/webp" for name in agents.AVATARS})
STATIC.update({f"/src-{k}.png": "image/png" for k in ("feishu", "weixin", "wecom")})   # 聊天记录卡片上的来源图标（#682）


def static_file(path):
    """内置图标、头像和 manifest；只提供白名单里的随包资源。"""
    if path not in STATIC:
        return None
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", path.lstrip("/")), "rb") as f:
        return f.read(), STATIC[path]


STATIC_CACHE = {"Cache-Control": "private, max-age=86400"}   # 随包的图标、头像：嵌着的页面每开一次都要用（#490）
_PAGE = {}


def page_reply(headers, q):
    """首页 web.html（#490）：(状态码, 内容, 响应头)。页面里的 __CCIM_V__ 换成内容摘要（升级后跟着变）；
    浏览器带着同一个摘要来问（ETag）就回 304；地址里带着当前摘要的（侧边对话、助理嵌着的页面）直接用缓存，不再问。
    接口照旧 no-store。"""
    st = os.stat(PAGE)
    key = (st.st_mtime_ns, st.st_size)
    cur = _PAGE.get("cur")
    if not cur or cur[0] != key:
        with open(PAGE, "rb") as f:
            raw = f.read()
        v = hashlib.sha256(raw).hexdigest()[:16]
        cur = _PAGE["cur"] = (key, raw.replace(b"__CCIM_V__", v.encode()), v)
    _, data, v = cur
    h = {"ETag": f'"{v}"',
         "Cache-Control": "private, max-age=31536000, immutable" if (q or {}).get("v") == v else "no-cache"}
    if f'"{v}"' in (headers.get("If-None-Match") or ""):    # nginx 压缩后会变成 W/"…"，照样认
        return 304, b"", h
    return 200, data, h
def frame_headers(origins):
    """首页只许自己嵌；应用里嵌的对话页（?embed=app）另外许连接过的应用嵌（#616）。
    支持 frame-ancestors 的浏览器按它，旧的按 X-Frame-Options。"""
    return {"X-Frame-Options": "SAMEORIGIN", "Content-Security-Policy": "frame-ancestors " + " ".join(["'self'", *origins])}


UPLOAD_LIMIT = 100 * 1024 * 1024
IMAGES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".bmp", ".svg")
MARKS = ("title", "pin", "star", "archived", "archived_at", "icon", "color", "hidden", "expanded", "app_hidden", "pinned_at", "bg_task", "tags")   # 对话列表里用户加的标记（star：星标，#194；expanded：挂件对话点过放大，#326；archived：已完成，#369 以前叫归档；
# bg_task：应用开的后台任务对话，不进各个列表、search_chats 照样搜得到，#819；tags：标签，#880）
ICONS = ["star", "flag", "bolt", "bug", "heart", "bookmark"]
COLORS = ["red", "orange", "yellow", "green", "blue", "purple"]
# 页面专用的助手（#116）
GUEST_HELPER = ("\n- 这个用户用的是别人共享给他的电脑：你装、改、删的是他自己的那一份 Skill，只有他自己的 Agent 能用，不会同步到别的电脑。"
                "skill_list 里标了 shared 的是电脑主人的，只能看、能用，不能改也不能删。只能从 GitHub 地址安装。")
DRAFT_PROMPT = """下面是用户和 AI 助手的一段对话。用户想把这个助手保存成一个长期使用的 Agent，以后专门干这类活。
请给它起个名字，再写一段角色说明（以后每次和它对话都会带上这段话）：
- 名字：不超过 8 个字，说清楚它干什么，比如「前端开发」「周报助手」
- 角色说明：它负责什么；从对话里看出来的用户要求、习惯、偏好、约定（具体写，比如用什么技术、交付什么格式、哪些事不能做）；
  不写这次对话的具体进度和一次性的事。用「你」称呼它，3 到 8 句，不用标题和列表符号

对话：
{talk}

按这个格式输出，不要别的：
名字：……
角色说明：……"""

HELPERS = {"skills": {"title": "Skill 助手", "role": (
    "你是 ccim 平台的 Skill 助手，在 Skill 页面右侧和用户对话，帮他管理「平台 Skill」：装在平台上、同步到所有电脑、"
    "所有 Agent 在 ccim 里对话时都能用的 Skill。\n"
    "- 查看、修改、新建、安装、停用、删除平台 Skill 一律用 skill_ 开头的工具，不要直接改 ~/.ccim/skills 下的文件"
    "（直接改不会同步到别的电脑）。\n"
    "- 改文件前先用 skill_read 读原文，改完用一两句话说改了什么。新建 Skill 先写 SKILL.md（开头 --- 里要有 name 和 description）。\n"
    "- 找 Skill：可以查 https://skills.sh/api/search?q=关键词（返回安装量）、https://clawhub.ai/api/v1/search?q=关键词、"
    "https://skillsmp.com/api/skills?search=关键词，也可以上网搜；找到 GitHub 地址后用 skill_install 装，装之前说清楚装的是什么。\n"
    "- 删除前工具会弹出确认，用户点了才会删。\n"
    "- 用户消息开头括号里是他在页面上正看着的 Skill 和文件，「这个」一般就指它。\n"
    "- 回答用中文，简短。")},
           desk_mod.KIND: {"title": desk_mod.TITLE, "role": desk_mod.ROLE}}   # 总台（#543，实验）
# 平台 Skill 改了，叫别的电脑马上来同步的接口。后一个是老名字：还没升级的电脑只认它、也只会发它
SYNC_NOW = ("/api/skills/sync_now", "/api/kb/sync_now")
# 以用户的身份操作对话、派活、在别的电脑上执行的接口（#714）：Agent 运行的命令发来的一律拒绝，
# Agent 要做这些走它自己的工具（send_to_chat、ask_agent、run_on_machine 等），那里有范围限制、用户看得到
# 接入的应用带着登记时拿到的凭据（X-CCIM-App）来的按应用处理，不查（#724）；登记、断开应用也在这里，Agent 不能自己登记一个应用来拿凭据
USER_ONLY = ("/api/chat/", "/api/agent/", "/api/remote/", "/api/peer/", "/api/desk/",
             "/api/schedule/reply", "/api/schedule/bring", "/api/helper", "/api/pocket", "/api/diary/dir",
             "/api/appconn/connect", "/api/appconn/disconnect")
AGENT_OK = {"/api/chat/seen", "/api/chat/rewind_preview"}   # 网页上很频繁、又不改对话内容的：不查（查一次要零点几秒）
# 侧边对话（#196）：主对话干活时，在侧栏里另开一个对话问问题，不打断它
SIDE_ROLE = ("\n\n## 侧边对话\n"
             "你在「侧边对话」里：用户的主对话可能正在干活，用户不想打断它，在旁边另开了你。你是从主对话分出来的，知道之前聊过的内容，"
             "和主对话在同一个目录里，能读能改、能跑命令。\n"
             "用户消息前面括号里是平台自动附上的（不是用户贴的）：主对话在那之后的新进展、正在进行的那一轮做到哪了、正在改哪些文件。\n"
             "- 主对话正在改的文件，你不要动；要改同一个文件，先跟用户说，等主对话这一轮做完再改。\n"
             "- 主对话在干活时，不做影响整个目录的事：提交、推送、切分支、rebase、stash、重启服务或 ccim。确实需要，先问用户。\n"
             "- 你改了哪些文件、跑了哪些命令，平台会在主对话下一轮开头告诉它。\n"
             "- 想请别的 Agent 来看看或帮忙，用户在这里的输入框打 @ 选它就行。\n"
             "- 用户让你把话转给这个 Agent 的另一个对话，用 send_to_chat，和主对话里一样。\n"
             "- 侧边对话的工具比主对话少：没有 ask_agent、start_work、notify_user，也不能在别的电脑上执行命令。"
             "你是带着主对话的记录分出来的，记录里有主对话当时的工具清单，之后系统提示其中一些不可用是正常的，不是工具丢了。"
             "要做这些事，告诉用户回主对话里做，不要找别的路子绕。\n"
             "- 回答简短。")
FORK_COPY = ("user", "answer", "file", "chatlog", "appcard", "note", "mention")   # 分叉时复制到新对话的记录
# 分叉出来的对话（#507）：第一次发消息时带一次，免得把原对话没做完的事当成自己的、动了整个目录打断那边
FORK_NOTE = ("（平台自动附上的：你是从「{title}」分出来的对话。分叉之前的内容是那边的历史，里面没做完的事归那边，"
             "除非用户在这里让你接着做。那边可能还在同一个目录里干活：提交、推送、切分支、stash、重启服务前先问用户。）\n\n")
# 侧边对话转成的独立对话（#1157）：第一次发消息时带一次。侧边对话的角色说明不再适用，没做完的事归它自己
SIDE_OUT_NOTE = ("（平台自动附上的：你原来是「{title}」旁边的侧边对话，现在转成了独立的对话，侧边对话的那些限制不再适用，"
                 "能做什么以现在实际有的工具为准。侧边对话里没做完的事由你接着做；「{title}」里的事归那边。"
                 "那边可能还在同一个目录里干活：提交、推送、切分支、stash、重启服务前先问用户。）\n\n")
# 临时 Agent 单独聊出来的（#855）：第一次发消息时带一次，之前每轮提示里的限制不再适用
SOLO_NOTE = ("（平台自动附上的：现在是用户和你单独聊，不在「{title}」里了，那边看不到这里说的。之前消息里写的「独立回答」、"
             "不改原文件和没有某些工具的说明不再适用，能做什么以现在实际有的工具为准。"
             "那边可能还在同一个目录里干活：提交、推送、切分支、stash、重启服务前先问用户。）\n\n")
# 侧边对话里被 @ 的 Agent（#290）：和侧边对话一样能动手；大一点的活可以新开自己的对话去做
SIDE_AT_ROLE = ("\n\n## 在侧边对话里被 @\n"
                "用户在某个对话旁边开了侧边对话，在侧边对话里 @ 了你。消息前面括号里是平台附上的主对话和侧边对话的内容，"
                "主对话里的人看不到你在这里说的话。\n"
                "- 你能读能改、能跑命令。主对话正在改的文件不要动；主对话在干活时不做提交、推送、切分支、重启这类影响整个目录的事，确实需要先问用户。\n"
                "- 用户让你把话转给你自己的另一个对话，用 send_to_chat（只能转给你自己的对话）。\n")
SIDE_AT_WORK = ("- 活比较大（改一批代码、提 PR、跑长任务），或者用户让你另开对话去做：先在回答里用一句话说要新开对话去做，"
                "再调用 start_work 新开一个你自己的对话去做。text 要写清楚来龙去脉、要做什么、做完怎么算好，新对话看不到这里。"
                "调用后这一轮简短收尾；侧边栏里有卡片显示进度，那边做完后结果会作为一条新消息交给你，由你在这里向用户汇报。\n"
                "- 回答简短。")
SIDE_AT_FAR = ("- 活比较大（改一批代码、提 PR、跑长任务）：请用户直接和你开一个对话去做，可以把要交代的话写好给用户。\n"
               "- 回答简短。")
SIDE_CTX = 6000                                                    # 每次带上的主对话新进展，最多这么多字
MERGED = ("card", "reply", "run", "mention", "secret", "edit", "work", "ship")           # 记录里会被更新的：同一个 id 后来的覆盖前面的（edit：工作区连着自动保存，#206；reply：老项目的记录，groups.migrate_projects 还要读）


def home():
    return os.path.join(registry.HOME, "platform")


def ensure_registered(port=PORT):
    """平台进程在登记表里的那一条：daemon、ccim list、安全重启都靠它。"""
    h = home()
    os.makedirs(h, exist_ok=True)
    if not registry.get(h):
        registry.put(h, {"kind": "platform", "channel": "web", "bot_name": "网页", "port": port, "paired_at": registry.now()})
    return h, registry.get(h)


def url():
    h, e = ensure_registered()
    return f"http://127.0.0.1:{registry.read_state(h).get('port') or e.get('port') or PORT}/"


# ---------- 推给浏览器 ----------

class Events:
    def __init__(self):
        self.lock = threading.Lock()
        self.subs = []
        self.tag = None                       # 平台：本机的推送标上属于哪个访客（#154）
        self.on_publish = []                  # 每条推送先给这些看一眼（整体状态的缓存据此作废，#258）

    def subscribe(self):
        q = queue.Queue(maxsize=1000)
        with self.lock:
            self.subs.append(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            if q in self.subs:
                self.subs.remove(q)

    def alive(self, q):
        with self.lock:
            return q in self.subs

    def publish(self, ev):
        for fn in self.on_publish:
            fn(ev)
        if self.tag and not ev.get("_m"):
            ev = self.tag(ev)
        with self.lock:
            for q in list(self.subs):
                try:
                    q.put_nowait(ev)
                except queue.Full:                 # 这个页面卡住太久：断开它，浏览器会重连再整份拉一次
                    self.subs.remove(q)


# ---------- 网页对话的记录 ----------

class LogKept(Exception):
    """改写对话记录前没能留下保护标记（读不了记录、磁盘满了），记录没动。"""


KEEP_FAIL = "没能先记下这个对话发过的文件（磁盘空间不够或读不到对话记录），这次没{what}，腾出空间后再试。"


class Logs:
    STAT_TTL = 30

    def __init__(self, folder):
        self.folder = folder
        os.makedirs(folder, exist_ok=True)
        self.lock = threading.Lock()
        self.watch = []                       # 记录改了通知谁，传对话编号（给应用的任务索引，#1040）
        self.namer = None                     # 按编号查 Agent 的名字，查不到是 None（#1135）
        self._vers, self._stats = {}, {}      # 对话 → 改过几次；对话 → (当时改过几次, 什么时候查的, 文件信息)

    def stat(self, chat):
        """记录文件的大小和修改时间，没有抛 OSError。记录只由这里写，没改过就用上次查的（#1195）：一份列表几百行各查几次文件，
        每查一次都要和别的线程重新排队，忙的时候能拖到好几秒。STAT_TTL 秒后还是重查一次，以防别处动了文件。"""
        ver, now = self._vers.get(chat, 0), time.monotonic()
        hit = self._stats.get(chat)
        if hit and hit[0] == ver and now - hit[1] < self.STAT_TTL:
            return hit[2]
        st = os.stat(self._f(chat))
        self._stats[chat] = (ver, now, st)
        return st

    def _changed(self, *chats):
        for c in chats:
            self._vers[c] = self._vers.get(c, 0) + 1
        for fn in self.watch:
            fn(*chats)

    def _f(self, chat):
        return os.path.join(self.folder, re.sub(r"[^\w-]", "_", chat) + ".jsonl")

    def _named(self, rec):
        """记下提到的 Agent 当时叫什么（#1135）：它以后删掉了，对话里还能写出原来的名字。"""
        if not self.namer:
            return rec
        if rec.get("type") in ("mention", "work", "report") and rec.get("agent"):
            name = self.namer(rec["agent"])
            return dict(rec, agent_name=name) if name else rec
        if rec.get("type") == "user":
            ids = [*(rec.get("to") or []), *(rec.get("at_out") or []), *([rec["by"]] if rec.get("by") else [])]
            names = {i: n for i in ids if isinstance(i, str) and (n := self.namer(i))}
            return dict(rec, names=names) if names else rec
        return rec

    def append(self, chat, rec):
        rec = self._named(dict(rec, at=rec.get("at") or time.time()))
        with self.lock, open(self._f(chat), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self._changed(chat)
        return rec

    def empty(self, chat):
        try:
            return self.stat(chat).st_size == 0
        except OSError:
            return True

    def read(self, chat):
        """卡片会被更新：同一个 id 保留第一次出现的位置、最后一次的内容。"""
        out, pos, named = [], {}, {}
        try:
            with open(self._f(chat), encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if r.get("type") == "tr":         # 译文（#966）：并进它译的那条，不单独算一条
                        i = named.get(r.get("of"))
                        if i is not None:
                            out[i]["tr"] = r.get("tr")
                        continue
                    if r.get("type") in MERGED and r.get("id") and r["id"] in pos:
                        old = out[pos[r["id"]]]
                        # 卡片每次都是整张：处理过的卡片没有按钮，合并的话旧按钮会留下，看着还在等批准（#48）
                        out[pos[r["id"]]] = {**(r if r["type"] == "card" else {**old, **r}), "at": old["at"]}
                        if r.get("tid"):              # 群成员的回答（#973）：译文按 tid 找它
                            named[r["tid"]] = pos[r["id"]]
                        continue
                    if r.get("type") in MERGED and r.get("id"):
                        pos[r["id"]] = len(out)
                    if r.get("tid") or r.get("type") == "user" and r.get("id"):
                        named[r.get("tid") or r["id"]] = len(out)
                    out.append(r)
        except OSError:
            pass
        return out

    def last_answer(self, chat, limit=1500, tail=262144):
        """最近一条回答的正文（#1095，给应用的任务卡片）：只读文件末尾一段，不把整份记录读进来。过长截断。"""
        try:
            with open(self._f(chat), "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - tail))
                lines = f.read().split(b"\n")
        except OSError:
            return None
        if size > tail:
            lines = lines[1:]                 # 第一行多半是半截
        for line in reversed(lines):
            if b'"answer"' not in line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            t = (r.get("text") or "").strip() if r.get("type") == "answer" else ""
            if t:
                return t if len(t) <= limit else t[:limit].rstrip() + "…"
        return None

    def replace(self, chat, rows):
        """退回（#24）：只留下这些记录。"""
        self._rewrite(chat, rows)

    def drop(self, chat, rid):
        """去掉某一条（按 id）。"""
        self._rewrite(chat, [r for r in self.read(chat) if r.get("id") != rid])

    def keep(self, chat, rows=None):
        """删掉、改写记录之前先留下发过的文件的保护标记（#1024，只有路径）。留不下（读不了记录、磁盘满了）抛 OSError /
        storage.Unreadable，调用的地方就不删、不改写。rows：改写后还留着的记录，这些里引用的不用另记。"""
        storage.remember_log(self._f(chat), self.folder, storage.paths_of_rows(rows) if rows is not None else None)

    def _rewrite(self, chat, rows):
        try:
            self.keep(chat, rows)
        except (OSError, storage.Unreadable) as e:
            raise LogKept(KEEP_FAIL.format(what="改")) from e
        with self.lock:
            tmp = self._f(chat) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
            os.replace(tmp, self._f(chat))
        self._changed(chat)

    def rename(self, chat, new):
        with self.lock:
            for a, b in ((self._f(chat), self._f(new)), (docs.snap_dir(self.folder, chat), docs.snap_dir(self.folder, new))):
                if os.path.exists(a):
                    os.replace(a, b)
        self._changed(chat, new)

    def remove(self, chat):
        try:
            self.keep(chat)
        except (OSError, storage.Unreadable):   # 留不下标记：记录留着（里面的引用照样算），不删
            log.warning("没能留下保护标记，对话记录先不删：%s", chat, exc_info=True)
            return
        try:
            os.remove(self._f(chat))
        except OSError:
            pass
        self._changed(chat)
        docs.remove_snaps(self.folder, chat)


# ---------- 网页渠道 ----------

CUT_TEXT = "这一轮被 ccim 重启打断了，还没做完。"   # 重启时还在做的那一轮（#1053）


class WebChannel(Channel):
    name = "web"
    label = "网页"
    cards = False
    live = True
    resumes = True                            # 额度用完停下的对话，刷新后平台来唤醒（#563，Platform._limit_loop）
    style = ("可以用 Markdown（标题、加粗、列表、表格、代码块、链接）。写到本机的文件、文件夹时，路径用反引号包起来，不要写成 file:// 链接。"
             "提到 issue、PR、提交时写成能点开的完整链接（如 [PR #12](https://github.com/用户/仓库/pull/12)），不要只写编号。")

    def __init__(self, project_path, entry, secret, handlers):
        super().__init__(project_path, entry, secret, handlers)
        self.events = Events()
        self.logs = Logs(os.path.join(registry.pdir(project_path), "web"))
        self.progress_of = {}                 # 对话 → 正在干活的进度
        self.bg_of = {}                       # 对话 → 一轮结束后还在跑的后台任务（#271）
        self.done_steps = {}                  # 对话 → 刚做完那一轮的步骤，接下来的回答带上它
        self.card_chat = {}                   # 卡片 id → 对话
        self.card_group = {}                  # 卡片 id → 也放了一份的群聊（#601）
        self.card_far = {}                    # 卡片 id → (群所在的电脑, 群聊)：群在别的电脑上的群成员弹的（#890）
        self.secrets = {}                     # 等用户输密码的卡片 id → (对话, future)
        self.turn_t0 = {}                     # 对话 → 这一轮开始的时刻（找 AI 这一轮改了哪些文件，#206）
        self.turn_spans = {}                  # 对话 → 最近结束的几轮 [(开始, 结束)]，看同一目录里别的对话是不是同时在干活（#710）
        self.user_saved = {}                  # (对话, 文件) → 用户在网页里保存后的修改时间，不算 AI 改的
        self.snaps = {}                       # 对话 → 这一轮开始前的快照（#617，对比、撤销这一轮的改动）
        self.snap_clean = 0                   # 上次清理过期快照的时刻
        self.reading = set()                  # 正在译成中文的回答（#966）
        self.server = None

    async def start(self):
        self.platform = self.handlers["platform"]
        self.server = self.platform.serve()

    async def stop(self):
        if self.server:
            self.server.shutdown()

    def _emit(self, chat, rec):
        # chat 是「哪个对话的推送」；记录自己也可能有 chat（@ 回答指向它的子对话），另放一个键，网页收到后还原
        ev = dict(rec, chat=chat)
        if rec.get("chat") and rec["chat"] != chat:
            ev["rec_chat"] = rec["chat"]
        self.events.publish(ev)

    def shown_in(self, chat_id):
        """定时任务另开会话跑的对话（#632，s-<任务>-<运行>）：过程、回答、文件、卡片都记到建任务的那个对话里。
        别的对话就是它自己。上下文占用、后台任务这些属于会话自己的，不转。"""
        if not str(chat_id).startswith("s-") or not getattr(self, "platform", None):
            return chat_id
        return (self.platform.chats().get(chat_id) or {}).get("shown_in") or chat_id

    def context(self, chat_id, ctx):
        """答完取到了上下文占用：开着这个对话的网页更新进度圈（#183）。群成员的同时记到群里（#964）。"""
        self._emit(chat_id, {"type": "ctx", "ctx": ctx})
        m = (self.platform.chats().get(chat_id) or {}) if getattr(self, "platform", None) else {}
        if m.get("mention_of"):
            self.platform.mentions.got_ctx(m["mention_of"], m.get("agent"), ctx, chat_id)

    def idle(self, chat_id):
        """这一轮结束的状态已经记下：叫网页再取一次列表。"""
        self.events.publish({"type": "idle", "chat": self.shown_in(chat_id)})

    def background(self, chat_id, tasks, moved=False):
        if tasks:
            self.bg_of[chat_id] = tasks
        elif not self.bg_of.pop(chat_id, None):
            return
        index = getattr(getattr(self, "platform", None), "task_index", None)
        if index:                             # 后台任务不写对话状态和记录：任务索引要单独告诉它（#1028）
            index.touch(chat_id)
        self._emit(chat_id, {"type": "bg", "tasks": tasks, "moved": moved})

    async def progress(self, chat_id, snap):
        if snap["state"] == "working":
            if chat_id not in self.progress_of:
                self.turn_t0[chat_id] = time.time() - (snap.get("elapsed") or 0)
            self.progress_of[chat_id] = snap
        else:
            if self.progress_of.pop(chat_id, None) is not None and chat_id in self.turn_t0:
                now = time.time()
                spans = [s for s in self.turn_spans.get(chat_id, []) if s[1] > now - 86400][-20:]
                self.turn_spans[chat_id] = spans + [(self.turn_t0[chat_id], now)]
            self.done_steps[chat_id] = dict(snap, done_at=time.monotonic())
        self._emit(self.shown_in(chat_id), {"type": "progress", **snap})

    def cut(self, chat_id, snap):
        """进程要退出（重启）时还在做的那一轮（#1053）：已有的步骤、中途说的话记成一条回答，标成被重启打断。
        群里 @ 它的那条按它取步骤（Mentions._run）。不走 send_text：那里要比文件、拍快照，退出时等不起。"""
        self.progress_of.pop(chat_id, None)
        self.done_steps.pop(chat_id, None)
        rec = {"type": "answer", "text": CUT_TEXT, "steps": snap.get("steps") or [], "state": "lost", "elapsed": snap.get("elapsed")}
        for k in ("said", "said_zh", "prompt"):
            if snap.get(k):
                rec[k] = snap[k]
        shown = self.shown_in(chat_id)
        if shown != chat_id:
            rec.update(run_chat=chat_id, sched_name=(self.platform.chats().get(chat_id) or {}).get("title") or "")
        self._emit(shown, self.logs.append(shown, rec))

    def compacted(self, chat_id, text):
        """空闲时压缩了上下文（#686）：在对话里留一句，不算新回答。"""
        shown = self.shown_in(chat_id)
        if shown == chat_id:                  # 定时任务、派活借别的对话显示的不写进去
            self._emit(chat_id, self.logs.append(chat_id, {"type": "note", "text": text}))

    async def turn_begin(self, chat_id):
        """一轮开始前给工作目录拍一次快照（#617）。拍不了（主目录、太大、出错）就不记，这一轮照常。"""
        self.snaps.pop(chat_id, None)
        try:
            root = self.platform.chat_dir(chat_id)
        except Exception:
            return
        try:
            pending = await asyncio.wait_for(asyncio.to_thread(turnsnap.begin, root), turnsnap.GIT_TIMEOUT + 5)
        except Exception:
            log.warning("这一轮开始前拍快照没成", exc_info=True)
            pending = None
        if pending:
            pending["others"] = self._same_dir_busy(chat_id, pending["w"]["root"])
            self.snaps[chat_id] = pending
        if time.time() - self.snap_clean > 6 * 3600:
            self.snap_clean = time.time()
            threading.Thread(target=turnsnap.cleanup, daemon=True).start()

    def _same_dir_busy(self, chat_id, root):
        """同一个目录里还有别的对话在干活：这一轮的改动可能混着它们的。"""
        out = set()
        for c in list(self.progress_of):
            if c == chat_id:
                continue
            try:
                if os.path.realpath(self.platform.chat_dir(c)) == root:
                    out.add(c)
            except Exception:
                pass
        return out

    def snap_note(self, chat_id):
        """这一轮开始前的快照，写成能存下来的样子：平台重启后接着这一轮时还给 turn_restore（#1151）。"""
        p = self.snaps.get(chat_id)
        return dict(p, others=sorted(p.get("others") or [])) if p else None

    def turn_restore(self, chat_id, pending):
        self.snaps[chat_id] = dict(pending, others=set(pending.get("others") or []))

    def answered(self, chat_id, at, end):
        """这一轮收尾的话（回答、已停止、出错）是不是已经记下了：重启正好卡在发完、还没收尾的时候（#1151）。
        at 是最后一条回答的编号，end 是这一轮结束的编号。"""
        for r in self.logs.read(self.shown_in(chat_id))[-20:]:
            if r.get("type") == "answer" and (end and r.get("end") == end or at and (r.get("fork") or {}).get("at") == at):
                self.progress_of.pop(chat_id, None)
                self.snaps.pop(chat_id, None)
                return True
        return False

    async def _turn_snap(self, chat_id, shown):
        """一轮结束：再拍一次，有改动就记下来，回答记录带上轮次（#617）。"""
        pending = self.snaps.pop(chat_id, None)
        if not pending:
            return None
        mixed = bool(pending.get("others") or self._same_dir_busy(chat_id, pending["w"]["root"]))
        try:
            return await asyncio.wait_for(asyncio.to_thread(turnsnap.finish, shown, pending, mixed), turnsnap.GIT_TIMEOUT + 5)
        except Exception:
            log.warning("这一轮结束后拍快照没成", exc_info=True)
            return None

    async def send_text(self, chat_id, markdown, reply_to=None, uid=None):
        done = self.done_steps.pop(chat_id, None)
        if done and schedules_quiet(markdown):     # 定时任务这次没什么要说的（#122）：不记、不提醒
            return
        pf = getattr(self, "platform", None)
        if done and pf and pf.meta(chat_id).get("free_talk"):   # 自由讨论里群主决定不回（#1102）：同样不记、不提醒
            from .mentions import is_pass
            if is_pass(markdown):
                return
        if done and time.monotonic() - done["done_at"] > 10:   # 那一轮没有回答：这是之后的提示，不带步骤
            done = None
        if done:
            rec = {"type": "answer", "text": markdown or "", "steps": done["steps"], "state": done["state"],
                   "elapsed": done["elapsed"]}
            if reply_to:
                rec["reply_to"] = reply_to
            if len(done.get("said") or []) > 1 or done.get("said") and done["said"][0][0] < len(done["steps"]):
                rec["said"] = done["said"]       # 中间说过的话（#203）；只有最后那句回答就不用记
            if done.get("fork"):
                rec["fork"] = done["fork"]
            for k in ("prompt", "end"):
                if done.get(k):
                    rec[k] = done[k]
            if any(done.get("said_zh") or []):
                rec["said_zh"] = done["said_zh"]
            if self.tr_on(chat_id) and translate.english(rec["text"]):   # 先显示原文，译好了再换上（#966）
                rec.update(tid="a-" + uuid.uuid4().hex[:10], tr={"wait": True})
            if done.get("swap"):              # 这条是 Claude Code 换了模型后答的（#882）
                rec["swap"] = done["swap"]
            changed = await self._changed(chat_id, done)
            snapped = await self._turn_snap(chat_id, self.shown_in(chat_id))
            if snapped:                       # 快照比出来的更全：命令行改的、删掉的也算（#617）
                rec["turn"] = snapped["turn"]
                if snapped["mixed"]:
                    rec["turn_mixed"] = True
                # 新建还是改了以快照为准：编辑工具保存时会整个换掉文件，按创建时间猜会把改了的算成新建
                have = {r["path"]: r for r in changed}
                for f in snapped["files"]:
                    r = have.get(f["path"])
                    if r is None:
                        if snapped["mixed"]:      # 同一目录别的对话也在干活（#710）：快照里多出来的分不清是谁改的，不记到这一轮名下
                            continue
                        changed.append({"path": f["path"], "new": f["status"] == "A", **({"deleted": True} if f["status"] == "D" else {})})
                    else:
                        r["new"] = f["status"] == "A"
            if changed:
                rec["changed"] = changed
        else:
            rec = {"type": "note", "text": markdown or ""}
            group = self._note_group(chat_id)
            if group:                         # 群成员这一轮之外的通知（#869）：用户在群里叫它做的事，结果也在群里说
                self._emit(group, self.logs.append(group, dict(rec, sub=chat_id)))
                return
            self._note_far(chat_id, rec["text"])
        shown = self.shown_in(chat_id)
        if shown != chat_id:                  # 定时任务另开会话跑的（#632）：记在原对话里，标上是哪个会话答的
            rec.update(run_chat=chat_id, sched_name=(self.platform.chats().get(chat_id) or {}).get("title") or "")
        self._emit(shown, self.logs.append(shown, rec))
        if rec.get("tid"):
            self._read_zh(shown, rec)
        if rec["type"] == "answer" and getattr(self, "on_answer", None):
            self.on_answer(shown)

    def tr_on(self, chat_id, base=None):
        """这个对话开没开中英翻译。base：群里某个成员的底座，不传就是对话自己的。"""
        chats = self.platform.chats()
        m = chats.get(chat_id)
        base = base or (self.platform._effective(m)["base"] if m else None)
        return translate.on(share.chat_owner(self.platform, chat_id), base, self.platform.app_translate(chat_id))

    def was_english(self, chat_id):
        """这个对话里有没有译成英文发出去的消息（#971）。"""
        return any(r.get("type") == "user" and (r.get("tr") or {}).get("en") for r in self.logs.read(chat_id))

    def translated(self, chat_id, of, tr):
        """一条消息的译文到了（#966）：记下来，开着这个对话的网页换上。用户的是 {en}，回答的是 {zh}，没译成是 {fail}。
        {wait} 正在译、{} 不译了只告诉网页，不进记录。"""
        chat_id = self.shown_in(chat_id)
        rec = {"type": "tr", "of": of, "tr": tr}
        self._emit(chat_id, self.logs.append(chat_id, rec) if tr and not tr.get("wait") else rec)

    def _read_zh(self, chat_id, rec):
        async def go():
            zh = await translate.to_zh(rec["text"])
            tr = {"zh": zh} if zh else {"fail": True}
            said, have = [x for _, x in rec.get("said") or []], rec.get("said_zh") or []
            miss = [x for i, x in enumerate(said[:-1]) if not (i < len(have) and have[i]) and translate.english(x)]
            if miss:                          # 中间说的话，答完时还没译到的补上
                got = dict(zip(miss, await translate.many_zh(miss)))
                tr["said"] = [(have[i] if i < len(have) else None) or got.get(x) for i, x in enumerate(said)]
            self.translated(chat_id, rec["tid"], tr)
        task = asyncio.create_task(go())
        self.reading.add(task)
        task.add_done_callback(self.reading.discard)

    async def _changed(self, chat_id, done):
        """这一轮 AI 改了工作目录里的哪些文件（#206）：[{path, new}]。"""
        t0 = self.turn_t0.pop(chat_id, None)
        if t0 is None:
            return []
        try:
            root = self.platform.chat_dir(chat_id)
        except Exception:
            return []
        if not os.path.isdir(root):
            return []
        mine = {p: m for (c, p), m in self.user_saved.items() if c == chat_id}
        t1 = time.time()
        # 同一目录里别的对话这段时间也在干活（#710）：扫目录找到的分不清是谁改的，只算编辑工具写的
        shared = self._busy_alongside(chat_id, root, t0, t1)
        tool = {os.path.realpath(p) for p in (done.get("changed") or [])}

        def skip(p, mtime):
            return (p in mine and abs(mine[p] - mtime) < 0.001) or (shared and p not in tool)

        try:
            rows = await asyncio.to_thread(workspace.changed_since, root, t0, done.get("changed") or [], skip, done.get("created") or [])
        except Exception:
            log.warning("找这一轮改了哪些文件时出错", exc_info=True)
            return []
        for k in [k for k in self.user_saved if k[0] == chat_id]:
            self.user_saved.pop(k, None)
        rroot = os.path.realpath(root)
        return [r for r in rows if r["path"] == rroot or r["path"].startswith(rroot + os.sep)]

    def _busy_alongside(self, chat_id, root, t0, t1):
        """[t0, t1] 里同一工作目录有没有别的对话也在跑（正在跑的，或最近结束的那几轮和它重叠）。"""
        rroot = os.path.realpath(root)
        for c in set(self.turn_t0) | set(self.turn_spans):
            if c == chat_id:
                continue
            spans = list(self.turn_spans.get(c, []))
            if c in self.turn_t0:
                spans.append((self.turn_t0[c], t1))
            if not any(a <= t1 and b >= t0 for a, b in spans):
                continue
            try:
                if os.path.realpath(self.platform.chat_dir(c)) == rroot:
                    return True
            except Exception:
                continue
        return False

    async def send_card(self, chat_id, card, reply_to=None):
        mid = "card-" + uuid.uuid4().hex[:10]
        self.card_chat[mid] = chat_id
        shown = self.shown_in(chat_id)
        self._emit(shown, self.logs.append(shown, {"type": "card", "id": mid, **card}))
        # 群里 @ 它的那一轮弹的确认卡片（#601）：群聊看不到子对话，群里也放一份，不然只能等到超时；
        # 群里还有别的真人时不放，和管理员权限卡片一样
        of = self.group_turn(chat_id)
        if of and not people.visible_map(self.platform).get(of):
            self.card_group[mid] = of
            self._emit(of, self.logs.append(of, {"type": "card", "id": mid, **card, "sub": chat_id}))
        else:
            self._card_far(mid, chat_id, card)
        return mid

    def _card_far(self, mid, chat_id, card):
        """群在别的电脑上的群成员这一轮弹的卡片（#890）：也交给群所在的电脑放进群里，在群里点的按钮转回这台处理。"""
        pf = getattr(self, "platform", None)
        if not pf:
            return
        far = self.card_far.get(mid)
        if not far:
            chats = pf.chats()
            m = chats.get(chat_id) or {}
            machine, of = far_group(m), m.get("mention_of")
            if not machine or not of or of in chats:
                return
            c = pf.mentions._chat(chat_id)
            if not (c and c.current):         # 这一轮之外弹的不算群里的
                return
            far = self.card_far[mid] = (machine, of, m.get("agent"))
        machine, of, aid = far
        pf.bg(pf.mentions._tell_far("/api/peer/card", machine, {"chat": of, "sub": chat_id, "agent": aid,
                                                                  "card": {"id": mid, **card}}))

    async def update_card(self, message_id, card):
        chat = self.card_chat.get(message_id)
        if chat:
            shown = self.shown_in(chat)
            self._emit(shown, self.logs.append(shown, {"type": "card", "id": message_id, **card}))
        of = self.card_group.get(message_id)
        if of:
            self._emit(of, self.logs.append(of, {"type": "card", "id": message_id, **card, "sub": chat}))
        if message_id in self.card_far:
            self._card_far(message_id, chat, card)

    def card_owner(self, cid, mid):
        """在群聊里点子对话放进来的卡片（#601）：交给发卡片的子对话处理。"""
        if self.card_group.get(mid) == cid and self.card_chat.get(mid):
            return self.card_chat[mid]
        own = self.card_chat.get(mid)         # 定时任务另开会话弹的卡片（#632），显示在原对话里
        if own and own != cid and self.shown_in(own) == cid:
            return own
        return cid

    async def delete_message(self, message_id):
        pass

    async def send_file(self, chat_id, path):
        chat_id = self.shown_in(chat_id)
        rec = {"type": "file", "path": os.path.realpath(path), "name": os.path.basename(path), "size": os.path.getsize(path)}
        old = docs.prev_snap(self.logs.read(chat_id), path) if docs.kind(path) in ("md", "docx") else None
        snap = docs.snapshot(self.logs.folder, chat_id, path)      # 文档存一份，之后能切换看各版本
        if snap:
            rec["snap"] = snap
            diff = docs.change_summary(old, snap) if old else None   # 发过的文档又发一版：比上一版改了什么（#513）
            if diff is not None:
                rec["diff"] = diff
        elif os.path.splitext(path)[1].lower() in IMAGES and rec["size"] <= 30 << 20:
            # 图片也存一份：Agent 常常反复写同一个文件名（截图），不存的话之前那几条消息也会显示成最新的（#56）
            try:
                d = docs.snap_dir(self.logs.folder, chat_id)
                os.makedirs(d, exist_ok=True)
                dest = os.path.join(d, f"{uuid.uuid4().hex[:10]}-{os.path.basename(path)}")
                shutil.copy(path, dest)
                rec.update(path=dest, orig=rec["path"])
            except OSError:
                pass
        self._post(chat_id, rec)

    def _note_group(self, chat_id):
        """群成员的子对话在这一轮之外收到的通知（重启后报版本、被重启打断的提示，#869）：最近一轮是群里 @ 它的，
        返回群聊编号，通知记到群聊里；用户单独和它聊的、它正在干活时这一轮里的提示，返回 None 照旧记在子对话。"""
        pf = getattr(self, "platform", None)
        if not pf:
            return None
        chats = pf.chats()
        m = chats.get(chat_id) or {}
        of = m.get("mention_of")
        if not of or of not in chats or m.get("side_at"):
            return None
        c = pf.mentions._chat(chat_id)
        if c and c.current:
            return None
        return of                             # 子会话只属于群聊（#873），不再有用户直接聊的轮次

    def _note_far(self, chat_id, text):
        """群在别的电脑上的群成员，这一轮之外的通知（#873）：也交给群所在的电脑记到群里；这边照旧记一份。"""
        pf = getattr(self, "platform", None)
        if not pf:
            return
        m = pf.chats().get(chat_id) or {}
        of, mid = m.get("mention_of"), m.get("mention_machine")
        if not of or of in pf.chats() or not mid or not m.get("remote_project") or m.get("side_at"):
            return
        c = pf.mentions._chat(chat_id)
        if c and c.current:
            return
        pf.bg(pf.mentions._tell_far("/api/peer/note", mid, {"chat": of, "sub": chat_id, "agent": m.get("agent"), "text": text}))

    def awake_turn(self, chat_id):
        """会话自己开了一轮（后台任务做完的通知，#873）：群成员的子会话交给群聊登记成一轮，返回这一轮的 Task；别的返回 None。"""
        pf = getattr(self, "platform", None)
        return pf.mentions.awake(chat_id) if pf else None

    def group_turn(self, chat_id):
        """群成员的子对话正在做群里 @ 它的那一轮（#409）：返回群聊编号（在这台电脑上的话），不然 None。
        子对话里用户直接说的那一轮（单独聊）不算，发的东西只留在子对话里。"""
        chats = self.platform.chats()
        of = (chats.get(chat_id) or {}).get("mention_of")
        if not of or of not in chats:
            return None
        c = self.platform.mentions._chat(chat_id)
        t = c.current[0] if c and c.current else None
        return of if getattr(t, "group", None) else None

    def _post(self, chat_id, rec):
        """Agent 发的文件、应用、聊天记录：记在它自己的对话里；群里 @ 它的那一轮，群聊里也记一份（#357、#409），
        记下是哪个子对话发的，网页里跟着它的回答排（#380）。"""
        chat_id = self.shown_in(chat_id)
        self._emit(chat_id, self.logs.append(chat_id, dict(rec)))
        of = self.group_turn(chat_id)
        if of:
            self._emit(of, self.logs.append(of, dict(rec, sub=chat_id)))

    async def send_app(self, chat_id, app):
        """Agent 用 app_open 打开应用（#103）：记一条，网页在对话右侧打开它，之后点这条还能再打开。"""
        self._post(chat_id, {"type": "app", "app": app["id"], "name": app["name"], "icon": app.get("icon") or ""})

    async def send_chatlog(self, chat_id, log):
        """聊天记录（#218）：网页里显示成卡片。图片存一份，原图之后被删、被覆盖也还看得到。"""
        chat_id = self.shown_in(chat_id)
        items = []
        for it in log["items"]:
            it = dict(it)
            if it.get("image"):
                try:
                    d = docs.snap_dir(self.logs.folder, chat_id)
                    os.makedirs(d, exist_ok=True)
                    dest = os.path.join(d, f"{uuid.uuid4().hex[:10]}-{os.path.basename(it['image'])}")
                    shutil.copy(it["image"], dest)
                    it["image"] = dest
                except OSError:
                    pass
            items.append(it)
        rec = {"type": "chatlog", "title": log["title"], "items": items, "text": chatlog_text(log)}
        if log.get("source"):
            rec["source"] = log["source"]
        self._post(chat_id, rec)

    async def send_app_card(self, chat_id, card, sendable):
        """应用卡片（#943）：图标、封面存一份，应用关了、在手机上也看得到。返回没取到的图片。"""
        chat_id = self.shown_in(chat_id)
        card, missed = await asyncio.to_thread(appcard.store_images, card, docs.snap_dir(self.logs.folder, chat_id), sendable)
        self._post(chat_id, {"type": "appcard", **card, "text": appcard.as_text(card)})
        return missed

    async def download(self, message_id, kind, key, name, folder):
        """网页上传的文件先放在平台的 uploads 里，这里挪到项目的收件箱。"""
        safe = re.sub(r"[/\\\\]", "_", name or "file")      # f-string 里不能有反斜杠（Python 3.11）
        dest = inbox_path(folder, safe)
        shutil.copy(key, dest)
        return dest

    async def ask_secret(self, chat_id, command, reason, timeout):
        """管理员权限：弹卡片让用户看命令、输开机密码。返回密码，不同意或超时返回 None。密码不记下来。"""
        chat_id = self.shown_in(chat_id)
        sid = "sec-" + uuid.uuid4().hex[:10]
        fut = asyncio.get_running_loop().create_future()
        self.secrets[sid] = (chat_id, fut)
        rec = {"type": "secret", "id": sid, "command": command, "reason": reason, "state": "pending"}
        self._emit(chat_id, self.logs.append(chat_id, dict(rec)))
        of = self.group_turn(chat_id)         # 群聊看不到子对话：卡片也放进群聊，不然用户没法授权，只能等到超时
        if of and people.visible_map(self.platform).get(of):
            of = None                         # 群里还有别的真人：命令和卡片不给他们看
        if of:
            self._emit(of, self.logs.append(of, dict(rec, sub=chat_id)))
        state, pw = "expired", None
        try:
            pw = await asyncio.wait_for(fut, timeout)
            from .admin import DIALOG
            state = "dialog" if pw is DIALOG else "done" if pw is not None else "declined"
            return pw
        except asyncio.TimeoutError:
            return None
        finally:
            self.secrets.pop(sid, None)
            self._emit(chat_id, self.logs.append(chat_id, {"type": "secret", "id": sid, "state": state}))
            if of:
                self._emit(of, self.logs.append(of, {"type": "secret", "id": sid, "state": state}))
            pw = None

    def answer_secret(self, sid, password):
        """HTTP 线程里调：把密码（或 None = 不执行）交给等着的那一轮。"""
        hit = self.secrets.get(sid)
        if not hit or hit[1].done():
            return False
        fut = hit[1]
        self.platform.loop.call_soon_threadsafe(lambda: fut.done() or fut.set_result(password))
        return True

    async def send_to_user(self, user_id, markdown):
        return None


# ---------- 对话调度 ----------

class Store:
    """网页对话的记录都在平台的 state.json 的 chats 里。"""

    def __init__(self, home):
        self.home = home
        self.deleted = set()                  # 删掉的对话：Chat 断开时还会写一次状态，不能让它冒回来
        self.ver = 0                          # 写过几次：share.owner_map 据此重算
        self._activity = None

    def read(self):
        t0 = time.monotonic()
        try:
            return registry.read_state(self.home).get("chats") or {}
        finally:
            self._tally("读对话状态", t0)

    def view(self):
        """只读的对话状态（#821）：不复制，调用的人绝不能改里面的东西；要改用 read()。"""
        t0 = time.monotonic()
        try:
            return registry.peek_state(self.home).get("chats") or {}
        finally:
            self._tally("读对话状态", t0)

    @staticmethod
    def _tally(what, t0):
        """读、写一次对话状态文件花了多久（#799）：一千个对话时文件有七八百 KB，每改一个标记都整份读、整份写。
        分主循环和请求线程记；快照里没重读的（不到 1 毫秒）不记。"""
        ms = (time.monotonic() - t0) * 1000
        if ms < 1:
            return
        try:
            asyncio.get_running_loop()        # 只有正在主循环里跑的代码拿得到
            where = "主循环 · "
        except RuntimeError:
            where = "请求线程 · "
        perf.tally(where + what, ms)
        if where == "主循环 · ":              # 主循环上是谁在读、在写（#799 第二轮）：按调用的函数再记一份，找出最该省的那几处
            perf.tally(f"{where}{what} · {Store._caller()}", ms)

    @staticmethod
    def _caller():
        """跳过存储和 Platform 里取对话的那几层包装，往外第一个函数的名字。"""
        f = sys._getframe(2)
        while f is not None and f.f_code.co_name in ("read", "view", "write", "_tally", "chats", "chats_view", "meta", "go", "<lambda>", "<genexpr>", "<listcomp>", "<dictcomp>"):
            f = f.f_back
        return f.f_code.co_name if f is not None else "?"

    def activity(self):
        """整体状态只扫一遍网页对话。文件没换时复用每个 Agent 的最后活动和第一条忙碌进度。"""
        try:
            st = os.stat(registry.state_path(self.home))
        except OSError:
            return {}
        stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
        hit = self._activity
        if hit and hit[0] == stamp:
            return hit[1]
        out = {}
        for c in self.view().values():
            aid = c.get("agent")
            if not aid:
                continue
            last, busy, doing = out.get(aid, ("", False, None))
            if not busy and c.get("busy"):
                busy, doing = True, marshal.loads(marshal.dumps((c.get("steps") or [None])[-1]))   # 只读的那份里取的，交出去前复制
            out[aid] = (max(last, c.get("last_active") or ""), busy, doing)
        self._activity = stamp, out
        return out

    def write(self, chats):
        t0 = time.monotonic()
        for cid in self.deleted:
            chats.pop(cid, None)
        registry.write_state(self.home, chats=chats)
        self.ver += 1
        self._tally("写对话状态", t0)


class Problem(Exception):
    """给用户看的错误。"""



APP_NOTE_MAX = 20000
APP_NOTE = "这个对话是用户在本机的「{app}」里开的，下面是这个应用给你的说明：\n"


def claude_memory_dir(path):
    """Claude Code 按目录记的记忆在哪：~/.claude/projects/<目录里字母数字以外的字符都换成 -> /memory。"""
    return os.path.join(os.path.expanduser("~/.claude/projects"),
                        re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(path)), "memory")


def own_memory_note(a, path):
    """Agent 不在自己的目录里干活时（应用、项目、被 @ 进别的对话），告诉它自己的记忆在哪（#616）。
    这里的记忆跟着当前目录走，它平时记下的东西不混进来，要用时自己去读。"""
    home = agents.cwd(a)
    if os.path.realpath(path) == os.path.realpath(home):
        return ""
    if (a.get("base") or "claude") == "claude":
        where = claude_memory_dir(home)
        if not os.path.isdir(where):
            return ""
    else:
        where = home
    return f"\n\n这次在 {path} 里干活，这里的记忆跟着这个目录。你平时自己记下的东西在 {where}，需要时去读。"


def _app_of(v):
    """临时对话来自哪个应用（#550）：{id, name}，id 只留字母数字和 ._-、以字母数字开头，缺一样就不算。
    translate（#971）：应用要这个对话中英翻译时写 zh（只看中文）或 both（中英对照），不写就不译。
    features（#982）：应用要开的新功能，不写的都不开（appconn.wants）。"""
    if not isinstance(v, dict):
        return None
    aid = re.sub(r"[^\w.-]", "", str(v.get("id") or ""))[:64]
    name = " ".join(str(v.get("name") or "").split())[:40]
    more = {"translate": v["translate"]} if v.get("translate") in translate.SHOWS else {}
    want = appconn.clean_features(v.get("features"))
    if want:
        more["features"] = want
    return {"id": aid, "name": name, **more} if re.match(r"\w", aid) and name else None


def app_bound(app_id):
    """应用绑定的 Agent（#574）：本机的、还在的才算。"""
    aid = (registry.global_config().get("app_agents") or {}).get(app_id)
    a = agents.get(aid) if aid else None
    return a if a and not a.get("account") else None


def app_info(app_id, acct=None, pf=None, others=True):
    """给本机应用（#574）：底座能不能用、本机有哪些 Agent、绑定的是哪个，一次查齐。
    自己画界面的应用靠它就够，不用再取整体状态（#717：底座的默认模型、思考深度，Agent 在不在干活）。
    other_machines：别的电脑上的 Agent（#1081）；别的电脑转来的请求不带，免得那台再去汇总一遍。"""
    if acct:
        raise Problem("只有这台电脑的主人能用。")
    web_busy = {c.get("agent") for c in pf.chats().values() if c.get("busy")} if pf else set()
    used = _agents_used(pf) if pf else {}
    rows = []
    for aid in agents.all_agents():
        a = agents.get(aid)
        if a and not a.get("account"):       # 共享电脑上访客的 Agent 不列
            row = {k: a.get(k) for k in APP_AGENT_FIELDS}
            row["busy"] = aid in web_busy or bool(_busy_of(a))   # 和 Agent 页同一个判断（agent_view）
            row["used_at"] = used.get(aid)
            rows.append(row)
    a = app_bound(_app_id(app_id))
    others = _other_machines(pf) if pf and others else []
    av = sorted(f[:-5] for f in os.listdir(os.path.join(os.path.dirname(__file__), "static", "avatars")) if f.endswith(".webp"))
    st, mods = bases.status(), models_now()
    return {"bases": st, "base_list": base_list(st, mods), "agents": rows, "bound": a["id"] if a else None, "avatars": av,
            "models": mods, "other_machines": others}


APP_AGENT_FIELDS = ("id", "name", "avatar", "seal", "color", "base", "model", "effort", "role")


RECENT_STATE = 20                            # 汇总的整体状态放了多少秒以上，用的同时在后台再算一份


def _recent_state(pf):
    """上次汇总好的整体状态，不等重新算（#1093）：重算一份忙的时候要好几秒，应用打开面板时等不起。
    放久了就在后台再算一份，下次用新的；这个进程还没汇总过才现算。"""
    last = getattr(pf, "merged_last", None)
    if not last:
        return shared_state(pf, None, False)
    if time.time() - last[0] > RECENT_STATE and pf.recent_lock.acquire(blocking=False):
        def again():
            try:
                with registry.snapshot():
                    shared_state(pf, None, False)
            except Exception:
                pass                          # 没算成：下次再试，这次的照用
            finally:
                pf.recent_lock.release()
        threading.Thread(target=again, daemon=True).start()
    return last[1]


def _other_machines(pf):
    """别的电脑上的 Agent（#1081），按电脑分组：[{id, name, online, agents}]。用上次汇总的整体状态（_recent_state），
    离线的电脑用上次取到的；共享电脑上访客的 Agent 不列。只有这一台时是空的，不去汇总。"""
    if len(pf.peers.machines()) < 2:
        return []
    view = _recent_state(pf)
    groups = {m["id"]: {"id": m["id"], "name": m.get("name") or "", "online": bool(m.get("online")), "agents": []}
              for m in view.get("machines") or [] if not m.get("me") and not m.get("shared")}
    for x in view.get("agents") or []:
        g = groups.get(x.get("machine"))
        if g is not None and not x.get("account"):
            g["agents"].append({**{k: x.get(k) for k in APP_AGENT_FIELDS}, "busy": bool(x.get("busy")) and g["online"]})
    return [g for g in groups.values() if g["agents"]]


def _agents_used(pf):
    """{Agent: 最近一次和它聊的时间}（#972），应用排「最近用过」用。只算用户自己和它聊的对话（已完成的也算）：
    定时任务、后台任务、群里被 @、别的 Agent 派的任务，还有应用开了没说过话的都不算。"""
    out = {}
    for cid, m in pf.chats().items():
        aid, at = m.get("agent"), m.get("last_active")
        if not aid or not at or at <= out.get(aid, "") or m.get("schedule") or m.get("account") or m.get("dispatched_from") \
                or not board_mod.top_level(m, cid) or pf._blank_app(("", cid, m, None)):
            continue
        out[aid] = at
    return out


BASE_DESC = {"claude": "Anthropic 的编程 Agent", "codex": "OpenAI 的编程 Agent", "dsh": "DeepSeek 的编程 Agent",
             "kimi": "月之暗面的编程 Agent", "agy": "Google 的编程 Agent", "hermes": "Nous Research 的开源 Agent",
             "pi": "开源的极简编程 Agent", "openclaw": "开源的个人 AI 助手"}


def base_list(st=None, mods=None):
    """应用能选的底座（#616 第三轮）：按顺序列出装了的，带名字、说明、能不能用、模型和思考档位。
    自己画界面的应用（AI Browser 这类）照这个画，不用写死有哪些底座；嵌入页也用同一份。"""
    from . import web as console
    st = st if st is not None else bases.status()
    mods = mods if mods is not None else models_now()
    eff = {"claude": list(console.EFFORTS), "codex": list(console.CODEX_EFFORTS)}
    from . import models
    levels = {"claude": {m[0]: list(console.EFFORTS) for m in mods.get("claude") or []},   # 每个模型能选的思考深度（#1049），没有的按 efforts
              "codex": models.codex_levels()}
    g = registry.global_config()
    out = []
    for b in registry.BASES:
        s = st.get(b)
        if not s or not s.get("installed"):
            continue
        out.append({"id": b, "name": registry.base_name(b), "desc": BASE_DESC.get(b, ""), "ready": bool(s.get("ready")),
                    "need": s.get("need"), "models": [list(m[:3]) for m in (mods.get(b) or [])], "efforts": eff.get(b, []),
                    "model_efforts": levels.get(b, {}), **dict(zip(("default_model", "default_effort"), base_default(b, g)))})
    return out


def base_default(b, g=None):
    """新开临时对话不选模型、思考深度时用的（#717）：ccim config --global 设的优先，没设就是底座自己的默认，都没有为 None。
    和网页选择框显示的「默认」一样（state 的 global + defaults）。"""
    g = registry.global_config() if g is None else g
    pre = {"claude": "", "codex": "codex_"}.get(b)
    if pre is None:                           # DeepSeek Harness、ACP 底座没有模型和思考深度可选
        return None, None
    m, e = _defaults(b, os.path.expanduser("~"))
    return g.get(pre + "model") or m or None, g.get(pre + "effort") or e or None


def _app_id(v):
    return re.sub(r"[^\w.-]", "", str(v or ""))[:64]


def _owner_only(acct):
    if acct:
        raise Problem("只有这台电脑的主人能用。")


def appconn_list(pf, acct=None):
    """设置里的「应用」（#616）：连接过的应用、现在开着没有、默认 Agent。"""
    _owner_only(acct)
    on = pf.live.online()
    rows = []
    for a in appconn.listing():
        b = app_bound(a["id"])
        rows.append(dict(a, online=a["id"] in on, tools=len((on.get(a["id"]) or {}).get("tools") or []),
                         agent=b["id"] if b else None))
    return {"apps": rows}


APPCONN_API = 1   # 应用接入接口的版本，应用打开对话前问 info 时一起拿到


def appconn_info(app_id, acct=None):
    """嵌入页、应用打开对话前问：这个应用连接过没有、登记的来源是什么。本机的应用没连接过就直接调 connect 登记。"""
    _owner_only(acct)
    a = appconn.get(app_id) or {}
    return {"connected": bool(a), "name": a.get("name"), "origin": a.get("origin"), "icon": a.get("icon"), "color": a.get("color"),
            "api": APPCONN_API, "features": sorted(appconn.FEATURES)}


def appconn_connect(b, acct=None):
    _owner_only(acct)
    a, key = appconn.connect(b.get("id"), b.get("name"), b.get("origin"), b.get("icon"), b.get("color"))
    return {"app": a, "key": key, "back": appconn.clean_back(b.get("back")) or None}


def appconn_disconnect(pf, app_id, acct=None):
    _owner_only(acct)
    aid = appconn.disconnect(app_id)
    pf.live.drop(aid)
    m = dict(registry.global_config().get("app_agents") or {})
    if m.pop(aid, None):
        registry.set_global(app_agents=m or None)
    return {}


def appconn_tools(pf, b, headers, acct=None):
    """嵌入页登记应用的工具。本机来的要先连接过；经总控来的由总控管连接。"""
    _owner_only(acct)
    aid = appconn.clean_id(b.get("app"))
    if not headers.get("X-From-Peer"):
        if not appconn.get(aid):
            raise Problem("这个应用还没连接 ccim。")
        appconn.touch(aid)
        appconn.update(aid, b.get("name"), b.get("icon"), b.get("color"))   # 应用改了名字（init 里的 name）：登记跟着改（#1015）
    return pf.live.register(aid, b.get("name"), b.get("client"), b.get("tools") or [])


def app_bind(app_id, agent, acct=None):
    """绑定 / 解绑（agent 为空）应用的 Agent（#574）。"""
    if acct:
        raise Problem("只有这台电脑的主人能用。")
    app_id = _app_id(app_id)
    if not re.match(r"\w", app_id):
        raise Problem("缺少应用。")
    if agent:
        a = agents.get(agent)
        if not a or a.get("account"):
            raise Problem("找不到这个 Agent。")
    m = dict(registry.global_config().get("app_agents") or {})
    if agent:
        m[app_id] = agent
    else:
        m.pop(app_id, None)
    registry.set_global(app_agents=m or None)
    return {"bound": agent or None}

def viewable_copy(key, name):
    """TIFF、HEIC 浏览器多半显示不了（#640）：用 macOS 自带的 sips 转一份 PNG / JPG 放在旁边，带一张小缩略图给输入框显示。
    转不了（不是 macOS、文件坏了）返回 None，照旧当普通文件。多页 TIFF 只转第一页。"""
    ext = os.path.splitext(name)[1].lower()
    fmt = {".tif": "png", ".tiff": "png", ".heic": "jpeg", ".heif": "jpeg"}.get(ext)
    if not fmt or not shutil.which("sips"):
        return None
    new_name = os.path.splitext(name)[0] + (".png" if fmt == "png" else ".jpg")
    dst = os.path.splitext(key)[0] + (".png" if fmt == "png" else ".jpg")
    thumb = dst + ".thumb.jpg"
    try:
        subprocess.run(["sips", "-s", "format", fmt, key, "--out", dst], capture_output=True, timeout=60, check=True)
        subprocess.run(["sips", "-s", "format", "jpeg", "-Z", "240", dst, "--out", thumb], capture_output=True, timeout=30, check=True)
        with open(thumb, "rb") as f:
            data = "data:image/jpeg;base64," + base64.b64encode(f.read()).decode()
        return {"key": dst, "name": new_name, "size": os.path.getsize(dst), "thumb": data}
    except Exception:
        log.warning("转不了 %s", name, exc_info=True)
        if os.path.exists(dst):
            os.remove(dst)
        return None
    finally:
        if os.path.exists(thumb):
            os.remove(thumb)


class Platform:
    quitting = False                          # 进程正在退出
    home = None

    def __init__(self, home, entry):
        self.home, self.entry = home, entry
        self.channel = None
        self.loop = None
        self.store = Store(home)
        self.bridges = {}                     # Agent 编号或 temp:<对话> → Bridge
        self.peer_results = {}                # 别的电脑派来的活：编号 → 结果（还没做完是 None）
        self.peer_runs = {}                   # 编号 → (子对话, 开始时刻)：问结果时带上这期间打开的应用（#337）
        self.ask_done = {}                    # 别的电脑上的群成员 ask_agent 找的人答完了：编号 → 结果（#593）
        self.background = set()
        self.works = set()                    # 派出去、还在做的（work 卡片的 id，#290）
        self.remote_runs = {}                 # 别的电脑正让这台执行的命令（重启会断，#1170）：编号 → 谁让执行的
        self.job_runs = {}                    # 这台在做的任务（jobs.py）：任务编号 → {chat, task, start, wait, state, text}
        self.born = time.time()
        self.inbox = {}                       # 交回主对话、还没轮到处理的结果（#586）：对话 → [(记录, 交给 Agent 的话, 层数)]
        self.held = {}                        # 交回来但没自动处理的（来回太多层）：对话 → [交给 Agent 的话]，用户下次开口时带上
        from .schedules import Schedules
        from .mentions import Mentions
        self.schedules = Schedules(self)
        self.mentions = Mentions(self)
        self.live = appconn.Live(lambda ev: self.channel.events.publish(ev))   # 开着的应用提供的工具（#616）
        # 桌面助理开了、关了：网页重新取整体状态，决定顶部要不要显示上线推送（#1048）
        self.live.on_change = lambda aid: aid == DESK_APP and self._desk_changed()
        # 上次停的时候桌面助理开着：它过一会儿才会重新登记，这段时间先当它还开着（#1048）
        self.desk_mark = os.path.join(registry.pdir(home), "desk-on")
        self.desk_until = time.time() + appconn.ONLINE if os.path.exists(self.desk_mark) else 0
        if self.desk_until:
            t = threading.Timer(appconn.ONLINE + 1, self._desk_late)
            t.daemon = True
            t.start()
        skills_mod.ON_CHANGE.append(lambda: (self.skills_changed(), self.channel.events.publish({"type": "skills", "chat": None})))
        self.cleaner = devices.Cleaner(registry.pdir(home))
        self.storage = storage.Store(registry.pdir(home), lambda: storage.refs_of(self))   # ccim 自己的占用（#1024）
        from . import devpanel                # 开发页（#156）：只在跑开发版的电脑上有
        self.dev = devpanel.Dev(self) if devpanel.enabled() else None
        self.titles = devpanel.Titles(self)  # 任务面板上对话在做的 issue 的标题（#157）
        from .peers import Shared
        self.shared = Shared()                # 同时到的 /api/state 只算一次（#258）
        from .taskindex import TaskIndex
        self.task_index = TaskIndex(self)     # 给应用的任务：哪些在干活、哪些等你处理（#1040）
        self.rows = rowpush.RowPush(self)     # 对话有变化时把这一行推给网页（#798）
        self.merged_last = None               # (什么时候, 上次汇总的整体状态)，见 _recent_state
        self.recent_lock = threading.Lock()
        self._merge_lock = threading.Lock()   # 合并会更新其他电脑的缓存，同一时间只合并一份
        # 整体状态里的底座状态（装没装、登没登录、权限、系统）：过期了先用上次的，后台重查，变了推一条让网页重取（#805）
        self.sysview = Lazy(_sys_view, 10, changed=lambda: self._sys_changed("sys"))

    def handlers(self):
        return {"platform": self}

    def _dev_loop(self):
        """开发页的数据（要问 GitHub）在后台定时刷新，红点读缓存。"""
        from . import devpanel
        while True:
            before = self.dev.badge()
            self.dev.refresh()
            if self.dev.badge() != before:
                self.dev._publish()
            time.sleep(devpanel.REFRESH)

    def _dev(self):
        if not self.dev:
            raise Problem("这台电脑上没有 ccim 的代码目录，开发页和上线要在开发用的电脑上用。")
        return self.dev

    def _sys_changed(self, kind):
        """后台重查出来和上次不一样：推一条，网页会重新取整体状态。还没接上渠道（测试里）就不推。"""
        ch = getattr(self, "channel", None)
        if ch is not None:
            ch.events.publish({"type": kind, "chat": None})

    def desk_on(self):
        return DESK_APP in self.live.online() or time.time() < self.desk_until

    def _desk_changed(self):
        """桌面助理开了、关了：记下来给下次启动用，网页重新取整体状态。"""
        self.desk_until = 0
        try:
            if DESK_APP in self.live.online():
                open(self.desk_mark, "w").close()
            elif os.path.exists(self.desk_mark):
                os.remove(self.desk_mark)
        except OSError:
            log.exception("记桌面助理开没开出错")
        self._sys_changed("dev")

    def _desk_late(self):
        """重启后一直没等到桌面助理登记：当它关了。"""
        if self.desk_until:
            self._desk_changed()

    def attach(self, channel):
        self.channel = channel
        from . import upgrade
        upgrade._shown.changed = lambda: self._sys_changed("dev")   # 版本信息变了：和开发页有变化一样推（#805）
        from . import runtime
        runtime.describe_changed = lambda: self._sys_changed("sys")   # 渠道进程跑的版本变了
        channel.events.on_publish.append(self.shared.changed)
        channel.events.on_publish.append(self.rows.touch)   # 对话有变化：稍后把这一行推给网页（#798）
        self.loop = asyncio.get_event_loop()
        self.schedules.start()                # 到点就跑的定时任务
        from .peers import Peers
        self.peers = Peers(self)
        channel.logs.namer = self.mentions.known_name
        self.peers.start()
        try:                                  # 项目复制成群聊（只做一次）
            from . import groups
            groups.migrate_projects(self)
        except Exception:
            log.exception("项目复制成群聊出错")
        try:
            self._split_old_subs()
            self._split_direct_subs()
        except Exception:
            log.exception("子对话另开成独立对话出错")
        try:
            self._stars_to_pins()
        except Exception:
            log.exception("星标转成置顶出错")
        self.background.add(asyncio.ensure_future(self._models()))
        threading.Thread(target=self._warm, daemon=True).start()
        self.background.add(asyncio.ensure_future(self._cleanup_loop()))
        self.background.add(asyncio.ensure_future(self._limit_loop()))
        try:
            jobs.recover(self)                # 派出去还没交回的任务接着盯（#960）
        except Exception:
            log.exception("接着盯派出去的任务出错")
        if self.dev:
            threading.Thread(target=self._dev_loop, daemon=True).start()
        channel.kb_dirs_of = self.kb_dirs_of      # 挂在对话上的文件夹（#851）
        from . import board                   # 任务面板（#48）：每轮回答完更新一句话进度
        def on_answer(cid):
            self._doc_agent_vers(cid)
            self.background.add(asyncio.ensure_future(board.refresh_brief(self, cid)))
        channel.on_answer = on_answer
        st = registry.read_state(self.home)
        if not st.get("board_seen_init"):    # 第一次：已有的对话都算看过
            chats = self.chats()
            for m in chats.values():
                m.setdefault("seen_at", time.time())
            self.store.write(chats)
            registry.write_state(self.home, board_seen_init=True)
        self._sides_seen_init()
        self.sync_wake = threading.Event()
        threading.Thread(target=self._skill_sync_loop, daemon=True).start()
        threading.Thread(target=self._diary_flush_loop, daemon=True).start()   # 暂存的日记补写（#376）
        tokens.start()                        # 任务面板的 Token 用量（#240），第一次要读一会儿，放后台
        threading.Thread(target=self.task_index.check_loop, daemon=True).start()   # 任务索引：启动后建一次，之后隔几分钟对一次（#1040）
        channel.events.tag = lambda ev: share.tag(self, ev)

    def _sides_seen_init(self):
        """以前的侧边对话没记过看没看：都算看过，只从之后的新回答开始提醒（#1178）。新开的建的时候就有 seen_at。"""
        chats = self.chats()
        old = [m for m in chats.values() if m.get("side_of") and "seen_at" not in m]
        for m in old:
            m["seen_at"] = time.time()
        if old:
            self.store.write(chats)

    # ----- 平台 Skill 在几台电脑之间同步（#101） -----

    def _skill_sync_loop(self):
        """问在线的其他电脑要平台 Skill（#101）的清单，比自己新的拉过来。有改动时对方会叫我马上拉（skills_changed），
        定时这一下只是兜底（漏了通知、对方刚上线），所以隔 SKILL_SYNC_EVERY 秒一次就够（#1047，以前 30 秒）。"""
        time.sleep(15)
        while True:
            for m in self.peers.machines():
                if m["me"] or not m.get("online"):
                    continue
                try:
                    st, _, data = self.peers.forward(m["id"], "GET", "/api/skills/manifest", b"", {})
                    if st != 200:
                        continue
                    pull, drop, tombs = skills_mod.wanted(json.loads(data))
                    contents = {}
                    if pull:
                        st, _, data = self.peers.forward(m["id"], "POST", "/api/skills/export", json.dumps({"keys": pull}).encode(),
                                                         {"Content-Type": "application/json"})
                        contents = json.loads(data) if st == 200 else {}
                    if skills_mod.apply(contents, drop, tombs):
                        log.info("Skill从「%s」同步了 %d 项，删了 %d 项", m["name"], len(contents), len(drop))
                        self.channel.events.publish({"type": "skills", "chat": None})
                except Exception:
                    log.debug("Skill同步出错（%s）", m.get("name"), exc_info=True)
            self.sync_wake.wait(SKILL_SYNC_EVERY)
            self.sync_wake.clear()

    def skills_changed(self):
        """这台电脑上改了平台 Skill：叫在线的其他电脑马上来拉。"""
        def go():
            for m in self.peers.machines():
                if not m["me"] and m.get("online"):
                    try:
                        for path in SYNC_NOW:
                            if self.peers.forward(m["id"], "POST", path, b"{}", {"Content-Type": "application/json"})[0] == 200:
                                break
                    except Exception:
                        pass
        threading.Thread(target=go, daemon=True).start()

    def _issue(self, cid, m, summ):
        if not board_mod.top_level(m, cid):
            return None
        try:
            from . import devpanel
            ats = summ.get("user_ats") or [0]
            return devpanel.issue_of(self, cid, m, since=ats[0])
        except Exception:
            log.debug("认 issue 出错", exc_info=True)
            return None

    def _board_marks(self, cid, m, summ=None):
        if summ is None:
            summ = board_mod.summary(self.channel.logs, cid)
        kind = board_mod.board_kind(self.channel.logs, cid, m, summ)   # 算不算、怎么算只看这一个口径（#526）
        if kind == "direct":                   # 群成员的子对话里直接聊的那一轮（#409）：答完在它的列表里提示，任务面板也算它（#417）
            return {"attention": board_mod.attention(m, summ), "unread": board_mod.unread(m, summ), "direct": True,
                    "ask": board_mod.ask_preview(summ.get("last_user"))}
        if not kind:                           # 群里 @ 它的那一轮：只在群聊里提示，子对话不重复
            return {"attention": None, "unread": False, "ask": ""}
        rounds = summ.get("rounds") or 0
        members = self.mentions.crew(cid, m)
        crew = [x for x in members if not x.get("limit")]
        paused = [x for x in members if x.get("limit")]
        # 只剩成员在等额度时，别把上次回答重新列成待处理。此后其他人的新回答照常显示。
        stale = any((x["limit"].get("at") or 0) >= summ.get("answer_at", 0) for x in paused)
        sched = bool(summ.get("sched_last"))   # 定时任务发起的那一轮（#447）：任务面板不算，你在里面回了话才算
        att = board_mod.attention(m, summ)
        marks = {"attention": None if (crew or stale) and att != "ask" else att, "unread": board_mod.unread(m, summ),
                 "ask": board_mod.ask_preview(summ.get("last_user")), "last_by": summ.get("last_by"), "crew": crew,
                 "rounds": rounds, "answered": not stale and board_mod.answered(m, summ), "sched_turn": sched}
        if m.get("dispatched_from") and summ.get("direct"):
            marks["talked"] = True             # 派出来的任务，最近一轮是你自己进去说的（#1167）：它的新回复照常提醒
        if paused:
            marks["limited_crew"] = [{"agent": x["agent"], "until": x["limit"].get("until"),
                                      "text": limits.text(x["limit"].get("until") or 0)} for x in paused]
        return marks


    def read_again(self, cid, of):
        """没译成的那条回答再译一次（#966）。"""
        self.meta(cid)
        r = next((r for r in self.channel.logs.read(cid) if r.get("type") in ("answer", "mention") and r.get("tid") == of), None) if of else None
        if not r or not r.get("text"):
            raise Problem("找不到这条回答。")
        self.channel._read_zh(cid, r)
        return {}

    def dismiss(self, cid):
        """任务面板里「知道了」：不再等你处理，不算看过（#65）。"""
        chats = self.chats()
        if cid in chats:
            chats[cid]["dismissed_at"] = time.time()
            self.store.write(chats)
        return {}

    async def set_people(self, cid, who, add=(), remove=(), join=None):
        """群聊拉人、移人、同意 / 不同意邀请（#419）。在群里的访客变了，这个群的会话换成新的权限重新接上。"""
        try:
            if join is not None:
                out = people.join(self, cid, who, join)
            elif remove:
                out = people.remove(self, cid, who, remove)
            else:
                out = people.add(self, cid, who, add)
        except people.Denied as e:
            raise Problem(str(e))
        self.channel.events.publish({"type": "group", "chat": people.root(self, cid)})   # 开着的网页重新取，别人的列表刷新
        return out

    def people_seen(self, cid, acct):
        """看过这个对话：被拉进群的人各记各的（#419），建群的人照旧记 seen_at。"""
        # HTTP 线程检查权限后可能还要排队。轮到写时在主循环重新取，不能把请求到达时的旧对话写回去。
        with registry.snapshot():
            chats = self.chats()
            if cid not in chats:
                return {}
            who = people.me(acct)
            member = people.state_of(self, cid, who) in ("in", "invited")
        row = dict(chats[cid])
        if member:
            row["seen_of"] = {**(row.get("seen_of") or {}), who: time.time()}
        else:
            row["seen_at"] = time.time()
        self.store.write({**chats, cid: row})
        if row.get("side_of"):                # 侧边对话看过了：主对话那一行的标记跟着变（#1178）
            self.rows.push(row["side_of"])
        return {}

    def _agent_bridges(self, aid):
        """这个 Agent 的 Bridge：本身、项目目录里的（@）、访客的（#）、侧边对话的（|）。"""
        return [b for key, b in self.bridges.items() if key == aid or key.startswith(aid) and key[len(aid)] in "@#|"]

    def relaunch_agent(self, aid):
        """Agent 改了要换启动参数的设置（chrome、角色说明）：它已经开着的对话下一条消息时按原会话续接，带上新参数。"""
        for b in self._agent_bridges(aid):
            for c in b.chats.values():
                c.reconnect = True

    def mate_chat(self, aid):
        """项目 Agent 转为 AI 员工（#900）：最近那个对话放进个人空间接着聊，别的原样留着。已经在个人空间聊过的不动。"""
        chats = self.chats()
        mine = [(cid, m) for cid, m in chats.items() if m.get("agent") == aid and board_mod.top_level(m, cid)
                and not any(m.get(k) for k in ("archived", "hidden", "members", "people", "company", "staff", "schedule", "pocket", "app", "temp"))]   # company / staff：一人公司（已下线）留下的对话
        if any(m.get("space_chat") for _, m in mine):
            return
        old = [(m.get("last_active") or "", cid) for cid, m in mine if (board_mod.summary(self.channel.logs, cid) or {}).get("ever_direct")]
        if old:
            chats[max(old)[1]]["space_chat"] = True
            self.store.write(chats)

    def agent_chats(self, aid, keys=None, channels=False):
        """改 Agent 的这些设置会影响到的对话（#387）：聊过、没完成、没单独设置这几项（keys 为空就不看这条）。
        channels：连它接的飞书、微信里聊过的一起数（只读，由它们的进程自己照办）。"""
        sid = registry.sid_key((agents.get(aid) or {}).get("base"))
        free = lambda m: not keys or any(not m.get(k) and k not in (m.get("keep") or {}) for k in keys)
        out = [cid for cid, m in self.chats().items()
               if m.get("agent") == aid and m.get(sid) and not m.get("archived") and not m.get("hidden") and free(m)]
        for kind, proc, path in agents.linked_paths(aid) if channels else ():
            chats = registry.read_state(proc).get("chats") or {}
            chats = (chats.get(path) or {}) if kind == "weixin" else chats
            out += [f"{kind}:{c}" for c, m in chats.items() if isinstance(m, dict) and m.get(sid) and free(m)]
        return out

    def keep_dir(self, aid, path):
        """Agent 换了工作目录（#387）：聊过的对话还在原来的目录接着聊（会话记录按目录存），新对话用新的。"""
        chats = self.chats()
        sid = registry.sid_key((agents.get(aid) or {}).get("base"))
        for m in chats.values():
            if m.get("agent") == aid and m.get(sid) and not m.get("cwd"):
                m["cwd"] = path
        self.store.write(chats)

    def apply_agent(self, aid, keys, before, live):
        """Agent 的模型、思考深度改了（#387）。live：已开的对话下一条消息起换上新的；否则它们留着改之前 Agent 的值。"""
        a = agents.get(aid) or {}
        if not live:
            chats = self.chats()
            for cid in self.agent_chats(aid, keys):
                m = chats[cid]
                m["keep"] = {**(m.get("keep") or {}), **{k: before.get(k) for k in keys if not m.get(k)}}
            self.store.write(chats)
        for b in self._agent_bridges(aid):
            b.entry.update({k: a.get(k) for k in keys})
            if live:
                for c in b.chats.values():
                    c.refollow(keys)

    # ----- 临时对话保存为 Agent（#318） -----

    def adoptable(self, cid):
        """能不能归到新 Agent 名下；能的话返回 (底座, 它现在的目录, 用户有没有选过目录)。"""
        m = self.chats().get(cid)
        if not m or not m.get("temp") or m.get("agent"):
            raise Problem("只有临时对话能保存为 Agent。")
        if m.get("helper") or m.get("side_of"):
            raise Problem("这个对话不能保存为 Agent。")
        if m.get("busy"):
            raise Problem("它还在干活，等这一轮做完再保存。")
        t = m["temp"]
        return t.get("base") or "claude", self.chat_dir(cid), bool(t.get("dir"))

    async def adopt_chat(self, cid, aid):
        """对话归到 Agent 名下：会话编号存在对话状态里，不动；目录和 Agent 的不一样就记在对话上，接着在原目录聊，会话才接得上。"""
        a = agents.get(aid)
        path = self.chat_dir(cid)
        b = self.bridges.pop("temp:" + cid, None)
        c = b and b.chats.pop(cid, None)
        if c:
            await c.stop()
            if c.worker:
                c.worker.cancel()
        chats = self.chats()
        m = chats[cid]
        m.pop("temp", None)
        m["agent"] = aid
        if os.path.realpath(path) != os.path.realpath(agents.cwd(a)):
            m["cwd"] = path
        self.store.write(chats)

    async def draft_agent(self, cid):
        """按对话内容起草 Agent 的名字和角色说明。"""
        from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, TextBlock, query
        from .session import CLI
        rows = [r for r in self.channel.logs.read(cid) if r.get("type") in ("user", "answer") and r.get("text")]
        lines = [("用户：" if r["type"] == "user" else "助手：") + r["text"].strip()[:1500] for r in rows]
        talk = "\n\n".join(lines)
        if len(talk) > 12000:
            talk = talk[:4000] + "\n\n……\n\n" + talk[-8000:]
        if not talk:
            return {"name": "", "role": ""}
        opts = ClaudeAgentOptions(model="sonnet", max_turns=1, allowed_tools=[], setting_sources=[],
                                  cwd=os.path.expanduser("~"), cli_path=CLI, permission_mode="default", env=board_mod.PLAIN_TEXT,
                                  extra_args={"no-session-persistence": None})
        text = ""
        async for msg in query(prompt=DRAFT_PROMPT.format(talk=talk), options=opts):
            if isinstance(msg, AssistantMessage):
                text += "".join(b.text for b in msg.content if isinstance(b, TextBlock))
        name, _, role = text.strip().partition("\n")
        name = name.partition("：")[2] if name.startswith("名字") else name
        role = role.strip()
        role = role.partition("：")[2].strip() if role.startswith("角色说明") else role
        return {"name": " ".join(name.split()).strip("「」\"'“”")[:20], "role": role[:2000]}

    def set_kb_dir(self, cid, path, label=None, count=None, prompt=None, remove=False):
        """把工作目录里的一个文件夹挂到对话上当知识库（#851，应用发来的）：同一个 path 再挂就更新，remove 取下。
        挂上、取下后下一条消息起生效。"""
        chats = self.chats()
        if cid not in chats:
            raise Problem("找不到这个对话。")
        if not isinstance(path, str) or not path.strip():
            raise Problem("选一个文件夹。")
        root = self._ws_root(cid)
        try:
            full = workspace.resolve(root, path)
        except workspace.Problem:
            raise Problem("这个文件夹不在对话的工作目录里。")
        rel = os.path.relpath(full, os.path.realpath(root)).replace(os.sep, "/")
        rel = "" if rel == "." else rel
        cur = [x for x in chats[cid].get("kb_dirs") or [] if isinstance(x, dict) and x.get("path") != rel]
        if not remove:
            if not os.path.isdir(full):
                raise Problem("找不到这个文件夹。")
            name = " ".join(str(label or "").split())[:40] or os.path.basename(full) or "知识库"
            item = {"path": rel, "label": name, "prompt": str(prompt or "")[:4000]}
            if isinstance(count, int) and count >= 0:
                item["count"] = count
            old = [x.get("path") for x in chats[cid].get("kb_dirs") or [] if isinstance(x, dict)]
            cur.insert(old.index(rel) if rel in old else len(cur), item)     # 更新的留在原来的位置
            if len(cur) > 8:
                raise Problem("一个对话最多挂 8 个知识库。")
        if cur:
            chats[cid]["kb_dirs"] = cur
        else:
            chats[cid].pop("kb_dirs", None)
        self.store.write(chats)
        try:
            self._bridge(cid).chat(cid, "p2p").reconnect = True     # 下一条消息开始带上
        except Problem:
            pass
        return {"kb_dirs": cur}

    def kb_dirs_of(self, cid):
        """挂在对话上、还在的文件夹：[(名字, 绝对路径, 应用写的说明)]。"""
        m = self.chats().get(cid) or {}
        if not m.get("kb_dirs"):
            return []
        try:
            root = self._ws_root(cid)
        except Problem:
            return []
        out = []
        for x in m["kb_dirs"]:
            try:
                full = workspace.resolve(root, x.get("path") or "")
            except (workspace.Problem, OSError, TypeError):
                continue
            if os.path.isdir(full):
                out.append((x.get("label") or os.path.basename(full), full, x.get("prompt") or ""))
        return out

    # ----- 已完成的对话到期清理（#26；#369 以前叫归档） -----

    async def _cleanup_loop(self):
        await asyncio.sleep(60)
        while True:
            try:
                await self.cleanup_archived()
            except Exception:
                log.exception("清理已完成的对话出错")
            await asyncio.sleep(3600)

    async def _limit_loop(self):
        """额度用完停下的对话（#563）：刷新后一个一个唤醒，接着做原来的事。"""
        last = 0
        while True:
            await asyncio.sleep(20)
            if drain.closed(self.home):       # 正要重启：起来后再唤醒（#1170）
                continue
            try:
                last = self.wake_limited(last) or last
            except Exception:
                log.exception("唤醒额度用完的对话出错")

    def wake_limited(self, last=0, now=None):
        """到点了就唤醒在等额度的对话（先放一个试试，没问题再放剩下的，见 limits.due），返回唤醒的时刻；没唤醒返回 None。"""
        now = now or time.time()
        chats = self.chats_view()             # 每隔几秒查一次：只读，要清掉过期的再取一份能改的
        waiting, drop = [], []
        for cid, m in chats.items():
            lim = m.get("limit")
            if not isinstance(lim, dict):
                continue
            if m.get("archived") or now - (lim.get("at") or 0) > limits.KEEP:
                drop.append(cid)
            elif not m.get("busy"):
                waiting.append((cid, lim))
        if drop:
            chats = self.chats()
            for cid in drop:
                if cid in chats:
                    chats[cid].pop("limit", None)
            self.store.write(chats)
        woke = False
        for cid in limits.due(waiting, last, now):
            woke = self._wake_one(cid) or woke
        return now if woke else None

    def _wake_one(self, cid):
        from .session import Task
        try:
            c = self._bridge(cid).chat(cid, "p2p")
        except Problem:                       # Agent 删掉了
            c = None
        chats = self.chats()
        chats[cid].pop("limit", None)
        self.store.write(chats)
        if not c or c.busy:                   # 已经有人接着在做了
            return False
        log.info("[%s] 额度刷新了，接着做", cid[-6:])
        self.channel._emit(cid, self.channel.logs.append(cid, {"type": "note", "text": "额度刷新了，接着做刚才没做完的事"}))
        task = Task(limits.RESUME)
        task.free = self._nobody_waits(cid) and not getattr(c, "parked", None)
        c.submit(task)
        m = chats[cid]
        if (m.get("mention_of") and not (m.get("side_at") or m.get("remote_project"))
                and not board_mod.summary(self.channel.logs, cid).get("direct")):
            # 重启会丢掉内存里等结果的任务。只把原群接到这次唤醒上，已有的监听由 resumed 跳过。
            self.mentions.resumed(cid, task)
        jobs.resumed(self, cid, task)
        for rid, (sub, _) in list(self.mentions.tasks.items()):   # 群里等着它的那条：不再写「几点后继续」
            if sub == cid and rid in self.mentions.where:
                g = self.mentions.where[rid][0]
                if g in chats:
                    self.channel._emit(g, self.channel.logs.append(g, {"type": "mention", "id": rid, "limit": None}))
        return True

    def _nobody_waits(self, cid):
        """这个对话做完不用交结果给谁：不是群成员的，也没有派来还没交回的任务（#1151）。"""
        m = self.chats().get(cid) or {}
        return not m.get("mention_of") and all(j.get("state") for j in (m.get("jobs_in") or {}).values())

    async def resume_cut(self, cid):
        """重启打断的对话（#644）：和额度刷新后一样，留一条说明、接着做。对话或 Agent 删掉了、已经有人接着聊了就不动。"""
        from .runtime import resume_text
        from .session import Task
        if cid not in self.chats():
            return False
        try:
            c = self._bridge(cid).chat(cid, "p2p")
        except Problem:
            return False
        if c.busy:
            return False
        log.info("[%s] 重启打断了，接着做", cid[-6:])
        self.channel._emit(cid, self.channel.logs.append(cid, {"type": "note", "text": "ccim 重启好了，接着做刚才没做完的事"}))
        task = Task(resume_text(self.chats().get(cid) or {}))
        task.free = self._nobody_waits(cid)
        c.submit(task)
        self.mentions.resumed(cid, task)      # 群成员的对话：群里那条也接上（#825）
        jobs.resumed(self, cid, task)         # 派来的任务：做完照样交回（#960）
        return True

    async def adopt(self):
        """平台刚起来：把重启前留给托管进程的会话接回来（#1151）。返回接上了的对话。要在开始收消息之前做。"""
        from . import keep
        self.channel.platform = self
        taken, chats, cards = set(), self.chats(), []
        for card in await asyncio.to_thread(keep.found, self.home):
            if card.get("chat") in chats and not any(c["chat"] == card["chat"] for c in cards):
                cards.append(card)
            else:                             # 对话删了，或者同一个对话有更新的
                self.background.add(asyncio.ensure_future(keep.drop(card)))

        async def one(card):
            cid, link = card["chat"], keep.Link(card=card)
            try:
                await link.connect()
                if (link.info.get("tries") or 0) >= keep.MAX_TRIES:
                    raise RuntimeError("接了几次都没做完")
                chat = self._bridge(cid).chat(cid, "p2p")
                if not link.begun and not link.info.get("tasks"):
                    await link.close()        # 没有接得上的一轮，也没有后台任务：会话重新接，只把排着的消息接着做
                    for x in link.queued:
                        chat.submit(x["text"], x.get("reply_to"))
                    return
            except Exception:
                log.warning("[%s] 重启前的会话没接上", cid[-6:], exc_info=True)
                if link.ready:
                    await link.close()
                return
            # 正在做的那一轮没接上：和以前一样，唤醒它接着做
            chat.take(link, lambda: self.background.add(asyncio.ensure_future(self.resume_cut(cid))) if link.begun else None)
            taken.add(cid)
        await asyncio.gather(*(one(c) for c in cards))
        return taken

    async def cleanup_archived(self):
        now = time.time()
        chats = self.chats()                  # 以前标的没记时间：从现在算起
        if any(m.get("archived") and not m.get("archived_at") for m in chats.values()):
            for m in chats.values():
                if m.get("archived") and not m.get("archived_at"):
                    m["archived_at"] = now
            self.store.write(chats)
        marks = registry.read_state(self.home).get("marks") or {}
        if any(mk.get("archived") and not mk.get("archived_at") for mk in marks.values()):
            for mk in marks.values():
                if mk.get("archived") and not mk.get("archived_at"):
                    mk["archived_at"] = now
            registry.write_state(self.home, marks=marks)
        recs, rows = self._done_read(), {}
        if any(mk.get("archived") and cid not in recs for cid, mk in marks.items()):   # 读终端对话要很久：放线程里，别占着主循环（#1159）
            try:
                rows = {r["id"]: r for r in await asyncio.to_thread(self.external_chats, terminal=True)}
            except Exception:
                log.warning("补完成记录时读别处的对话出错", exc_info=True)
        self._done_backfill(rows)             # 先把完成记录记全，清理掉的对话统计和复盘里还在（#369）
        days = archive_days()
        if not days:
            return
        for cid, m in list(self.chats().items()):
            if m.get("archived") and not m.get("busy") and (delete_at(m, days) or now + 1) <= now:
                log.info("已完成的对话到期，清理：%s", m.get("title") or cid)
                try:
                    await self.delete_chat(cid, auto=True)
                except Exception:                 # 这次没删成（比如磁盘满了记不下发过的文件）：留着，下次到期检查再试
                    log.warning("到期的对话这次没删成：%s", cid, exc_info=True)
        due = [cid for cid, mk in marks.items() if mk.get("archived") and not mk.get("hidden")]
        if due:
            active = await asyncio.to_thread(self._ext_active, due)
            marks = registry.read_state(self.home).get("marks") or {}   # 查的时候用户可能改了标记：拿新的改，不盖回去
            changed = False
            for cid in due:
                at = delete_at({**(marks.get(cid) or {}), "last_active": active.get(cid)}, days)
                if at and at <= now:
                    marks[cid]["hidden"] = True
                    changed = True
            if changed:
                registry.write_state(self.home, marks=marks)

    def _ext_active(self, cids):
        """这几个别处的对话最近什么时候活跃：{编号: 时间}。只看要查的这几个，不把所有终端对话读一遍——
        对话多的电脑上那要一分多钟（#1159）。终端、桌面端的看会话文件的修改时间。"""
        from . import handoff
        out = {r["id"]: r.get("last_active") for r in self.external_chats() if r["id"] in cids}
        for cid in cids:
            p = None if out.get(cid) else handoff.transcript_path(cid[2:])
            if p:
                try:
                    out[cid] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(p)))
                except OSError:
                    pass
        return out

    # ----- 完成记录（#369）：标为已完成时记一条，取消就删；对话被清理掉后还留着 -----

    def _done_write(self, recs):
        import tempfile
        path = board_mod.done_file(self)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".done.", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(recs, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)

    def _done_read(self):
        try:
            with open(board_mod.done_file(self), encoding="utf-8") as f:
                recs = json.load(f)
            return recs if isinstance(recs, dict) else {}
        except (OSError, ValueError):
            return {}

    def _done_entry(self, cid, at, row=None):
        """完成记录里的一条：完成时间、当时的标题、Agent、来源；访客的对话记下是谁的（对话清理掉后还要按人分）。"""
        if cid.startswith("x:"):
            if row is None:
                try:
                    row = self._external(cid)
                except Problem:
                    row = {}
            mk = (registry.read_state(self.home).get("marks") or {}).get(cid) or {}
            return {"at": at, "title": mk.get("title") or row.get("title") or "别处的对话", "agent": row.get("agent"),
                    "source": row.get("source")}
        v = row if row is not None else self.chat_view(cid)
        return {"at": at, "title": v.get("title") or "新对话", "agent": v.get("agent"), "source": v.get("source"),
                "account": share.chat_owner(self, cid)}

    def _done_mark(self, cid, on, at=None, row=None):
        recs = self._done_read()
        if on:
            try:
                recs[cid] = self._done_entry(cid, at or time.time(), row)
            except Problem:
                return
        elif recs.pop(cid, None) is None:
            return
        self._done_write(recs)

    def _done_backfill(self, rows):
        """以前就标了（那时叫归档）、还没进完成记录的，按标的时间补上。rows：别处的对话，编号 → 那一行。"""
        recs = self._done_read()
        chats = self.chats()
        marks = registry.read_state(self.home).get("marks") or {}
        miss = [cid for cid, m in chats.items() if m.get("archived") and m.get("archived_at") and cid not in recs]
        xmiss = [cid for cid, mk in marks.items() if mk.get("archived") and mk.get("archived_at") and cid not in recs]
        if not miss and not xmiss:
            return
        for cid in miss:
            recs[cid] = self._done_entry(cid, chats[cid]["archived_at"])
        for cid in xmiss:
            recs[cid] = self._done_entry(cid, marks[cid]["archived_at"], rows.get(cid) or {})
        self._done_write(recs)

    def _stars_to_pins(self):
        """置顶和星标合成一个（#347）：以前只加了星标的转成置顶，排在原来置顶的后面。"""
        chats = self.chats()
        low = max([m["pin"] for m in chats.values() if m.get("pin") is not None] + [0])
        moved = 0
        for m in chats.values():
            if m.pop("star", None) is not None:
                moved += 1
                if m.get("pin") is None and not m.get("archived"):
                    low += 1
                    m["pin"] = low
        if moved:
            self.store.write(chats)
        marks = registry.read_state(self.home).get("marks") or {}
        if any("star" in m for m in marks.values()):
            for m in marks.values():
                if m.pop("star", None) and m.get("pin") is None and not m.get("archived"):
                    low += 1
                    m["pin"] = low
            registry.write_state(self.home, marks=marks)

    def _warm(self):
        """先把终端对话读一遍（认分叉要读对话记录，第一次慢），打开 Agent 页时就快了。"""
        try:
            self.external_chats(terminal=True)
        except Exception:
            log.exception("读终端对话出错")

    async def _models(self):
        """能选的模型列表：启动时、之后每天问一次 Claude Code。"""
        from . import models
        while True:
            if models.stale():
                await models.refresh()
            await asyncio.sleep(3600)

    # ----- 对话 -----

    def chats(self):
        return self.store.read()

    def chats_view(self):
        """只读的对话状态，不复制（#821）：只用来查，绝不能改里面的东西。"""
        view = getattr(self.store, "view", None)
        return view() if view else self.chats()

    def app_translate(self, cid):
        """这个对话自己的翻译设置：应用开的由应用定（#971），用 /cn2en 单独设的（#973）；都不是返回 None。"""
        return translate.single(self.chats_view(), cid)

    def meta(self, cid):
        """这个对话的记录，一份能改的副本：只复制这一个，不复制整份对话状态（#821）。"""
        c = self.chats_view().get(cid)
        if not c:
            raise Problem("找不到这个对话。")
        return marshal.loads(marshal.dumps(c))

    def chat_dir(self, cid):
        """这个对话在哪个目录里干活（工作区的根，#206）。和 _bridge 里一样算，只是不建目录、不开会话。"""
        m = self.meta(cid)
        if m.get("agent"):
            a = agents.get(m["agent"])
            if not a:
                raise Problem("这个对话的 Agent 已经删掉了。")
            return m.get("cwd") or agents.cwd(a)
        t = m.get("temp") or {}
        return t.get("dir") or os.path.join(registry.HOME, "scratch", t.get("scratch") or cid)

    def _ws_root(self, cid):
        root = self.chat_dir(cid)
        if share.chat_owner(self, cid) and os.path.realpath(root) in (workspace.HOME, "/"):
            raise Problem("这个对话的工作目录不能在这里打开。")     # 访客的对话：工作目录是整个主目录时不给看
        os.makedirs(root, exist_ok=True)
        return root

    def turn_call(self, fn, cid, turn, *args):
        """这一轮改动的对比、撤销（#617）：对话要是这台电脑上、看得到的。"""
        self.meta(cid)
        if not turn:
            raise Problem("缺少是哪一轮。")
        if fn is turnsnap.revert and not (args[2] if len(args) > 2 else False) and self.meta(cid).get("busy"):
            raise Problem("它还在干活，先停下再撤销。")
        try:
            return fn(cid, str(turn), *args)
        except turnsnap.Problem as e:
            raise Problem(str(e))
        except PermissionError:
            raise Problem("没有权限。")
        except OSError as e:
            raise Problem(f"没做成：{e.strerror or e}")

    def ws_call(self, cid, fn, *args):
        try:
            return fn(self._ws_root(cid), *args)
        except workspace.Problem as e:
            raise Problem(str(e))
        except PermissionError:
            raise Problem("没有权限。")
        except FileExistsError:
            raise Problem("已经有同名的了。")
        except OSError as e:
            raise Problem(f"没做成：{e.strerror or e}")

    def _prof(self, aid):
        """档案页（#989）：按 Agent 看，目录是它自己的工作目录。"""
        a = agents.get(aid or "")
        if not a or a.get("shared"):
            raise Problem("找不到这个 Agent。")
        return a, agents.cwd(a), a.get("base") or "claude"

    def prof_call(self, fn, *args):
        try:
            return fn(*args)
        except profile.Problem as e:
            raise Problem(str(e))
        except PermissionError:
            raise Problem("没有权限。")
        except OSError as e:
            raise Problem(f"没做成：{e.strerror or e}")

    def profile_memory(self, aid):
        _, root, base = self._prof(aid)
        return self.prof_call(profile.memory, root, claude_memory_dir(root), base)

    def profile_mem(self, op, aid, kind, name, text=None, mtime=None):
        _, root, base = self._prof(aid)
        md = claude_memory_dir(root)
        if op == "read":
            return self.prof_call(profile.mem_read, root, md, base, kind, name)
        if op == "save":
            return self.prof_call(profile.mem_save, root, md, base, kind, name, text, mtime)
        return self.prof_call(profile.mem_delete, root, md, base, name)

    def _prof_rows(self, aid, titled=True):
        """这个 Agent 在这台电脑上所有对话里做出的文件。"""
        view = self.chats_view()
        chats = [c for c, x in view.items() if x.get("agent") == aid and not c.startswith("x:")]
        return profile.outputs(chats, self.channel.logs._f, (lambda c: (view.get(c) or {}).get("title") or "") if titled else (lambda c: ""))

    def profile_outputs(self, aid):
        self._prof(aid)
        return {"rows": self.prof_call(self._prof_rows, aid)}

    def profile_ws(self, aid):
        """另带一个能打开工作区的对话：这个 Agent 最近的、就在它自己目录里干活的那个。"""
        _, root, _ = self._prof(aid)
        out = self.prof_call(profile.ws_summary, root, self._prof_rows(aid, False))
        real = os.path.realpath(root)
        mine = sorted(((str(x.get("last_active") or ""), c) for c, x in self.chats_view().items()
                       if x.get("agent") == aid and not c.startswith("x:") and not x.get("mention_of") and not x.get("side_of")), reverse=True)
        out["chat"] = next((c for _, c in mine if os.path.realpath(self.chat_dir(c)) == real), None)
        return out

    def ws_paths(self, cid, items, outside=False):
        """回答里写到的路径（workspace.paths）；在挂着的文件夹知识库里的文件带上 kb：{label, path（在那个文件夹里的路径）}（#986）。
        outside：这台电脑的主人自己看时，工作目录外的绝对路径也认（#1084），访客的对话不认。"""
        out = self.ws_call(cid, workspace.paths, items, bool(outside) and not share.chat_owner(self, cid))
        dirs = sorted(self.kb_dirs_of(cid), key=lambda x: -len(x[1]))     # 文件夹套着文件夹时算里面那个
        for v in out["paths"].values():
            d = None if v["dir"] else next((x for x in dirs if v["path"].startswith(x[1].rstrip(os.sep) + os.sep)), None)
            if d:
                v["kb"] = {"label": d[0], "path": os.path.relpath(v["path"], d[1]).replace(os.sep, "/")}
        return out

    def ws_outside(self, cid, path):
        """回答里写到的工作目录外的文件、文件夹（#1084）：这个对话的记录里写过这个绝对路径（或 ~ 开头的写法），而且还在。
        只能看（预览、下载、在访达中显示），不能改。是不是这台电脑的主人由调用方判断；访客的对话一律不算。"""
        if not cid or not isinstance(path, str) or not os.path.isabs(path) or cid.startswith(("x:", "@")) \
                or cid not in self.chats() or share.chat_owner(self, cid):
            return False
        p = os.path.normpath(path)
        try:
            if p != path or not os.path.exists(p):
                return False
            with open(self.channel.logs._f(cid), encoding="utf-8") as f:
                text = f.read()
        except (OSError, ValueError):
            return False
        forms = {p}
        home = os.path.expanduser("~")
        if p.startswith(home + os.sep):
            forms.add("~" + p[len(home):])
        forms |= {quote(x) for x in forms}           # file:// 链接里是编码过的
        return any(json.dumps(x, ensure_ascii=False)[1:-1] in text for x in forms)

    def ws_in(self, cid, path):
        """这个文件在不在对话的工作目录里（工作区里打开、预览、下载用）。"""
        if not cid or cid.startswith("x:") or cid == devices.FS_CHAT or cid not in self.chats():
            return False
        try:
            workspace.resolve(self._ws_root(cid), path)
            return True
        except (workspace.Problem, Problem, OSError):
            return False

    def _bridge(self, cid):
        from .bridge import Bridge
        m = self.meta(cid)
        viewer = share.chat_owner(self, cid)     # 共享电脑上访客的对话（#154）
        if m.get("agent"):
            a = agents.get(m["agent"])
            if not a:
                raise Problem("这个对话的 Agent 已经删掉了。")
            path = m.get("cwd") or agents.cwd(a)         # 项目里的对话在项目目录（对比时在它自己的副本）里干活
            key = a["id"] if path == agents.cwd(a) else f"{a['id']}@{path}"
            lent = bool(viewer and viewer != a.get("account"))   # 主人共享给访客的 Agent：访客的对话单独一个 Bridge
            if lent:
                key += "#" + viewer
            if m.get("side_of"):              # 侧边对话（#196）：单独一个 Bridge（角色说明不同，和主对话并行干活）
                key += "|side"
            elif m.get("side_at"):            # 侧边对话里被 @ 的（#290）
                key += "|sideat" + ("-far" if m.get("remote_project") else "")
            app = m.get("app") or {}
            if app.get("id"):                 # 应用开的（#574）：同一个目录，角色说明多了应用说明，单独一个 Bridge
                key += "|app:" + app["id"]
            os.makedirs(path, exist_ok=True)
            note = "\n\n" + APP_NOTE.format(app=app.get("name") or "应用") + m["app_note"] if m.get("app_note") else ""
            note += own_memory_note(a, path)
            entry = {"agent": None if a.get("base") == "claude" else a.get("base"), "model": a.get("model"),
                     "effort": a.get("effort"), "role": (a.get("role") or "") + note,
                     "chrome": a.get("chrome") and not viewer,
                     "agent_id": a["id"], "guest": viewer, "lent": lent}
            name = a["name"]
        else:
            t = m.get("temp") or {}
            key = "temp:" + cid
            path = t.get("dir") or os.path.join(registry.HOME, "scratch", t.get("scratch") or cid)
            os.makedirs(path, exist_ok=True)
            entry = {"agent": None if t.get("base", "claude") == "claude" else t["base"], "model": t.get("model"),
                     "effort": t.get("effort"), "guest": viewer}
            if t.get("note"):                 # 应用说明（#550）：和 Agent 的角色说明放同一个位置，三个底座都带
                entry["role"] = APP_NOTE.format(app=(t.get("app") or {}).get("name") or "应用") + t["note"]
            name = "临时对话"
            if m.get("helper") in HELPERS:        # 页面专用的助手（#116）：带上它的角色和工具
                h = HELPERS[m["helper"]]
                entry.update(helper=m["helper"], role=h["role"] + (GUEST_HELPER if viewer else ""))
                name = h["title"]
        if m.get("side_of"):
            entry.update(side=True, role=(entry.get("role") or "") + SIDE_ROLE)
        elif m.get("side_at"):
            entry.update(side=True, side_at=True, role=(entry.get("role") or "") + SIDE_AT_ROLE +
                         (SIDE_AT_FAR if m.get("remote_project") else SIDE_AT_WORK))
        if m.get("multi"):
            entry["multi"] = True
        entry.update(owner_open_id=OWNER, channel="web")
        b = self.bridges.get(key)
        if not b or b.path != path:
            b = self.bridges[key] = Bridge(path, entry, store=self.store, home=self.home)
            b.name = name                     # 审批卡片标题用它，要在 attach 之前
            b.attach(self.channel)
        else:
            b.entry.update(entry)             # Agent 改了设置：下一个新对话用新的
            b.name = b.approvals.project = name
        return b

    def new_chat(self, agent=None, temp=None, fork_from=None, title=None, source=None, parent=None, fork_at=None, link=None,
                 account=None, space=None, members=None, via=None):
        """members：直接进群的其他 Agent；via="chats"：从「对话」里发起的（#1124），和 Agent 的也留在「对话」列表。"""
        cid = "w-" + uuid.uuid4().hex[:10]
        rec = {"type": "p2p", "created": registry.now(), "last_active": registry.now()}
        account = account or (self.chats().get(parent) or {}).get("account") if parent else account
        if account:                           # 共享电脑上访客开的对话（#154）
            rec["account"] = account
        # 个人空间只认在该入口主动发起的会话。建群先校验所有成员，再一次写入。
        if space is not None:
            if not agent or temp is not None or not isinstance(space, dict):
                raise Problem("请从个人空间选择 AI 员工。")
            rec["space_chat"] = True
            if space:
                name, members, icon = space.get("name"), space.get("members"), space.get("icon")
                if not isinstance(name, str) or not 1 <= len(name.strip()) <= 50:
                    raise Problem("请填写群名，最多 50 个字。")
                if not isinstance(members, list) or not members or type(icon) is not int or not 0 <= icon < 6:
                    raise Problem("请选择群头像和至少两位不同的 AI 员工。")
                checked = []
                for aid in members:
                    if not isinstance(aid, str) or not aid or aid == agent or aid in checked:
                        raise Problem("请重新选择群成员。")
                    if not agents.get(aid) and not self.peers.agent_home(aid):
                        raise Problem("有员工已不可用，请重新选择。")
                    checked.append(aid)
                title = name.strip()
                rec.update(members=checked, space_icon=icon)
        t = temp or {}
        app = None if account else _app_of(t.get("app"))
        bound = app and not agent and t.get("bound") is not False and app_bound(app["id"])
        if bound:                             # 应用绑定了 Agent（#574）：就是这个 Agent 的对话，应用说明照样带上
            agent = bound["id"]
        if app and agent:                     # 应用里选了某个 Agent（#616）也一样记下来源和说明
            rec["app"] = app
            note = str(t.get("note") or "").strip()
            if note:
                rec["app_note"] = note[:APP_NOTE_MAX]
        d = (t.get("dir") or "").strip()
        if d:
            d = os.path.realpath(os.path.expanduser(d))
            if not os.path.isdir(d):
                raise Problem("找不到这个文件夹。")
        if agent:
            a = agents.get(agent)
            if not a:
                raise Problem("找不到这个 Agent。")
            rec["agent"] = agent
            if d and not account and d != os.path.realpath(agents.cwd(a)):   # 用这个 Agent 在别的目录干活（#616）
                rec["cwd"] = d
            if via == "chats":
                rec["via_chats"] = True
            if members:                       # 新对话第一条就 @ 了几个（#1124）：第一个是群主，其余直接进群
                if not isinstance(members, list) or not all(isinstance(x, str) and x for x in members):
                    raise Problem("请重新选择群成员。")
                rec["members"] = [x for x in dict.fromkeys(members) if x != agent]
                if not all(agents.get(x) or self.peers.agent_home(x) for x in rec["members"]):
                    raise Problem("找不到这个 Agent。")
        else:
            rec["temp"] = {"base": t.get("base") if t.get("base") in registry.BASES else "claude", "dir": d or None,
                           "model": t.get("model") or None, "effort": t.get("effort") or None}
            if rec["temp"]["base"] == "codex" and rec["temp"]["effort"]:
                from . import models
                if not models.codex_effort_ok(rec["temp"]["effort"], rec["temp"]["model"], d or None):
                    raise Problem("这个模型不支持这个思考深度。")
            if app:                           # 本机别的应用开的（#550）：记下是谁，应用说明接在系统提示后面
                rec["temp"]["app"] = app
                note = str(t.get("note") or "").strip()
                if note:
                    rec["temp"]["note"] = note[:APP_NOTE_MAX]
        if fork_from:                         # 接着别处的对话聊：origin 留着，网页里把之前的内容也显示出来
            rec.update(fork_from=fork_from, origin=fork_from, source=source)
        if link:                              # 接着终端、桌面端的对话聊：就用原来的会话，不分支（#94）
            rec.update(origin=link, source=source, session_id=link, continued_at=time.time())
        if title:
            rec["title"] = title
        if parent:                            # 从网页里另一个对话的某条回答分出来
            rec.update(parent=parent, fork_from=fork_from, fork_at=fork_at)
            rec.pop("origin", None)
            rec.pop("source", None)
        chats = self.chats()
        chats[cid] = rec
        self.store.write(chats)
        return cid

    def split_sub(self, cid, force=False):
        """群成员的子对话（#150）：用户在里面自己开口（发消息、@ 人、拉人）就另开这个 Agent 的独立对话，
        接着子对话的会话（分支），之前的记录带过去；子对话只留群里 @ 它的内容。子对话跟着外层群聊（不进列表、
        一起删），单独聊出来的东西不能挂在它下面。不是子对话就原样返回。在主循环里调。"""
        from .mentions import Mentions
        m = self.meta(cid)
        if not m.get("mention_of"):
            return cid
        prev = self.private_of(cid)
        if prev:                              # 私聊过了（#873 第二轮）：接着那个对话，不再分叉
            return self._catch_up(cid, prev)
        if m.get("busy") and not force:
            raise Problem("它正在回答群里的问题，等它答完再私聊。")
        solo = bool(m.get("multi") and m.get("temp") and not m.get("agent"))   # 临时 Agent（#855）：接着它自己的底座、模型
        if not solo and not agents.get(m.get("agent")):
            raise Problem("这个对话的 Agent 已经删掉了。")
        sid = m.get(registry.sid_key(self._effective(m)["base"]))
        at = None
        if not sid and m.get("fork_from") and not m.get("fork_whole"):   # 分叉出来的群里还没开口的成员（#855）：接到分叉的位置
            sid, at = m["fork_from"], m.get("fork_at")
        if solo and not sid:
            raise Problem("它还没有回答，没法单独聊。")
        of = m["mention_of"]
        new = self.new_chat(temp=dict(m["temp"])) if solo else self.new_chat(agent=m["agent"])
        chats = self.chats()
        rec, old = chats[new], chats[cid]
        if solo:
            rec["fork_note"] = True
            if not m["temp"].get("dir"):      # 没选目录：接着用它原来的临时目录（会话记录按目录存）
                rec["temp"]["scratch"] = m["temp"].get("scratch") or cid
        if sid:
            rec.update(fork_from=sid, **({"fork_at": at} if at else {}))
        if m.get("title") and m["title"] != (chats.get(of) or {}).get("title"):   # 子对话的标题默认就是群聊的
            rec["title"] = m["title"].removeprefix("多模型 · ") if solo else m["title"]
        rec["split_from"] = of
        if of not in chats:                   # 群在别的电脑上（#873）：记下群名和在哪台，「从 xx 单独聊出来」能显示、能跳
            rec["split_title"] = m.get("title") or "群聊"
            if m.get("mention_machine"):
                rec["split_machine"] = m["mention_machine"]
        for k in ("cwd", "kb_dirs", "members", "note", "note_at", "note_seen", "mention_seen"):
            if m.get(k):
                rec[k] = m[k]
        if isinstance(m.get("ctx_upto"), dict):   # 子对话自己当过群聊（老版本）：各人看到哪
            rec["ctx_upto"] = dict(m["ctx_upto"])
            old.pop("ctx_upto")
        for k in ("members", "note", "note_at", "note_seen", "mention_seen"):
            old.pop(k, None)
        old["split_to"] = new
        moved = {}                            # 它里面 @ 过的人的子对话（本机的）搬到新对话下面
        for c, x in list(chats.items()):
            if x.get("mention_of") == cid:
                moved[c] = Mentions.sub(new, x["agent"])
                chats[moved[c]] = dict(x, mention_of=new)
                del chats[c]
                self.store.deleted.add(c)
        logs = self.channel.logs
        rows = logs.read(cid)
        for r in rows:
            if r.get("type") == "mention" and r.get("machine") and r.get("agent") in rec.get("ctx_upto", {}):
                rec["ctx_upto"].pop(r["agent"])       # 别的电脑上的子对话搬不过去，下次带上全部内容
        self.store.write(chats)
        for c, to in moved.items():
            logs.rename(c, to)
        for r in rows:
            if r.get("type") in ("user", "answer", "file", "chatlog", "appcard", "note", "mention"):
                logs.append(new, dict(r, chat=moved[r["chat"]]) if r.get("chat") in moved else r)
        if any(r.get("type") == "mention" for r in rows):
            logs._rewrite(cid, [r for r in rows if r.get("type") != "mention"])
        log.info("子对话 %s 另开成独立对话 %s", cid, new)
        return new

    def solo_chat(self, cid):
        """临时 Agent 的回答点「单独聊」（#855）：打开和它的独立对话，没有就从它的子会话分一个。"""
        m = self.meta(cid)
        if not (m.get("mention_of") and m.get("multi") and m.get("temp")):
            raise Problem("找不到这份回答。")
        return {"id": self.split_sub(cid)}

    def private_of(self, cid):
        """群成员的子会话（#873）：用户和它在这个群里私聊过的独立对话，没有返回 None。
        记在子会话的 split_to；之前分叉出来、没记的，找同一个群分出来的这个 Agent 的对话里最近的那个。"""
        chats = self.chats()
        m = chats.get(cid) or {}
        if not m.get("mention_of") or m.get("side_at"):
            return None
        to = chats.get(m.get("split_to") or "")
        if to and to.get("agent") == m.get("agent") and not to.get("mention_of"):
            return m["split_to"]
        if not m.get("agent"):                # 临时 Agent 没有编号，按群找会认成别的临时 Agent
            return None
        olds = [(x.get("last_active") or "", c) for c, x in chats.items()
                if x.get("split_from") == m["mention_of"] and x.get("agent") == m.get("agent") and not x.get("mention_of")]
        return max(olds)[1] if olds else None

    def _catch_up(self, cid, to):
        """接着私聊之前：它在群里后来又做的（子会话里私聊对话还没有的记录）补进私聊对话，下一句也告诉它。返回 to。"""
        from .mentions import CONTEXT_LIMIT
        logs = self.channel.logs
        have = {(r.get("type"), r.get("at")) for r in logs.read(to)}
        news = [r for r in logs.read(cid) if r.get("type") in ("user", "answer", "file", "chatlog", "appcard", "note")
                and (r.get("type"), r.get("at")) not in have]
        chats = self.chats()
        m, rec = chats[cid], chats[to]
        m["split_to"] = to
        lines = []
        for r in news:
            logs.append(to, r)
            if r.get("type") == "user" and (r.get("text") or "").strip():
                lines.append("用户：" + r["text"].strip())
            elif r.get("type") == "answer" and (r.get("text") or "").strip():
                lines.append("你：" + r["text"].strip())
        if lines:
            g = (chats.get(m["mention_of"]) or {}).get("title") or m.get("split_title") or rec.get("split_title") or m.get("title") or ""
            body = ((rec.get("split_news") or {}).get("body", "") + "\n\n" + "\n\n".join(lines)).strip()
            rec["split_news"] = {"group": g, "body": body[-CONTEXT_LIMIT:]}
        rec["last_active"] = registry.now()
        self.store.write(chats)
        if news:
            log.info("子会话 %s 接着私聊 %s，补了 %d 条", cid, to, len(news))
        return to

    def _split_news(self, cid, m):
        """接着私聊的第一句（#873）：上次私聊之后它在群里又做的事，带过就清掉。"""
        n = m.get("split_news") or {}
        chats = self.chats()
        if cid in chats:
            chats[cid].pop("split_news", None)
            self.store.write(chats)
        where = f"群聊「{n.get('group')}」" if n.get("group") else "群聊"
        return f"（平台自动附上的：上次私聊之后，你在{where}里又做了这些，供参考）\n{n.get('body', '')}\n\n"

    def _split_direct_subs(self):
        """#409 起用户能在群成员的子会话里直接聊；#873 改成私聊就分叉出独立对话。升级前直接聊过的，各分叉出一个（只做一次），
        内容带过去，子会话留给群聊。"""
        st = registry.read_state(self.home)
        if st.get("subs_split_873"):
            return
        for cid, m in list(self.chats().items()):
            if not m.get("mention_of") or m.get("side_at") or not agents.get(m.get("agent")):
                continue
            if board_mod.summary(self.channel.logs, cid).get("ever_direct"):
                try:
                    self.split_sub(cid, force=True)
                except Exception:
                    log.exception("子会话 %s 分叉成私聊出错", cid)
        registry.write_state(self.home, subs_split_873=True)

    def _split_old_subs(self):
        """升级前用户在子对话里说过话、拉过人的，另开成独立对话（只做一次）。"""
        st = registry.read_state(self.home)
        if st.get("subs_split"):
            return
        for cid, m in list(self.chats().items()):
            if not m.get("mention_of") or not agents.get(m.get("agent")):
                continue
            mine = isinstance(m.get("ctx_upto"), dict) or [a for a in m.get("members") or [] if a != m.get("agent")]
            if not mine and not m.get("remote_project"):   # 群里 @ 它时记的那条带 from_chat；别的电脑派来的老记录没带，只看成员
                mine = any(r.get("type") == "user" and not r.get("from_chat") for r in self.channel.logs.read(cid))
            if mine:
                self.split_sub(cid, force=True)
        registry.write_state(self.home, subs_split=True)

    def _refs(self, cid, ids):
        """用户在输入框里引用的这个 Agent 以前的对话（#199）：只认同一个 Agent 的，返回 [{id, title}]。"""
        aid = self.meta(cid).get("agent")
        owners = share.owner_map(self)
        acct = owners.get(cid)                # 共享电脑上的访客（#154）：只认它自己账号的
        out = []
        for i in dict.fromkeys(ids or []):
            if not aid or not isinstance(i, str) or i == cid:
                continue
            try:
                v = self._external(i) if i.startswith("x:") else self.chat_view(i)
            except Problem:
                continue
            mine = share.of_agent(agents.get(aid)) == acct if i.startswith("x:") else owners.get(i) == acct
            if v.get("agent") == aid and mine:
                out.append({"id": i, "title": v.get("title") or "对话"})
        return out[:10]

    async def send(self, cid, text, files=(), ctx=None, refs=None, hidden=None, mark=None, who=None, call=False, at=(),
                   logged=None, hush=False, came=None):
        """hidden：接在用户这句话后面交给助手、不进记录的内容（复盘的材料）；mark：记在用户这条记录上的标记。
        多人群聊（#419）：who 是谁说的（账号编号，主人是 OWNER），call 是 @ 了这个对话的 Agent，at 是 @ 了群里哪些人；
        logged：这句话已经记过了（同时 @ 了别的 Agent，由 mentions 记的），只交给助手。"""
        if self.quitting and not drain.leaving(self.home):   # 说好要停的：收下存好，起来后处理（#1170）
            raise Problem("ccim 正在重启，过几秒再试。")
        m = self.meta(cid)
        crowd = not m.get("mention_of") and not m.get("side_of") and cid in people.visible_map(self)
        person = people.label(self, cid, who or people.OWNER) if crowd else None
        if (crowd and people.quiet(self, cid) or hush) and not call and not logged:
            # 多人群里没 @ Agent：只记下，下次 @ 它时带上
            mid = "u-" + uuid.uuid4().hex[:10]
            shown = [{"name": f["name"], "size": f.get("size"), "path": os.path.realpath(f["key"])} for f in files]
            self.channel._emit(cid, self.channel.logs.append(cid, {"type": "user", "id": mid, "text": text, "files": shown,
                                                                   "quiet": True, **({"person": person} if person else {}),
                                                                   **({"at_people": list(at)} if at else {}), **(mark or {})}))
            people.ping(self, cid, at)
            chats = self.chats()
            if cid in chats:
                chats[cid]["last_active"] = registry.now()
                if text and not chats[cid].get("title"):
                    chats[cid]["title"] = title_text(text)[:30]
                self.store.write(chats)
            return
        if crowd:
            people.ping(self, cid, at)
        b = self._bridge(cid)
        refs = self._refs(cid, refs)
        if m.get("fork_from") and cid not in b.chats:
            b.chat(cid, "p2p", None if m.get("fork_at") else m["fork_from"])
        self._back_from_away(cid, m)
        head = re.match(r"(?:>[^\n]*\n)*\s*", text or "").end()   # 网页的引用拼在最前面，跳过它再认（#117）
        rv = board_mod.COMMAND.match((text or "")[head:])
        if rv:                                # /review 要求（#364）：新开的对话记成复盘对话，拉过哪几天的材料就列在任务面板那几天里
            ask = text[head + rv.end():].strip()
            chats = self.chats()
            if cid in chats and not chats[cid].get("title"):
                chats[cid].update(review=True, title=title_text(ask)[:30] or "复盘", title_auto=True)
                self.store.write(chats)
        mid = logged or "u-" + uuid.uuid4().hex[:10]
        shown = [{"name": f["name"], "size": f.get("size"), "path": os.path.realpath(f["key"])} for f in files]
        kdirs = self.kb_dirs_of(cid)          # 挂着的文件夹知识库（#851）：气泡上标「基于」
        if kdirs and not logged:
            mark = {**(mark or {}), "kb_on": [n for n, _, _ in kdirs]}
        if not logged:
            asked = {}
            if m.get("temp") and not m.get("mention_of"):
                settings = self._effective(m, m)
                asked = {"asked_model": {k: settings.get(k) for k in ("base", "model")}}
            self.channel._emit(cid, self.channel.logs.append(cid, {"type": "user", "id": mid, "text": text, "files": shown, **asked,
                                                                   **({"refs": refs} if refs else {}), **(mark or {}),
                                                                   **({"person": person} if person else {}),
                                                                   **({"at_people": list(at)} if at else {}),
                                                                   **({"call": True} if call and crowd else {})}))
        from . import commands
        if text and not m.get("title") and not commands.ours(text):   # 用用户的原话当标题：交给助手的会拼上引用说明等前缀
            chats = self.chats()
            if cid in chats and not chats[cid].get("title"):
                chats[cid]["title"] = title_text(text)[:30]
                self.store.write(chats)
        if rv:                                # Claude Code 自己也有 /review（审代码），不能原样交过去
            text = text[:head] + (ask or "复盘今天的工作。")
            hidden = board_mod.note() + (f"\n\n{hidden}" if hidden else "")
        from .bridge import QUEUE
        q = QUEUE.match((text or "")[head:])   # 前面还要拼别的内容，所以 /queue 在这里认出来
        if q:
            text = text[:head] + text[head + q.end():]
        # 中英翻译只译用户自己说的（#966）；复盘不译；几个人的群聊各人设置不一样，在群里用 /cn2en 打开了才译（#973）
        raw = "" if rv or crowd and not self.app_translate(cid) else text or ""
        self._autos().pop(cid, None)          # 用户开口了：自动接着处理的轮数从头算（#1020）
        from . import commands
        if not (commands.ours(text) and not files and not q):   # ccim 的命令（#823）：原样交过去，前面拼了说明就认不出了；说明留到下一句
            if not m.get("mention_of"):           # 刚才 @ 的 Agent 的回答，原来的助手还没看过：带上；群聊说明改过也带上
                from . import groups
                text = (groups.note_prefix(self, cid, groups.MAIN) + self.mentions.unseen(cid, exclude=logged) + self.schedules.unseen(cid)
                        + self._doc_edits(cid) + text) if text else text
            if text and self.held.get(cid):       # 交回来但没自动处理的（#586）
                text = self.held_note(cid) + text
            if m.get("mention_of") and text:       # 群成员的子对话里直接说的：外层对话里还在 Word 开着的文档也要说（#515）
                text = self.doc_word_note(cid) + text
            if m.get("mention_of") and text:       # 群成员的子对话里用户直接说的（#409）：群里看不到，让它知道这部分只有它有
                of = self.chats().get(m["mention_of"]) or {}
                where = f"群聊「{of.get('title') or m.get('title') or ''}」" if of.get("title") or m.get("title") else "群聊"
                text = f"[用户在你于{where}的子会话里直接跟你说的，群里其他人看不到这段]\n{text}"
            if m.get("side_of") and text:          # 侧边对话：带上主对话的新进展
                text = self._side_ctx(cid, m) + text
            elif text and not m.get("side_at"):   # 主对话（含群成员的子对话，#503）：带上侧边对话、分叉动过的文件、跑过的命令（#476、#507）
                text = self._side_news(cid) + text
            if m.get("split_news") and text:      # 接着私聊（#873）：它后来在群里做的
                text = self._split_news(cid, m) + text
            if m.get("rewind_lost") and text:     # 退回后的第一句（#630）：之前没答完、会话里没有的话
                text = rewind.lost_note(self, cid) + text
            if m.get("came_from") and text:   # 从群聊的某条回答点「单聊」过来（#1147）：下一句带上从哪来的，只带这一次
                text = self._came_from(cid, m) + text
            if m.get("fork_note") and text and not m.get("side_of"):   # 分叉出来的第一轮（#507）：只带这一次
                text = self._fork_note(cid, m) + text
            if refs and text:                     # 用户指了以前的对话：告诉它在哪读，不用自己搜
                from .search import short
                text = "（用户指了你以前的这些对话，和这次说的有关，用 open_chat 读，不用再搜：" + \
                    "；".join(f"「{r['title']}」id={short(r['id'])}" for r in refs) + "）\n\n" + text
            if ctx and m.get("helper") and text:      # 助手要知道用户在页面上正看着什么（不记进对话记录）
                text = f"（{str(ctx)[:300]}）\n{text}"
            elif isinstance(ctx, dict) and isinstance(ctx.get("ws_file"), str) and text and self.ws_in(cid, ctx["ws_file"]):
                text = f"（我正在工作区里看这个文件：{ctx['ws_file']}）\n{text}"     # 工作区（#206）
            if isinstance(ctx, dict) and m.get("space_chat") and not m.get("members") and text and not text.startswith("/"):
                note = space_mod.ai_note(ctx.get("me"))   # 个人偏好（#898）：第一句带上，之后改过才再带一次
                if note and note != m.get("space_note"):
                    text = f"{text}\n\n{note}"
                    chats = self.chats()
                    if cid in chats:
                        chats[cid]["space_note"] = note
                        self.store.write(chats)
            if hidden:
                text = f"{text}\n\n{hidden}" if text else hidden
            if kdirs and text and b.entry.get("agent"):   # Claude 以外的底座没有放说明的地方：拼在每条消息前面（#851）
                from .session import kb_dir_note
                text = kb_dir_note(kdirs).strip() + "\n\n" + text
            if crowd and text and len(people.humans(self, cid)) >= 2:   # 多人群聊：说明群里有谁、这句是谁说的，带上没 @ 它时大家说的
                text = people.note(self, cid) + people.backlog(self, cid) + f"【{(person or {}).get('name') or people.name_of(who or people.OWNER)}】{text}"
            elif text and space_group(m):          # 个人空间的群（#1097）：没 @ 群主时说的话，下次 @ 它时一起带上
                text = people.backlog(self, cid) + text
        inc = Incoming(chat_id=cid, chat_type="p2p", sender_id=OWNER, message_id=mid, text=text,
                       files=[("file", f["key"], f["name"]) for f in files], kind="text" if text else "file", queue=bool(q), raw=raw,
                       reply_in_group=bool(call and logged), came=came,
                       speaker={"fence": people.fence_for(self, cid, who or people.OWNER)} if crowd else None)
        await b.on_message(inc)

    def diary(self, cid, text, files=()):
        """/diary 内容（#363）：记进日记（存日记的那台电脑，#376），对话里留一张日记卡片（type=diary），不交给助手、不进它的上下文。
        files：网页传上来的图片、文件（#394，已经过 check_message），一起记进去，卡片上也显示。
        在请求线程里调：转给别的电脑要等，不占主循环。"""
        from . import diary as diary_mod
        content = diary_mod.parse(text) or ""
        if sum(os.path.getsize(f["key"]) for f in files) > diary_mod.FILES_MAX:
            raise Problem(f"日记的附件太大了（最多 {diary_mod.FILES_MAX >> 20} MB）。")
        data = []
        for f in files:
            with open(f["key"], "rb") as fh:
                data.append({"name": f.get("name") or os.path.basename(f["key"]), "data": fh.read()})

        def prep():
            if not cid:                       # 新对话页里记的（#381）：不属于哪个对话
                return "", "", False, None
            try:
                v = self._external(cid) if (cid or "").startswith("x:") else self.chat_view(cid)
            except Problem:
                v = {}
            title = v.get("title") or ""
            where = f"{v['agent_name']}「{title}」" if v.get("agent_name") and title else f"「{title}」" if title else ""
            rid = "d-" + uuid.uuid4().hex[:10]
            logged = cid in self.chats()
            return where, rid, logged, self.diary_link(cid, v, rid if logged else None)
        where, rid, logged, link = self.call(prep)
        r = self.diary_write(content, where, link=link, files=data)
        rec = {"type": "diary", "id": rid, "text": content}
        if files:
            rec["files"] = [{"name": d["name"], "path": f["key"]} for d, f in zip(data, files)]
        if logged:
            self.call(lambda: self.channel._emit(cid, self.channel.logs.append(cid, rec)))
        out = {"ok": True, "diary": True, "chat": cid}
        if r.get("pending"):
            out.update(pending=True, machine=r.get("machine"))
        return out

    def todo_card(self, cid, text, tid):
        """/todo 在对话里留的待办卡片（#746）：只给人看，和日记卡片一样不交给助手、不进它的上下文。
        待办存在主人自己的电脑上，对话可能在别的电脑上，所以卡片单独记到对话所在的这台。"""
        text, tid = str(text or "").strip()[:500], str(tid or "")[:40]
        if not text or not tid:
            raise Problem("待办内容不完整。")
        rec = {"type": "todo", "id": space_mod.card_id(tid), "tid": tid, "text": text}

        def put():
            if cid in self.chats():
                self.channel._emit(cid, self.channel.logs.append(cid, rec))
        self.call(put)
        return {"ok": True}

    def _machine_name(self, mid):
        return next((m["name"] for m in self.peers.machines() if m["id"] == mid), "存日记的电脑")

    def diary_write(self, text, where, at=None, link=None, here=False, files=None):
        """记一条到存日记的那台电脑（#376）：是这台（或 here：别的电脑转来的）就写，否则转过去；
        那台不在线先存在本机（diary.hold），连上后按原来的时间补写。返回 {date, time}，暂存的带 pending、machine。
        files：[{name, data}]（#394），转过去时用 base64 带上。"""
        from . import diary as diary_mod
        from .peers import Offline
        now = diary_mod.when(at)
        home = self.peers.diary_home()
        if here or home == self.peers.me["id"]:
            if link and link.startswith("http://127.0.0.1:"):    # 别的电脑上的本机网址：换成这台的，在这台上点得开
                link = self._web_root() + link[link.find("/", len("http://")):]
            try:
                r = diary_mod.add(text, where, now, link, files)
            except ValueError as e:
                raise Problem(str(e))
            except OSError:
                raise Problem("日记没记上：文稿文件夹写不进去。")
            return {"date": r["date"], "time": r["time"]}
        if not (text or "").strip() and not files:
            raise Problem("在 /diary 后面写上要记的内容。")
        item = {"text": text, "where": where, "at": now.isoformat(timespec="seconds"), "link": link}
        try:
            if not home:                          # 还不知道存在哪台（刚加入服务器上的总控）：先存着
                raise Offline()
            sent = dict(item, here=True, **({"files": [{"name": f["name"], "b64": base64.b64encode(f["data"]).decode()}
                                                       for f in files]} if files else {}))
            st, _, data = self.peers.forward(home, "POST", "/api/diary/add", json.dumps(sent).encode(),
                                             {"Content-Type": "application/json"})
        except Offline:
            st, data = 503, b"{}"
        if st == 200:
            return json.loads(data)
        if st in (404, 502, 503):                 # 不在线、还没升级到能收日记的版本：先存着
            diary_mod.hold(item, files)
            return {"date": now.strftime("%Y-%m-%d"), "time": now.strftime("%H:%M"), "pending": True,
                    "machine": self._machine_name(home)}
        try:
            msg = json.loads(data).get("error")
        except ValueError:
            msg = None
        raise Problem(msg or "日记没记上，再试一次。")

    def diary_query(self, op, args, here=False):
        """Agent 查日记（#376）：去存日记的那台查。那台不在线时说清楚查不到。"""
        from . import diary as diary_mod
        from .peers import Offline
        home = self.peers.diary_home()
        args = {k: args.get(k) for k in ("start", "end", "query")}
        if here or home == self.peers.me["id"]:
            return {"text": diary_mod.run_query(op, args)}
        if not home:
            raise Problem("还不知道日记存在哪台电脑，等这台电脑连上总控再查。")
        name = self._machine_name(home)
        try:
            st, _, data = self.peers.forward(home, "POST", "/api/diary/query", json.dumps(dict(args, op=op, here=True)).encode(),
                                             {"Content-Type": "application/json"})
        except Offline:
            raise Problem(f"日记存在「{name}」上，它现在没连上，查不到。")
        try:
            r = json.loads(data)
        except ValueError:
            r = {}
        if st == 200 and isinstance(r.get("text"), str):
            return {"text": r["text"]}
        if st == 404:
            raise Problem(f"日记存在「{name}」上，那台的 ccim 版本较旧，先升级再查。")
        raise Problem(r.get("error") or f"日记存在「{name}」上，现在查不到。")

    def diary_home_view(self):
        """设置页：日记存在哪台电脑，能选哪几台。"""
        mid = self.peers.diary_home()
        ms = [{"id": m["id"], "name": m["name"], "online": m.get("online", True)} for m in self.peers.machines() if not m.get("shared")]
        return {"machine": mid, "machines": ms}

    def _diary_flush_loop(self):
        """暂存的日记（存日记的电脑当时不在线）：连上了就按原来的时间补写（#376）。"""
        from . import diary as diary_mod
        while True:
            time.sleep(15)
            try:
                home = self.peers.diary_home()
                if not home or not self.peers.online(home) or not os.path.exists(diary_mod._pending_file()):
                    continue
                for item in diary_mod.take_pending():
                    try:
                        files = diary_mod.pending_files(item)
                        r = self.diary_write(item.get("text") or "", item.get("where") or "", item.get("at"), item.get("link"),
                                             files=files)
                    except Problem:
                        log.warning("暂存的日记写不进去，丢掉：%s", item.get("at"))
                        diary_mod.drop_pending_files(item)
                        continue
                    except Exception:
                        log.warning("补写日记出错", exc_info=True)
                        diary_mod.hold(item)
                        continue
                    diary_mod.drop_pending_files(item)    # 又没写成的，diary_write 已经重新暂存了一份
                    if not r.get("pending"):
                        log.info("补写了 %s 的日记", item.get("at"))
            except Exception:
                log.warning("补写日记出错", exc_info=True)

    def _web_root(self):
        return f"http://127.0.0.1:{registry.read_state(self.home).get('port') or self.entry.get('port') or PORT}"

    def diary_link(self, cid, v, rid):
        """日记里回到记它的地方的完整网址（#363）：打开那个对话、滚到那张日记卡片（rid，按记录 id 找，退回删掉了就只打开对话）。
        网址的根：加入了服务器上的总控用它的地址（哪里都能打开），否则用本机网页。Skill 助手里记的不带；侧边对话指向主对话。"""
        m = self.meta(cid) if not cid.startswith("x:") else {}
        if m.get("helper"):
            return None
        if m.get("side_of"):
            cid, rid, v = m["side_of"], None, {"agent": self.meta(m["side_of"]).get("agent")}
        hub = (getattr(getattr(self, "peers", None), "hub", None) or {}).get("url") or ""
        root = hub if hub.startswith("https://") else self._web_root()
        aid = v.get("agent")
        path = f"#/agents/{quote(aid, safe='')}/{quote(cid, safe='')}" if aid else f"#/chats/{quote(cid, safe='')}"
        return f"{root.rstrip('/')}/{path}" + (f"?m={rid}" if rid else "")

    def review_range(self, cid, start, end):
        """复盘对话（#364）拉了 start～end 的材料：记进它覆盖的日期范围，任务面板那几天里列出它。"""
        chats = self.chats()
        m = chats.get(cid)
        if not m or not m.get("review"):
            return
        r = board_mod.merged(m, start, end)
        if r != m.get("review"):
            m["review"] = r
            self.store.write(chats)

    async def helper_chat(self, kind, fresh=False, account=None):
        """页面专用的助手对话（#116，现在只有 Skill 页）：每台电脑一个（共享电脑上的访客各自一个），不进对话列表；fresh 就换一个新的。"""
        if kind not in HELPERS:
            raise Problem("没有这个助手。")
        if kind == desk_mod.KIND and account:
            raise Problem("没有这个助手。")   # 总台只给电脑的主人
        old = [cid for cid, m in self.chats().items() if m.get("helper") == kind and (m.get("account") or None) == account]
        if old and not fresh:
            return old[0]
        for cid in old:
            try:
                await self.stop_chat(cid)
                await self.delete_chat(cid)
            except Problem:
                pass
        cid = self.new_chat(temp={"base": "claude", "dir": share.root(account) if account else None},
                            title=HELPERS[kind]["title"], account=account)
        chats = self.chats()
        chats[cid]["helper"] = kind
        self.store.write(chats)
        return cid

    def pocket_chat(self, account=None, fresh=False, base=None):
        """右下角的助理（#294）：每个账号接着用最近那个；fresh 或换了底座（会话不通用）就新开一个，老的照常留在助理列表里。
        和临时对话一样（#1013）：设置里不配默认值，还没开口时在输入框下面换底座（base）；点「新对话」沿用上一个的底座，
        模型、思考深度跟随全局默认。"""
        mine = [(m.get("created") or "", cid) for cid, m in self.chats().items()
                if m.get("pocket") and not m.get("archived") and (m.get("account") or None) == account]
        cur = max(mine)[1] if mine else None
        old = (self.meta(cur).get("temp") or {}).get("base") if cur else None
        base = base if base in registry.BASES else None
        if cur and not fresh and (not base or old == base):
            return cur
        empty = bool(cur) and not self.channel.logs.read(cur) and not self.meta(cur).get("busy")
        if empty and (not base or old == base):
            return cur                        # 还没开口：就用它，不另开
        if empty:
            self.store.deleted.add(cur)           # 还没开口就换了底座：那个不留着，免得列表里一串空对话
            chats = self.chats()
            chats.pop(cur, None)
            self.store.write(chats)
            self.bridges.pop("temp:" + cur, None)
        root = share.root(account) if account else None
        cid = self.new_chat(temp={"base": base or old or "claude", "dir": root, "model": None, "effort": None}, account=account)
        chats = self.chats()
        chats[cid]["pocket"] = True
        if not root:
            chats[cid]["temp"]["scratch"] = "pocket"   # 几个助理对话共用一个临时目录，前面做出来的文件后面还找得到
        self.store.write(chats)
        return cid

    def _side_ok(self, cid):
        m = self.meta(cid)
        # 群成员的子对话也能开（#503），侧边对话里 @ 出去的子对话（side_at）不行
        if m.get("side_of") or m.get("helper") or m.get("side_at") or cid.startswith("x:"):
            raise Problem("这个对话不能开侧边对话。")
        return m

    def _side_state(self, c, x, summ=None):
        """一个侧边对话现在怎么样（#1178）：ask 等批准 / busy 在干活（含里面被 @ 的）/ new 有没看过的回答 / None。"""
        att = board_mod.attention(x, board_mod.summary(self.channel.logs, c) if summ is None else summ)
        if att == "ask":
            return "ask"
        if x.get("busy") or any(not k.get("limit") for k in self.mentions.crew(c)):
            return "busy"
        return "new" if att else None

    def _sides_mark(self, cid, m, settings):
        """主对话那一行带上它的侧边对话：开着几个、几个在干活、几个有新回答、哪些等批准（#1178）。一个都没有就不带。"""
        n, busy, new, ask = 0, 0, 0, []
        for c, x in settings.sides_of(self.chats_view(), cid):
            summ = board_mod.summary(self.channel.logs, c)
            if not summ:                      # 开了还没说过话
                continue
            st = None if m.get("archived") else self._side_state(c, x, summ)
            n += bool(st or not x.get("side_closed"))
            busy += st == "busy"
            new += st == "new"
            if st == "ask":
                ask.append({"id": c, "title": x.get("title") or "侧边对话"})
        return {"sides": {"n": n, "busy": busy, "new": new, "ask": ask}} if n else {}

    def sides(self, cid):
        """这个对话的侧边对话（#476：一个对话可以有多个）：开着的（标签）和关掉的（历史），各按开的先后排。"""
        self._side_ok(cid)
        busy = self.channel.progress_of

        def title(c, x):                  # 以前开的都叫「侧边对话」：取第一句提问
            t = x.get("title") or ""
            if t == "侧边对话" and not x.get("title_set"):
                first = next((r for r in self.channel.logs.read(c) if r.get("type") == "user" and r.get("text")), None)
                t = title_text(first["text"])[:30] if first else ""
            return t
        rows = [{"id": c, "title": title(c, x), "created": x.get("created"), "last_active": x.get("last_active"),
                 "busy": c in busy, "state": self._side_state(c, x), "closed": bool(x.get("side_closed"))}
                for c, x in self.chats().items() if x.get("side_of") == cid and not x.get("side_moved")]
        for r in rows:                        # 关掉时还在干活的，做完有新回答会回到标签里；看过了再回历史（#1178）
            r["closed"] = r["closed"] and not r["state"]
        rows.sort(key=lambda r: r.get("created") or "")
        return {"open": [r for r in rows if not r["closed"]],
                "closed": sorted([r for r in rows if r["closed"]], key=lambda r: r.get("last_active") or "", reverse=True)}

    async def side_chat(self, cid, fresh=False):
        """侧边对话（#196）：不进对话列表，跟着主对话删。fresh 就另开一个（#476：以前的不删，留在标签或历史里）；
        否则接着用最近开着的那个，一个都没有才新开。从主对话最后一条回答处分出来。"""
        m = self._side_ok(cid)
        if not fresh:
            cur = self.sides(cid)["open"]
            if cur:
                return cur[-1]["id"]
        rows = self.channel.logs.read(cid)
        base = self._effective(m)["base"]
        sid = m.get(registry.sid_key(base))
        done = [i for i, r in enumerate(rows) if r.get("type") == "answer"]
        upto, fork, at = 0, None, None
        if sid and base == "codex":
            f = rows[done[-1]].get("fork") or {} if done else {}
            if not m.get("busy"):             # 没在干活：整个对话分过来
                fork, upto = sid, len(rows)
            elif f.get("at"):                 # 干活中：接到最后一条答完的那一轮，正在写的那一轮不分进来（#1018）
                fork, at, upto = f.get("sid") or sid, f["at"], done[-1] + 1
        elif sid and done:
            f = rows[done[-1]].get("fork") or {}
            if f.get("at"):
                fork, at, upto = f.get("sid") or sid, f["at"], done[-1] + 1
        t = m.get("temp")
        new = self.new_chat(agent=m.get("agent"), temp=dict(t) if t else None,
                            account=share.chat_owner(self, cid))
        chats = self.chats()
        rec = chats[new]
        rec.update(side_of=cid, side_upto=upto, seen_at=time.time())
        if fork:
            rec.update(fork_from=fork, fork_at=at)
        if t and not t.get("dir"):            # 没选目录的临时对话：用原来那个临时目录（会话记录按目录存）
            rec["temp"]["scratch"] = t.get("scratch") or cid
        for k in ("cwd", "kb_dirs"):
            if m.get(k):
                rec[k] = m[k]
        self.store.write(chats)
        return new

    async def side_close(self, sid, closed=True):
        """关掉 / 重新打开侧边对话的标签（#476）。关掉不删，进历史；还没说过话的直接删掉，免得历史里一串空的。"""
        m = self.meta(sid)
        if not m.get("side_of"):
            raise Problem("这不是侧边对话。")
        if closed and not self.channel.logs.read(sid) and sid not in self.channel.progress_of:
            await self._drop_side(sid)
            return {"dropped": True}
        chats = self.chats()
        if sid in chats:
            chats[sid]["side_closed"] = bool(closed) or None
            if not closed:
                chats[sid]["last_active"] = registry.now()
            else:
                chats[sid]["seen_at"] = time.time()   # 自己关掉的算看过了；还在干活的，做完有新回答会再回来
            self.store.write(chats)
            self.rows.push(m["side_of"])
        return {}

    def side_out(self, sid):
        """侧边对话转为独立对话（#1157）：聊过的全带过去，接着它的会话，来源记成主对话。原来那条留着不再列出
        （里面被 @ 的子对话还挂在它下面），跟着主对话删。"""
        m = self.meta(sid)
        if not m.get("side_of") or m.get("side_moved"):
            raise Problem("这不是侧边对话。")
        rows = self.channel.logs.read(sid)
        if not rows:
            raise Problem("还没聊过，不用转。")
        if m.get("busy") or sid in self.channel.progress_of or any(r.get("type") == "mention" and r.get("state") == "queued" for r in rows):
            raise Problem("等它这一轮做完再转。")
        base = self._effective(m)["base"]
        last = next((r for r in reversed(rows) if r.get("type") == "answer"), None)
        cur = m.get(registry.sid_key(base))
        if last and cur:
            fork, at = cur, None if base == "codex" else (last.get("fork") or {}).get("at")
        else:                                 # 只 @ 过别人、它自己还没说过话：接到当初从主对话分出来的位置
            fork, at = m.get("fork_from"), m.get("fork_at")
        title = next((r["title"] for r in self.sides(m["side_of"])["open"] + self.sides(m["side_of"])["closed"] if r["id"] == sid), "")
        extra = {"side_out": True, **({"title": title} if title else {}), **({} if fork else {"fork_text": True}),
                 **{k: m[k] for k in ("model", "effort", "fast") if m.get(k)}}
        new, _ = self._fork_new(sid, m, rows, range(len(rows)), last or rows[-1], fork, at, extra)
        chats = self.chats()
        chats[new]["parent"] = m["side_of"]
        chats[sid].update(side_closed=True, side_moved=new)
        self.store.write(chats)
        self.rows.push(m["side_of"])
        return {"id": new}

    async def _drop_side(self, c, auto=False):
        try:
            await self.stop_chat(c)
            self._bridge(c).save(c, busy=False)  # 刚停下，这一轮的收尾可能还没写回来
        except Problem:                       # Agent 已经删了
            pass
        await self.delete_chat(c, auto=auto)

    def _side_ctx(self, cid, m):
        """侧边对话每次发消息时带上的：主对话在上次之后的新内容，和正在进行的那一轮做到哪了。"""
        of = m["side_of"]
        rows = self.channel.logs.read(of)
        upto = m.get("side_upto") or 0
        parts = []
        for r in rows[upto:]:
            t = " ".join((r.get("text") or "").split())
            if r.get("type") == "user" and t:
                parts.append(f"用户：{t[:800]}")
            elif r.get("type") == "answer" and t:
                parts.append(f"回答：{t[:1500]}{'…' if len(t) > 1500 else ''}")
        now = self.live_of(of)
        if now:
            parts.append(now)
        chats = self.chats()
        if cid in chats:
            chats[cid]["side_upto"] = len(rows)
            self.store.write(chats)
        if not parts:
            return ""
        body = "\n\n".join(parts)
        if len(body) > SIDE_CTX:
            body = "…" + body[-SIDE_CTX:]
        return f"（平台自动附上的主对话最新进展）\n{body}\n\n——\n\n"

    def live_of(self, cid):
        """这个对话正在进行的那一轮做到哪了，整理成文字；没在干活返回空。"""
        p = self.channel.progress_of.get(cid)
        if not p:
            return ""
        steps = p.get("steps") or []
        now = "正在进行的这一轮：" + ("已经做了 " + "；".join(steps[-15:]) if steps else "刚开始")
        if (p.get("text") or "").strip():
            now += "\n正在写的回答：" + p["text"].strip()[-1500:]
        files = list(dict.fromkeys((p.get("writing") or []) + (p.get("changed") or []) + (p.get("created") or [])))
        if files:                             # 侧边对话能动手了（#476）：告诉它主对话在动哪些文件，别撞上
            now += "\n主对话这一轮正在改的文件（不要动）：" + "、".join(self._short_path(cid, f) for f in files[-30:])
        now += "\n主对话还在干活：不要提交、推送、切分支、rebase、stash，不要重启服务；确实需要先问用户。"
        return now

    def _short_path(self, cid, path):
        """写给 Agent 看的文件名：在对话目录里的写相对路径，别的写全路径。"""
        try:
            root = os.path.realpath(self.chat_dir(cid))
        except Exception:
            return path
        rp = os.path.realpath(path)
        return os.path.relpath(rp, root) if rp.startswith(root + os.sep) else path

    def _came_from(self, cid, m):
        """个人空间群聊里点「单聊」过来的（#1147）：告诉员工用户是从哪个群、哪条回答过来的，需要时去读那个群。带过就清掉。"""
        c = m.get("came_from") or {}
        chats = self.chats()
        if cid in chats:
            chats[cid].pop("came_from", None)
            self.store.write(chats)
        from .search import short
        said = (c.get("text") or "").strip()
        return (f"（用户刚才在群聊「{c.get('title') or '群聊'}」里，从{c.get('who') or '你'}的这条回答点了「单聊」来找你"
                + (f"：「{said}」" if said else "") + "。下面的话可能和它有关；需要了解前因后果时，用 open_chat 读那个群聊，"
                + f"id={short(c.get('chat') or '')}。）\n\n")

    def set_came_from(self, cid, chat, title, who, text):
        """记下用户是从哪个群、哪条回答点「单聊」过来的（#1147），下一句交给员工时带上。只记个人空间的单聊。"""
        chats = self.chats()
        m = chats.get(cid)
        if not m or not m.get("space_chat") or m.get("members") or m.get("space_icon") is not None:
            raise Problem("只能从个人空间的群聊跳到单聊。")
        m["came_from"] = {"chat": str(chat or "")[:80], "title": str(title or "")[:60], "who": str(who or "")[:40],
                          "text": str(text or "")[:300], "at": time.time()}
        self.store.write(chats)
        return {}

    def _fork_note(self, cid, m):
        """分叉出来的对话第一次发消息时的说明（#507），带过就清掉标记。"""
        p = m.get("parent") or m.get("split_from") or ""
        title = (self.chats().get(p) or {}).get("title") or m.get("fork_title") or "原对话"
        chats = self.chats()
        if cid in chats:
            chats[cid].pop("fork_note", None)
            chats[cid].pop("fork_text", None)
            chats[cid].pop("side_out", None)
            self.store.write(chats)
        if m.get("side_out"):
            return SIDE_OUT_NOTE.format(title=title) + (self._old_talk(cid) if m.get("fork_text") else "")
        if not m.get("split_from") or m.get("parent"):
            return FORK_NOTE.format(title=title) + (self._old_talk(cid) if m.get("fork_text") else self._fork_open(cid, m))
        note = SOLO_NOTE.format(title=title)
        if self._effective(m)["base"] not in ("claude", "codex"):   # 别的底座会话不能分：把之前的问答写给它
            note += self._old_talk(cid)
        return note

    def _fork_open(self, cid, m):
        """从群成员、临时 Agent 的回答分叉时，问它自己的最后那句可能还没答完（#855）：会话里没有，补给它。"""
        if not m.get("fork_mention"):
            return ""
        rows = [r for r in self.channel.logs.read(cid)[:m.get("fork_upto") or 0] if r.get("type") == "answer" or r.get("type") == "user"
                and not r.get("by") and (r.get("call") or not (r.get("to") or r.get("multi")))]
        if not rows or rows[-1]["type"] == "answer":
            return ""
        return f"（分叉之前用户最后跟你说的是下面这句，那时你还没答完：）\n{self.mentions.public_question(rows[-1])}\n\n——\n\n"

    def _old_talk(self, cid):
        """会话接不上时，把这个对话里它自己之前的问答写成文字。只交给别人的问题不算（群聊背景里另外有）。"""
        from .mentions import CONTEXT_LIMIT
        rows = [r for r in self.channel.logs.read(cid) if r.get("type") in ("user", "answer") and (r.get("text") or "").strip()
                and (r.get("call") or not (r.get("to") or r.get("multi")))]
        if rows and rows[-1]["type"] == "user":   # 刚发的这一句，后面本来就有
            rows.pop()
        old = "\n\n".join(("用户：" if r["type"] == "user" else "你：") + r["text"].strip() for r in rows)
        return f"（之前的对话：）\n{old[-CONTEXT_LIMIT:]}\n\n——\n\n" if old else ""

    def _side_news(self, cid):
        """主对话发消息时带上的（#476）：它的侧边对话（和在里面被 @ 的）上次之后改了哪些文件、跑了哪些命令，正在做的也带上。
        从它分出去的对话（#507）也一样，只算分叉之后的，不带结论。
        各对话看到哪，记在主对话 meta 的 side_seen（对话 → 记录条数）；分叉第一次算从 fork_upto（复制过去的条数）开始。"""
        chats = self.chats()
        sides = [c for c, x in chats.items() if x.get("side_of") == cid]
        sides += [c for c, x in chats.items() if x.get("side_at") and x.get("mention_of") in sides]
        forks = [c for c, x in chats.items() if x.get("parent") == cid and not x.get("dispatched_from")
                 and not x.get("side_of") and not x.get("mention_of")]
        if not sides and not forks:
            return ""
        seen = dict((chats.get(cid) or {}).get("side_seen") or {})
        parts, kinds = [], set()
        for c in sides + forks:
            rows = self.channel.logs.read(c)
            files, runs = [], []
            start = seen.get(c)
            if start is None:                 # 分叉：复制过去的是原对话自己的；以前分的没记条数，从现在算起
                start = (chats[c].get("fork_upto", len(rows)) if c in forks else 0)
            for r in rows[start:]:
                if r.get("type") != "answer":
                    continue
                for f in r.get("changed") or []:
                    files.append(f.get("path") if isinstance(f, dict) else f)
                for st in r.get("steps") or []:
                    st = str(st)
                    if st.startswith(("运行：", "用管理员权限执行")):
                        runs.append(st.split("：", 1)[-1])
                    elif st.startswith("修改 ") and not r.get("changed"):
                        files.append(st[3:])
            p = self.channel.progress_of.get(c)
            if p:
                files += (p.get("writing") or []) + (p.get("changed") or []) + (p.get("created") or [])
            seen[c] = len(rows)
            files = [self._short_path(cid, f) for f in dict.fromkeys(f for f in files if f)]
            runs = list(dict.fromkeys(runs))
            if not files and not runs:
                continue
            x = chats.get(c) or {}
            kinds.add("分叉出去的对话" if c in forks else "侧边对话")
            who = (f"分叉「{x.get('title') or '分叉'}」" if c in forks
                   else f"侧边对话里被 @ 的 {(agents.get(x.get('agent')) or {}).get('name') or 'Agent'}" if x.get("side_at")
                   else f"侧边对话「{x.get('title') or '侧边对话'}」")
            line = who + ("（正在做）" if p else "") + "："
            if files:
                line += "改了 " + "、".join(files[-30:])
            if runs:
                line += ("；" if files else "") + "跑了 " + "；".join(r[:80] for r in runs[-15:])
            parts.append(line)
        if cid in chats:
            chats[cid]["side_seen"] = seen
            self.store.write(chats)
        if not parts:
            return ""
        where = "、".join(k for k in ("侧边对话", "分叉出去的对话") if k in kinds)
        return f"（平台自动附上的：用户在{where}里让别的会话动过这些，改之前先看一眼最新内容）\n" + "\n".join(parts) + "\n\n——\n\n"

    def work(self, src, text, title=None, agent=None, depth=1, again=None):
        """新开一个对话去动手。主对话派任务（#586、#960）在 jobs.py：卡片记在主对话里，做完 hand_back 交回，主对话的 Agent 接着处理；
        agent 是交给哪个 Agent（默认自己），again 是接着哪个任务对话做。
        被 @ 的 Agent（侧边对话里的 #290、群聊里的成员 #359）自己开的在这里：卡片（type=work）记在 @ 它的那个对话里（侧边对话 / 群聊），
        做完由它在那里汇报（Mentions.report），文件附在汇报下面。
        新对话的 dispatched_from 指主对话（侧边对话的主对话 / 群聊本身），同一个 Agent 时挂在它下面。返回 (新对话, 标题)。在主循环里调。"""
        from .session import Task
        sm = self.meta(src)
        if not sm.get("mention_of"):
            return jobs.dispatch(self, src, text, title, agent, depth, again)
        outer = sm.get("mention_of")          # @ 它的对话：卡片、汇报都在这里
        od = self.chats().get(outer) or {}
        aid = sm.get("agent")
        side = bool(sm.get("side_at"))
        of = od.get("side_of") if side else outer
        if far_group(sm):                     # 群在别的电脑上（#875）：任务在这台做，卡片、汇报交给群那台
            if not agents.get(aid):
                raise Problem("这里不能新开对话去做。")
            of = outer
        elif not outer or not od or not of or sm.get("remote_project") or not agents.get(aid) or (od.get("side_of") and not side):
            raise Problem("这里不能新开对话去做。")
        far = far_group(sm)
        om = self.chats().get(of) or {}
        title = " ".join((title or text).split())[:30] or "新任务"
        cid = self.new_chat(agent=aid, title=title, account=od.get("account"),
                            parent=of if om.get("agent") == aid else None)
        chats = self.chats()
        chats[cid]["dispatched_from"] = of
        chats[cid]["dispatched_by"] = aid     # 谁派的（#888）：被 @ 的成员自己开的算它自己的
        if far:                               # 群不在这台：记下群名和在哪台，「由 xx 派出」能显示、能跳
            chats[cid].update(dispatched_title=sm.get("title") or "群聊", dispatched_machine=far)
        cwd = sm.get("cwd")
        if cwd and cwd != agents.cwd(agents.get(aid)):   # 在主对话的目录里看的，就在那里做
            chats[cid]["cwd"] = cwd
        self.store.write(chats)
        main_title = (self.chat_view(of).get("title") if of in self.chats() else None) or sm.get("title") or "另一个对话"
        place = "侧边对话" if side else "群聊"
        self.channel._emit(cid, self.channel.logs.append(cid, {"type": "user", "id": "u-" + uuid.uuid4().hex[:10], "text": text,
                                                               "files": [], "from_chat": of, "dispatch": True}))
        wid = "k-" + uuid.uuid4().hex[:10]
        card = {"type": "work", "id": wid, "chat": cid, "agent": aid, "title": title, "state": "working"}
        if far:
            self.bg(self.mentions._tell_far("/api/peer/work", far, {"chat": outer, "sub": src, "agent": aid, "card": card}))
        else:
            self.channel._emit(outer, self.channel.logs.append(outer, card))
        head = ((f"[用户在对话「{main_title}」的侧边对话里请你动手做这件事" if side else f"[你在群聊「{main_title}」里被 @，要动手做这件事") +
                f"，新开这个对话来做；做完把结果写清楚（做了什么、怎么验收），会发回{place}] ")
        task = Task(head + text)
        task.depth = 1
        start = time.time()
        self._bridge(cid).chat(cid, "p2p").submit(task)
        self.works.add(wid)
        chats = self.chats()
        if outer in chats:
            chats[outer]["last_active"] = registry.now()
            self.store.write(chats)

        async def wait():
            try:
                state, answer = await task.future
            except Exception as e:
                state, answer = "error", str(e)
            rows = [r for r in self.channel.logs.read(cid) if r.get("at", 0) >= start]
            last = next((r for r in reversed(rows) if r.get("type") == "answer"), {})
            files = [{"name": r["name"], "path": r["path"], "size": r.get("size")} for r in rows if r.get("type") == "file"][-10:]
            state = {"ok": "done"}.get(state, state)
            text = answer or last.get("text") or ""
            self.works.discard(wid)
            how = {"done": "做完了", "error": "出错了", "stopped": "被停下了"}.get(state, "没做完")
            att = "".join(f"\n- {f['name']}（{f['path']}）" for f in files)
            if far:                           # 群在别的电脑上（#875）：更新那边的卡片，再由它在群里汇报（这一轮照 #873 交给群那台）
                done = dict(card, state=state, done_at=time.time())
                await self.mentions._tell_far("/api/peer/work", far, {"chat": outer, "sub": src, "agent": aid, "card": done})
                self.mentions.report_far(src, (
                    f"[你在群聊里新开的对话「{title}」{how}。下面是那边最后的回答" + ("和发出的文件" if files else "") +
                    "。请在群聊里用你的口吻向用户汇报：结果是什么、改了什么、PR 或文件在哪、要用户做什么（验收、拍板）。"
                    + ("要给用户的文件用 send_file 发出来，会附在你这条消息下面。" if files else "") +
                    "简短，不用复述全文；用户想看细节可以点卡片进那个对话。]\n\n"
                    + (text[:8000] or "（没有回答）") + (f"\n\n发出的文件：{att}" if files else "")))
                return
            if outer not in self.chats():
                return
            self.channel._emit(outer, self.channel.logs.append(outer, dict(card, state=state, done_at=time.time())))
            # 卡片只管进度；结果由它自己回去汇报，之后接着问也接得上
            self.mentions.report(outer, aid, (
                f"[你在{place}里新开的对话「{title}」{how}。下面是那边最后的回答" + ("和发出的文件" if files else "") +
                f"。请在{place}里用你的口吻向用户汇报：结果是什么、改了什么、PR 或文件在哪、要用户做什么（验收、拍板）。"
                + ("这些文件会附在你这条消息下面，不用再发。" if files else "") +
                "简短，不用复述全文；用户想看细节可以点卡片进那个对话。]\n\n"
                + (text[:8000] or "（没有回答）") + (f"\n\n发出的文件：{att}" if files else "")),
                {"files": files, "files_chat": cid} if files else {})
        t = asyncio.ensure_future(wait())
        self.background.add(t)
        t.add_done_callback(self.background.discard)
        return cid, title

    # ----- 交回主对话（#586） -----

    HAND_BACK = ("[{what}。能自己判断的直接接着做（验收、合并、派下一件……），需要用户拍板的在回答里问清楚，然后停下来等用户回复。"
                 "那边的原话用户在这里看不到，由你把结果告诉他：结论、要他做的事说全，不用逐字复述；想看细节可以点任务卡片进去。]\n\n")

    def hand_back(self, cid, rec, prompt, depth, still=None, done=None):
        """派出去的任务（或别的对话用 from_chat 发来的话）交回对话 cid：记一条 type=report（署名、Markdown、能点过去），
        对话的 Agent 跑一轮接着处理。它正在跑就排在这一轮后面；排着还没轮到时又到的，合成一轮（记录也在那一轮开始时才写，
        排在它的回答前面）。depth 是这是第几层自动接力，超过 MAX_DEPTH 只记下不自动跑，等用户开口时带上，免得两边来回停不下来。
        done：存着盘的那条（交接时收下的），这一轮交给 Agent 之后叫；自己一轮，不和没存盘的合，不然这一轮断在半路时说不清盘上有没有。still：任务卡住的提醒（#960）带的，轮到时已经不卡了就不说了；排着时被停掉的也不留到以后说。在主循环里调。"""
        from .session import MAX_AUTO, MAX_DEPTH, Task
        if cid not in self.chats():
            return False
        rec = dict(rec, id=rec.get("id") or "t-" + uuid.uuid4().hex[:10])
        gate = drain.of(self.home)
        if gate and not gate.release("有结果交回来"):   # 马上要停了：存好，起来后再交（take_held，#1170）
            if still is None:
                drain.store(self._bridge(cid), cid, {"text": prompt, "by": None, "back": rec, "depth": depth})
            return True
        if depth > MAX_DEPTH or self.auto_turns(cid) >= MAX_AUTO:
            self.channel._emit(cid, self.channel.logs.append(cid, rec))
            self.held.setdefault(cid, []).append(prompt)
            self._touch(cid)
            done and done()
            return True
        pend = None if done else self.inbox.get(cid)
        if pend and not pend["task"].future.done():   # 已经有一轮排着了，到时一起处理
            pend["items"].append((rec, prompt, depth, still))
            return True
        task = Task("")
        task.depth = depth
        pend = {"task": task, "items": [(rec, prompt, depth, still)]}
        task.on_sent = done
        if not done:
            self.inbox[cid] = pend

        def take():
            if self.inbox.get(cid) is pend:
                self.inbox.pop(cid)
            items, pend["items"] = [x for x in pend["items"] if x[3] is None or x[3]()], []
            for r, *_ in items:
                self.channel._emit(cid, self.channel.logs.append(cid, r))
            self._touch(cid)
            return items

        def on_start():
            items = take()
            if not items:
                return None
            autos = self._autos()
            autos[cid] = autos.get(cid, 0) + 1
            what = ("派出去的任务交回了结果" if all(x[0].get("task") for x in items) else "别的对话发来了消息") \
                if len(items) == 1 else f"有 {len(items)} 件交回来了，一起处理"
            head = self.HAND_BACK.format(what=what) if any(x[3] is None for x in items) else ""
            if any(x[3] for x in items):
                head += jobs.STUCK
            t = Task(head + "\n\n——\n\n".join(x[1] for x in items))
            t.depth = max(x[2] for x in items)
            t.future = task.future
            t.handed = True
            t.on_sent = done
            return t

        def dropped(_):                       # 排着时被停下了（/stop 清掉队列）：记录照样写上，等用户开口时带上
            pend["items"] = [x for x in pend["items"] if x[3] is None]
            items = take() if pend["items"] else []
            if items:
                self.held.setdefault(cid, []).extend(x[1] for x in items)
        task.on_start = on_start
        task.future.add_done_callback(dropped)
        self._bridge(cid).chat(cid, "p2p").submit(task)
        return True

    def _touch(self, cid):
        chats = self.chats()
        if cid in chats:
            chats[cid]["last_active"] = registry.now()
            self.store.write(chats)

    def _autos(self):
        """对话 → 用户上次开口后自动接着处理了几轮（#1020），用户一开口就清掉。只在内存里，重启从头算。"""
        return self.__dict__.setdefault("auto_runs", {})

    def auto_turns(self, cid):
        return self._autos().get(cid, 0)

    def held_note(self, cid):
        """交回来但没自动处理的：用户下次开口时带上（只带一次）。"""
        items = self.held.pop(cid, [])
        if not items:
            return ""
        return "（这期间别的对话交回来这些，还没处理过，和用户这次说的一起看）\n\n" + "\n\n——\n\n".join(items) + "\n\n——\n\n"

    def message_from(self, src, cid, text, acct=None):
        """/api/chat/send 带 from_chat（#586）：对话 src 里的 Agent 往对话 cid 发的话。显示成它署名的消息（不当成用户说的），
        cid 的 Agent 接着处理（规则和任务交回一样）。src 要在这台电脑上、这个账号看得到。在主循环里调。"""
        chats = self.chats()
        sm, tm = chats.get(src), chats.get(cid)
        if not sm or src == cid or sm.get("remote_project") or sm.get("helper"):
            raise Problem("找不到发消息的那个对话，或者它不在这台电脑上。")
        if not share.chat_filter(self, acct)(src, sm.get("agent")):
            raise Problem("找不到发消息的那个对话，或者它不在这台电脑上。")
        if not tm:
            raise Problem("找不到这个对话。")
        if not (text or "").strip():
            raise Problem("消息是空的。")
        if not self.channel.logs.read(cid) and not tm.get("dispatched_from"):   # 刚开、还没说过话的：算从那边派来的，挂在它下面
            tm["dispatched_from"] = src
            tm["dispatched_by"] = sm.get("agent")
            self.store.write(chats)
        c = self._bridge(src).chats.get(src)
        cur = (getattr(c, "current", None) or (None,))[0] if c else None
        depth = getattr(cur, "depth", 0) + 1
        is_task = sm.get("dispatched_from") == cid
        title = (self.chat_view(src).get("title") if src in chats else None) or "另一个对话"
        aid = sm.get("agent")
        name = (agents.get(aid) or {}).get("name") if aid else None
        rec = {"type": "report", "chat": src, "agent": aid, "title": title, "text": text.strip()[:20000], **({"task": True} if is_task else {})}
        who = f"{'任务' if is_task else '对话'}「{title}」" + (f"（{name}）" if name else "")
        return self.hand_back(cid, rec, f"【{who}发来】\n\n{text.strip()[:8000]}", depth)

    # ----- 对话之间转交（#121） -----

    async def relay(self, src, sid, text, wait=0):
        """把 text 交给会话 sid 所在的那个对话（同一个 Agent 的网页对话，或者终端、桌面端里的 Claude Code 对话），
        排在它手头这一轮后面。wait 秒内等它回答完就返回 (state, 回答)，否则 ("sent", "")。
        终端、桌面端正开着这个对话时不写进去（两边同时写会分叉），返回 ("open", 在哪开着)。"""
        from . import history
        from .session import Task
        sm = self.chats().get(src) or {}
        if sm.get("mention_of"):              # 群聊里被 @ 的成员：来源记成那个群聊（子对话不进列表）
            src = sm["mention_of"]
        target = next((cid for cid, m in self.chats().items()
                       if m.get("session_id") == sid and cid != src
                       and not (m.get("mention_of") or m.get("project") or m.get("schedule"))), None)
        if not target:
            try:
                r = self._external("x:" + sid)
            except Problem:
                raise Problem("找不到这个对话。")
            if r.get("source") != "终端" or r.get("base") != "claude":
                raise Problem(f"{r.get('source')}里的对话在那边的进程里，转交不了，请用户到那边说。")
            if sm.get("agent") and r.get("agent") != sm.get("agent"):
                raise Problem("只能转交给同一个 Agent 的对话；要和别的 Agent 协作，请用户拉群聊。")
            where = history.open_elsewhere(sid)
            if where:
                return "open", where
            target = self.new_chat(agent=r["agent"], link=sid, title=r["title"], source=r["source"])
        elif sm.get("agent") and self.chats()[target].get("agent") != sm.get("agent"):
            raise Problem("只能转交给同一个 Agent 的对话；要和别的 Agent 协作，请用户拉群聊。")
        elif self._linked(self.meta(target)) and history.open_elsewhere(sid):   # 接着终端对话聊的网页对话，那边又开着
            return "open", history.open_elsewhere(sid)
        title = (self.chat_view(src).get("title") if src in self.chats() else None) or "另一个对话"
        mid = "u-" + uuid.uuid4().hex[:10]
        self.channel._emit(target, self.channel.logs.append(target, {"type": "user", "id": mid, "text": text, "files": [],
                                                                      "from_chat": src, "relay": True}))
        chats = self.chats()
        if target in chats:
            chats[target]["last_active"] = registry.now()
            self.store.write(chats)
        task = Task(f"[用户在这个 Agent 的另一个对话「{title}」里，让那边的你把下面这段话转交过来，请照常处理] {text}")
        task.relayed = True                   # 它处理这条时不能再往外转交，免得来回停不下来
        self._bridge(target).chat(target, "p2p").submit(task)
        if not wait:
            return "sent", target
        try:
            state, answer = await asyncio.wait_for(asyncio.shield(task.future), wait)
        except asyncio.TimeoutError:
            return "waiting", target
        return {"ok": "done"}.get(state, state), answer

    def dispatch_self(self, src, text, depth):
        """对话里的助手给自己派活（ask_agent 发给自己，#179）：新开一个同样设置的对话去做，挂在发起的对话下面。
        返回 (新对话, Task)。在主循环里调。"""
        from .session import Task
        sm = self.meta(src)
        outer = sm.get("mention_of") or src   # 群聊里被 @ 的成员：来源记成那个群聊（子对话不进列表）
        om = self.chats().get(outer) or {}
        aid, t = sm.get("agent"), sm.get("temp")
        cid = self.new_chat(agent=aid, temp=dict(t) if t else None, title=" ".join(text.split())[:30] or "派出的任务",
                            account=sm.get("account"), parent=outer if om.get("agent") == aid else None)
        chats = self.chats()
        chats[cid]["dispatched_from"] = outer
        chats[cid]["dispatched_by"] = aid
        if t and not t.get("dir"):            # 没选目录的临时对话：用发起的那个的临时目录，看得到它做出来的文件
            chats[cid]["temp"]["scratch"] = t.get("scratch") or src
        self.store.write(chats)
        title = (self.chat_view(outer).get("title") if outer in self.chats() else None) or "另一个对话"
        self.channel._emit(cid, self.channel.logs.append(cid, {"type": "user", "id": "u-" + uuid.uuid4().hex[:10], "text": text,
                                                               "files": [], "from_chat": outer, "dispatch": True}))
        task = Task(f"[你在另一个对话「{title}」里给自己派了这件事，新开这个对话来做；做完把结果写清楚，会交回那边] {text}")
        task.depth = depth
        self._bridge(cid).chat(cid, "p2p").submit(task)
        return cid, task

    def to_main(self, sub, text, depth):
        """群里被 @ 的成员把一件事交给本群的主 Agent（ask_agent 找主 Agent，#488）：群里记成它 @ 主 Agent 的一句话，
        主 Agent 跑一轮处理，回答在群里。不等它答完（主 Agent 可能正忙）。depth 是这一轮算第几层派出来的。在主循环里调。"""
        sm = self.meta(sub)
        return self._to_main(sm["mention_of"], sm.get("agent"), text, depth)

    def _to_main(self, cid, aid, text, depth):
        from . import groups
        from .session import Task
        main = (self.chats().get(cid) or {}).get("agent")
        self.channel._emit(cid, self.channel.logs.append(cid, {"type": "user", "id": "u-" + uuid.uuid4().hex[:10], "text": text,
                                                               "files": [], "to": [main], "by": aid}))
        chats = self.chats()
        if cid in chats:
            chats[cid]["last_active"] = registry.now()
            self.store.write(chats)
        name = self.mentions._agent_name(aid)
        task = Task(groups.note_prefix(self, cid, groups.MAIN) + self.mentions.unseen(cid) +
                    f"[群成员「{name}」在群里 @ 了你，把下面这件事交给你接着处理。它不等你的回答，你的回答群里的人都看得到] {text}")
        task.depth = depth
        self._bridge(cid).chat(cid, "p2p").submit(task)
        return task

    def deliver(self, cid, text):
        """把一段话作为新的一轮交给对话 cid（派出去的活做完了，结果交回发起的对话，#179）。不记成用户说的。"""
        from .session import Task
        if cid not in self.chats():
            return False
        self._bridge(cid).chat(cid, "p2p").submit(Task(text))
        return True

    async def skip_step(self, cid):
        """结束卡住的那一步，接着做（#109）。"""
        c = self._bridge(cid).chats.get(cid)
        return bool(c and await c.skip())

    def _stall(self, cid):
        """这个对话（群聊连同里面被 @ 的成员）卡住的那一步：{step, secs, chat}。"""
        p = self.channel.progress_of
        hits = [dict(v["stall"], chat=k) for k, v in list(p.items())
                if (k == cid or k.startswith(f"m-{cid}-")) and v.get("stall")]
        return max(hits, key=lambda x: x["secs"]) if hits else None

    async def stop_chat(self, cid):
        hit = await self.mentions.stop_all(cid)
        for run in [k for k, x in self.chats().items() if x.get("shown_in") == cid]:   # 定时任务另开会话正在跑的（#632）
            for b in list(self.bridges.values()):
                c = b.chats.get(run)
                if c and c.busy:
                    hit = bool(await c.stop()) or hit
        b = self._bridge(cid)
        c = b.chats.get(cid)
        return bool(c and await c.stop()) or hit

    async def action(self, cid, mid, value):
        cid = self.channel.card_owner(cid, mid)
        b = self._bridge(cid)
        card, toast = await b.on_action(CardAction(chat_id=cid, message_id=mid, operator_id=OWNER, value=value or {}))
        if card:
            await self.channel.update_card(mid, card)
        return {"toast": toast}

    async def set_chat(self, cid, key, value, member=None):
        if key not in ("model", "effort", "perm", "perm_once", "turn_free", "fast"):
            raise Problem("只能改模型、思考深度、速度和权限。")
        if member:                            # 群成员在这个群里用的模型、思考深度：记在它的子会话上（#855）
            if key == "fast":
                raise Problem("群成员的速度不能在这里改。")
            if key not in ("model", "effort"):
                raise Problem("权限在群聊里统一设置。")
            m = self.meta(cid)
            if member not in (m.get("members") or []) or member == m.get("agent"):
                raise Problem("这个成员的设置不能在这里改。")
            if agents.get(member):
                sub = self.mentions._ensure(cid, member, self.chat_view(cid).get("dir"), m.get("title") or "群聊")
                await self.set_chat(sub, key, value)
            elif self.mentions.far_agent(member):     # 别的电脑上的成员：记在群聊这边，@ 它时随任务带过去
                chats = self.chats()
                ms = dict(chats[cid].get("member_set") or {})
                one = {k: v for k, v in (ms.get(member) or {}).items() if k != key}
                if value:
                    one[key] = value
                if one:
                    ms[member] = one
                else:
                    ms.pop(member, None)
                if ms:
                    chats[cid]["member_set"] = ms
                else:
                    chats[cid].pop("member_set", None)
                self.store.write(chats)
            else:
                raise Problem("这个成员的设置不能在这里改。")
            return dict(self.chat_view(cid), member_cfg=self.member_cfg(cid))
        b = self._bridge(cid)
        c = b.chat(cid, "p2p")
        if key.startswith("perm") or key == "turn_free":     # 权限（#396）
            if c.agent != "claude" or not c.perm_ok():
                raise Problem("这个对话不能改权限。")
            await c.set_perm(perm=value if key == "perm" else False, once=value if key == "perm_once" else None,
                             turn_free=bool(value) if key == "turn_free" else None)
            if key != "turn_free":            # 群聊的权限管所有成员（#855）：本机的子会话跟着改，下一步就按新的来
                for sub in self.mentions.member_subs(cid):
                    await self.mentions.sync_perm(cid, sub)
        elif key == "fast":                   # 极速（#1120）：True / False 记在对话上，None 跟随 Codex 设置
            if c.agent != "codex" or not c.fast_tier():
                raise Problem("这个模型没有极速档。")
            c.set(fast=None if value is None else bool(value))
        elif value:
            if key == "effort" and c.agent == "codex":
                from . import models
                if not models.codex_effort_ok(value, c.model, b.path):
                    raise Problem("这个模型不支持这个思考深度。")
            c.set(**{key: value})
        else:
            c.follow(key)
        return self.chat_view(cid)

    def _scratch(self, cid, m):
        """这个对话自己的临时文件夹（~/.ccim/scratch 下面那一层的）。用户选的文件夹、Agent 的项目目录不算，返回 None。"""
        base = os.path.abspath(os.path.join(registry.HOME, "scratch"))
        t = m.get("temp") or {}
        p = m.get("cwd") if m.get("agent") else t.get("dir") or os.path.join(base, t.get("scratch") or cid)
        p = os.path.abspath(p) if p else ""
        return p if os.path.dirname(p) == base and os.path.basename(p) else None

    def _scratch_free(self, path):
        """这个临时文件夹没人用了：没有别的对话还在用（分叉出来的、几个助理对话共用的），也没成为哪个 Agent 的工作目录（#318）。"""
        if any(self._scratch(c, m) == path for c, m in self.chats_view().items() if c not in self.store.deleted):
            return False
        dirs = [os.path.abspath(a["dir"]) for a in agents.all_agents().values() if a.get("dir")]
        return not any(d == path or d.startswith(path + os.sep) for d in dirs)

    def _auto_keep(self, cid, scratch):
        """到期自动删对话时，它的临时文件夹要不要留着：返回原因，空的是可以移走。读不到引用也留着。"""
        try:
            return storage.auto_keep(scratch, cid, storage.with_index(storage.refs_of(self)))
        except Exception:
            log.warning("看临时文件夹还有没有用出错，先留着：%s", scratch, exc_info=True)
            return "出错"

    async def delete_chat(self, cid, auto=False):
        chats = self.chats()
        if cid in chats and chats[cid].get("busy"):
            raise Problem("它还在干活，先停下再删。")
        try:                                  # 先记下它发过的文件（#1024）：记不下就整个不删，对话和记录都留着，下次再试
            await asyncio.to_thread(self.channel.logs.keep, cid)
        except (OSError, storage.Unreadable):
            log.warning("没能留下保护标记，先不删对话：%s", cid, exc_info=True)
            raise Problem(KEEP_FAIL.format(what="删"))
        gone = chats.get(cid) or {}
        scratch = self._scratch(cid, gone)
        keep = ""
        if auto and scratch:                  # 到期自动清理（#1024）：删记录之前先看临时文件夹里有没有发过的文件、是不是还有人在用
            keep = await asyncio.to_thread(self._auto_keep, cid, scratch)
        await self.mentions.delete_subs(cid, auto)
        for c in [c for c, x in chats.items() if x.get("side_of") == cid]:   # 它的侧边对话一起删
            await self._drop_side(c, auto)
        self.store.deleted.add(cid)
        for key, b in list(self.bridges.items()):
            c = b.chats.pop(cid, None)
            if c:
                await c.stop()
                if c.worker:
                    c.worker.cancel()
            if key == "temp:" + cid:
                self.bridges.pop(key, None)
        self.store.write(self.chats())
        self.channel.logs.remove(cid)
        if keep:
            log.info("到期清理对话，临时文件夹留着（%s）：%s", keep, scratch)
        elif scratch and self._scratch_free(scratch):   # 它的临时文件夹（#921）：空的删掉，有东西的移到废纸篓
            label = f"{gone.get('title') or '对话'}（{os.path.basename(scratch)}）"
            try:
                await asyncio.to_thread(workspace.discard, scratch, label)
            except OSError:
                log.warning("没处理掉临时文件夹 %s", scratch, exc_info=True)

    def delete_terminal(self, cid):
        """终端里的 Claude Code 对话：连对话记录一起删（#61）。飞书、微信里的还在被机器人用，不删。"""
        r = self._external(cid)
        if r.get("source") != "终端" or r.get("base") != "claude":
            raise Problem("只有终端里的对话能一起删除。")
        from claude_agent_sdk import delete_session
        try:
            delete_session(r["sid"], directory=agents.cwd(agents.get(r["agent"])))
        except FileNotFoundError:
            pass
        self.mark_chat(cid, {"hidden": True})
        getattr(self, "_ext_seen", {}).pop(cid, None)

    # ----- 给网页的数据 -----

    class ViewSettings:
        """同一批列表行只查一次各 Agent、渠道和配置。每批单独创建，不跨请求复用。"""
        def __init__(self):
            self.config = registry.global_config()
            self.days = archive_days(self.config)
            self.agents = {}
            self.defaults = {}
            self.channels = {}
            self.sides = None                 # 主对话 → 它的侧边对话（#1178）：几百行一起算时只翻一遍

        def sides_of(self, chats, cid):
            if self.sides is None:
                self.sides = {}
                for c, x in chats.items():
                    if x.get("side_of") and not x.get("side_moved"):
                        self.sides.setdefault(x["side_of"], []).append((c, x))
            return self.sides.get(cid) or []

        def channel_chats(self, cwd):
            if cwd not in self.channels:
                self.channels[cwd] = registry.all_chats(cwd)
            return self.channels[cwd]

        def agent(self, aid):
            if not aid:
                return None
            if aid not in self.agents:
                self.agents[aid] = agents.get(aid)
            return self.agents[aid]

        def model(self, base, path):
            key = base, path
            if key not in self.defaults:
                self.defaults[key] = _defaults(base, path)
            return self.defaults[key]

    def _effective(self, m, c=None, *, settings=None):
        """这个对话实际用的底座、模型、思考深度（和是不是跟随默认）。"""
        settings = settings or self.ViewSettings()
        a = settings.agent(m.get("agent"))
        t = m.get("temp") or {}
        base = (a or {}).get("base") or t.get("base") or "claude"
        g = settings.config
        px = "" if base == "claude" else "codex_"
        c = c or {}
        keep = c.get("keep") or {}            # 改 Agent 设置时选了只用于新对话：留着当时的（#387）
        model = c.get("model") or (keep["model"] if "model" in keep else (a or t).get("model")) or g.get(px + "model")
        effort = c.get("effort") or (keep["effort"] if "effort" in keep else (a or t).get("effort")) or g.get(px + "effort")
        dm, de = settings.model(base, agents.cwd(a) if a else (t.get("dir") or os.path.expanduser("~")))
        fast = None
        if base == "codex":                   # 极速（#1120）：模型没有极速档就不给，网页不显示这一项
            from . import codex as cx, models
            where = agents.cwd(a) if a else (t.get("dir") or os.path.expanduser("~"))
            if models.codex_fast_tier(model or dm, where):
                fast = c.get("fast") if c.get("fast") is not None else cx.fast_default(where)
        return {"base": base, "model": model or dm, "effort": effort or de, "fast": fast,
                "model_custom": bool(c.get("model") or keep.get("model")), "effort_custom": bool(c.get("effort") or keep.get("effort")),
                "perm": c.get("perm"), "perm_once": c.get("perm_once") is not False,
                "turn_free": bool(c.get("turn_free")), "swap": c.get("swap") if base == "claude" else None}

    def _fork_title(self, cid, m):
        """分叉出来、还没开口的对话：用分叉那条回答之前的问题当标题；开口后第一句话就是标题。"""
        if not m.get("parent"):
            return None
        q = next((r.get("text") for r in reversed(self.channel.logs.read(cid)) if r.get("type") == "user" and r.get("text")), "")
        q = title_text(q)
        return f"从「{q[:16]}{'…' if len(q) > 16 else ''}」分出" if q else None

    def chat_view(self, cid, *, m=None, summ=None, settings=None):
        if m is None:
            m = self.meta(cid)
        if summ is None:
            summ = board_mod.summary(self.channel.logs, cid)
        settings = settings or self.ViewSettings()
        a = settings.agent(m.get("agent"))
        t = m.get("temp") or {}
        tr = self.app_translate(cid)
        if tr and "show" not in tr:           # /cn2en 只管开关和底座（#973），怎么显示按账号的设置
            tr = {**tr, "show": translate.settings(share.chat_owner(self, cid))["show"], "own": True}
        return {"id": cid, **({"translate": tr} if tr else {}), "title": m.get("title") or self._fork_title(cid, m) or "新对话", "agent": m.get("agent"),
                "agent_name": a["name"] if a else None, "temp": bool(not m.get("agent")), **({"via_chats": True} if m.get("via_chats") else {}),
                "dir": m.get("cwd") or (a.get("dir") if a else t.get("dir")), "busy": bool(m.get("busy")),
                **({"member_hidden": True} if m.get("mention_of") and not _listed_member(self, cid, m, summ) else {}),
                "mention_of": m.get("mention_of"), "side_of": m.get("side_of"), "side_at": bool(m.get("side_at")), "group": self._group_of(m),
                "split_from": {"id": m["split_from"], "title": (self.chats_view().get(m["split_from"]) or {}).get("title")
                               or m.get("split_title") or "群聊", **({"machine": m["split_machine"]} if m.get("split_machine") else {})}
                if m.get("split_from") else None,
                "dispatched_from": self.dispatched_from(m),
                **(self._space_fields(cid, m, summ) if m.get("space_chat") else {}),
                "members": [a for a in m.get("members") or [] if a != m.get("agent")], "note": m.get("note") or "",
                # project：老的项目留下的对话（编号 p- 开头；项目已经拿掉，#935），不进各个列表，这里只标来源
                "source": f"项目「{m.get('title')}」" if m.get("project") else f"定时任务「{m.get('title')}」" if m.get("schedule")
                else "群聊" if m.get("mention_of") else "待办" if m.get("todo_of") else m["source"] if self._linked(m)
                else (t.get("app") or m.get("app") or {}).get("name") or "网页", "app": t.get("app") or m.get("app"), "project": m.get("project"), "schedule": m.get("schedule"),
                "listed": listed(cid, m), "pocket": bool(m.get("pocket")), "review": bool(m.get("review")), "review_span": board_mod.span(m),
                "company": m.get("company"), "staff": m.get("staff"),   # 一人公司（已下线）留下的对话的标记：网页据此不列
                "origin_source": m.get("source"),
                "parent": m.get("parent") or ("x:" + m["origin"] if m.get("origin") and not self._linked(m) else None),
                **{k: m.get(k) for k in MARKS if k != "title"}, "delete_at": delete_at(m, settings.days), "kb_dirs": m.get("kb_dirs") or [],
                **self._board_marks(cid, m, summ), "issue": self._issue(cid, m, summ),
                "brief": m.get("brief"), "doing": ((self.channel.progress_of.get(cid) or {}).get("steps") or [None])[-1],
                **self._sides_mark(cid, m, settings),
                "since": int(self.channel.turn_t0[cid]) if m.get("busy") and cid in self.channel.turn_t0 else None,   # 任务面板显示这一轮跑了多久（#659）
                "stall": self._stall(cid), "bg": self.channel.bg_of.get(cid) or [],
                "limit": {"until": m["limit"].get("until"), "text": limits.text(m["limit"].get("until") or 0)}
                if isinstance(m.get("limit"), dict) and not m.get("busy") else None,
                "last_active": m.get("last_active"), "created": m.get("created"), "ctx": m.get("ctx"),
                "member_ctx": self.mentions.member_ctx(cid, m), **self._effective(m, m, settings=settings),
                "perm_ok": not (share.chat_owner(self, cid) or m.get("helper"))}

    def dispatched_from(self, m):
        """派出这个任务的那个对话：编号、标题、是哪个 Agent 派的。对话已经删掉的带 gone，没标完成、任务面板会列的带 on。"""
        of = m.get("dispatched_from")
        if not of:
            return None
        src = self.chats_view().get(of)
        far = {"machine": m["dispatched_machine"]} if m.get("dispatched_machine") else {}
        return {"id": of, "title": (src or {}).get("title") or m.get("dispatched_title") or "另一个对话",
                "agent": m.get("dispatched_by") or (src or {}).get("agent"), **far,
                **({"gone": True} if not src and not far else {"on": True} if src and not src.get("archived") and not src.get("space_chat") else {})}

    def _group_of(self, m):
        """群成员的子对话在哪个群里（#409）：网页标「成员」/「侧边对话」，点「在群聊里 @ 的」跳过去。"""
        of = m.get("mention_of")
        if not of:
            return None
        g = self.chats_view().get(of)
        return {"id": of, "title": (g or {}).get("title") or m.get("title") or "群聊", "machine": m.get("mention_machine"),
                "side": bool(m.get("side_at") or (g or {}).get("side_of"))}

    @staticmethod
    def _linked(m):
        """接着终端、桌面端的对话聊，而且还在用原来那个会话（没退回、没因为接不上换成新会话）。"""
        return bool(m.get("continued_at") and m.get("origin") and m.get("session_id") == m["origin"])

    def member_cfg(self, cid):
        """群里本机各成员在这个群用的底座、模型、思考深度（#855）：没单独设置的跟随它自己 Agent 的设置。"""
        m = self.meta(cid)
        if not m.get("agent") or not m.get("members"):
            return {}
        chats, settings, out = self.chats(), self.ViewSettings(), {}
        for aid in m["members"]:
            if aid == m["agent"]:
                continue
            if agents.get(aid):
                sub = chats.get(self.mentions._active(cid, aid)) or {"agent": aid}
                e = self._effective(sub, sub, settings=settings)
                out[aid] = {k: e[k] for k in ("base", "model", "effort", "model_custom", "effort_custom")}
                continue
            a = self.mentions.far_agent(aid)      # 别的电脑上的：它自己的设置看上次汇总的
            if a:
                s, d = (m.get("member_set") or {}).get(aid) or {}, a.get("defaults") or {}
                out[aid] = {"base": a.get("base") or "claude", "model": s.get("model") or a.get("model") or d.get("model"),
                            "effort": s.get("effort") or a.get("effort") or d.get("effort"),
                            "model_custom": bool(s.get("model")), "effort_custom": bool(s.get("effort"))}
        return out

    def chat_detail(self, cid):
        if cid.startswith("x:"):
            return self.external_detail(cid)
        v = self.chat_view(cid)
        v["log"] = feed_hidden(self.mentions.lost(self.channel.logs.read(cid)), self.meta(cid).get("feed_shown"))
        v["rewind"] = self.rewindable(cid, v["log"])
        if any(r.get("turn") for r in v["log"]):        # 撤销过的轮次（#617）：回答下面不再给撤销
            gone = turnsnap.reverted(cid)
            if gone:
                v["log"] = [dict(r, turn_reverted=True) if r.get("turn") in gone else r for r in v["log"]]
        if self.dev and any(r.get("type") == "ship" for r in v["log"]):   # 上线确认卡片（#1073）：老卡片的最终状态
            v["log"] = [dict(r, final=self.dev.pr_final(r.get("pr"), r.get("at"))) if r.get("type") == "ship" else r for r in v["log"]]
        v["chapters"] = self.meta(cid).get("chapters") or {}
        v["member_cfg"] = self.member_cfg(cid)
        v["forks"] = self._forks_of(cid)
        v["private"] = self.private_of(cid)   # 群成员的子会话：私聊过就打开那个对话（#873）
        for r in v["log"]:                    # 平台重启过：没处理的密码卡片作废
            if r.get("type") == "secret" and r.get("state") == "pending" and r["id"] not in self.channel.secrets:
                r.update(state="expired")
            elif r.get("type") == "work" and r.get("state") == "working" and r["id"] not in self.works:
                r.update(state="lost")
        v["progress"] = self.channel.progress_of.get(cid) or next(   # 定时任务另开会话正在跑的（#632）
            (p for k, p in list(self.channel.progress_of.items()) if k.startswith("s-") and self.channel.shown_in(k) == cid), None)
        try:
            v["ws_root"] = os.path.realpath(self.chat_dir(cid))
        except Problem:
            v["ws_root"] = None
        far = self.mentions.far_progress           # 别的电脑上的成员：取结果时带回来的进度（#833）
        v["sub_progress"] = {r["chat"]: self.channel.progress_of.get(r["chat"]) or far[r["chat"]] for r in v["log"]
                             if r.get("type") == "mention" and (r.get("chat") in self.channel.progress_of or r.get("chat") in far)}
        m = self.meta(cid)
        if m.get("origin"):
            from . import history
            a = agents.get(m["agent"]) if m.get("agent") else None
            cwd = agents.cwd(a) if a else None
            rows = history.read(v["base"], m["origin"], cwd)
            if m.get("continued_at"):         # 接着原来的会话聊：分隔线以上是转过来之前的，之后别处说的穿插显示
                at = m["continued_at"]
                v["earlier"] = [r for r in rows if (r.get("at") or 0) < at]
                v["elsewhere"] = self._elsewhere([r for r in rows if (r.get("at") or 0) >= at], v["log"]) \
                    if self._linked(m) else []
                if m.get("busy"):             # 正在答的这一轮还没对上号，先不当成别处说的
                    asked = max([r.get("at") or 0 for r in v["log"] if r.get("type") == "user"] or [0])
                    v["elsewhere"] = [r for r in v["elsewhere"] if (r.get("at") or 0) < asked - 1]
                if self._linked(m):
                    v["linked"] = True
                    v["open_elsewhere"] = history.open_elsewhere(m["origin"])
                    v["sig"] = history.sig(v["base"], m["origin"], cwd)
            else:
                v["earlier"] = rows
        elif m.get("away"):                   # 转到微信、飞书接着聊过（#212）：那边说的从同一个会话的记录里读
            from . import history
            a = agents.get(m["agent"]) if m.get("agent") else None
            cwd = agents.cwd(a) if a else None
            sid = m.get(registry.sid_key(v["base"]))
            away = m["away"]
            rows = history.read(v["base"], sid, cwd) if sid else []
            if v["base"] != "claude":         # Codex 的记录没有消息编号，认不出哪些是网页说的：只取在那边的那几段时间
                rows = [r for r in rows if any(x["at"] <= (r.get("at") or 0) < (x.get("back") or float("inf")) for x in away)]
            ew = self._elsewhere([r for r in rows if (r.get("at") or 0) >= away[0]["at"]], v["log"])
            if m.get("busy"):
                asked = max([r.get("at") or 0 for r in v["log"] if r.get("type") == "user"] or [0])
                ew = [r for r in ew if (r.get("at") or 0) < asked - 1]
            for r in ew:                      # 每条是在哪边说的：它之前最近的那次转过去
                r["via"] = next((x["to"] for x in reversed(away) if (r.get("at") or 0) >= x["at"]), away[0]["to"])
            v["elsewhere"], v["away"] = ew, True
            v["sig"] = history.sig(v["base"], sid, cwd) if sid else None
        return v

    def _forks_of(self, cid):
        """从这个对话分出去的：原回答下标「已分叉」。按 fork_at（会话里的消息编号）或 fork_row（那条回答的时间）对上，不按下标（#288）。"""
        out = []
        for k, c in self.chats().items():
            if c.get("parent") != cid or c.get("hidden"):
                continue
            out.append({"id": k, "title": c.get("title") or self._fork_title(k, c) or "新对话",
                        "uuid": None if c.get("fork_mention") else c.get("fork_at"),   # 从临时 Agent 的回答分的：fork_at 是主会话的位置，不是那条回答
                        "row": c.get("fork_row"), "created": c.get("created")})
        out.sort(key=lambda f: f.get("created") or "")
        return out

    @staticmethod
    def _elsewhere(rows, log):
        """原来的会话里、转到网页之后的内容，去掉网页自己说的：剩下的就是在终端、桌面端里接着说的。"""
        mine = set()
        for r in log:
            if r.get("type") == "answer":
                mine |= {r.get("prompt"), (r.get("fork") or {}).get("at")}
        mine.discard(None)
        out, skip = [], False
        for r in rows:
            if r["type"] == "user":
                skip = r.get("uuid") in mine
            elif r.get("uuid") in mine:
                skip = True
            if not skip:
                out.append(dict(r, elsewhere=True))
        return out

    # ----- 对话列表：整体状态里只带一部分，其余按页取（#268） -----
    # 对话一直在涨，每次都给全部对话生成列表数据、整份传给网页太重。先用记录里现成的字段挑出要的，只给挑中的生成。

    def _tops(self, ok, settings=None):
        """列表里的对话，新的在前：[(最后活跃, 编号, 网页对话的记录 或 None, 飞书 / 微信 / 终端里那行 或 None)]。"""
        out = [(m.get("last_active") or "", cid, m, None) for cid, m in self.chats().items()
               if board_mod.top_level(m, cid) and ok(cid, m.get("agent"))]
        out += [(r.get("last_active") or "", r["id"], None, r) for r in self.external_chats(settings=settings) if ok(r["id"], r.get("agent"))]
        out.sort(key=lambda t: (t[0], t[1]), reverse=True)
        return out

    @staticmethod
    def _archived(t):
        return bool((t[2] if t[2] is not None else t[3]).get("archived"))

    def _hot(self, t, summaries):
        """一直带在整体状态里的：置顶、星标、在干活 / 卡住 / 群里有人在干活、等你处理、没看过的回答。"""
        m = t[2] if t[2] is not None else t[3]
        if m.get("pin") is not None or m.get("busy") or m.get("limit"):
            return True
        if t[2] is None:
            return False
        if self._stall(t[1]) or self.mentions.crew(t[1], m):
            return True
        summ = summaries[t[1]] = board_mod.summary(self.channel.logs, t[1])
        return bool(board_mod.attention(m, summ) or board_mod.unread(m, summ))

    def _parent(self, t):
        if t[2] is None:
            return t[3].get("parent")
        m = t[2]
        return m.get("parent") or ("x:" + m["origin"] if m.get("origin") and not self._linked(m) else None)

    def _row(self, t, settings=None, summ=None):
        return t[3] if t[3] is not None else self.chat_view(t[1], m=t[2], summ=summ, settings=settings)

    @staticmethod
    def _listed(t):
        """出现在「对话」列表里的：和 Agent 的对话在 Agent 页里列（走 /api/agent），不算在这里；
        从「对话」里 @ 它开始的（via_chats，#1124）两边都列。"""
        m = t[2] if t[2] is not None else t[3]
        return not m.get("agent") or bool(m.get("via_chats"))

    def _blank_app(self, t):
        """应用开的、还没说过话的对话（#616）：不进「对话」列表和 Agent 页，免得应用每开一次就多一条空的。"""
        m = t[2]
        if m is None or m.get("busy") or not ((m.get("temp") or {}).get("app") or m.get("app")):
            return False
        return self.channel.logs.empty(t[1])

    def _joined(self, acct):
        """被拉进别人群里的对话（#419）：和 Agent 的也列在「对话」里（那个 Agent 不在自己的 Agent 页）。"""
        who = people.me(acct)
        return {cid for cid, ps in people.visible_map(self).items() if who in ps}

    def chat_head(self, acct=None, *, settings=None):
        """整体状态里的对话：「对话」列表里最近 CHAT_PAGE 条（不含归档）、常驻的（和 Agent 的对话也算）、它们分叉前的原对话
        （分叉出来的挂在它下面）。另外给列表里更早的、已归档的各有多少，和翻下一页从哪开始。"""
        settings = settings or self.ViewSettings()
        picked, summaries, more, subs = self._head(acct, settings)
        with perf.part("chats.rows"):
            rows = [self._row(t, settings, summaries.get(t[1])) for t in picked]
            return rows + [self.chat_view(cid, m=m, summ=summ, settings=settings) for cid, m, summ in subs], more

    def _head(self, acct, settings):
        """chat_head 挑中的：(顶层对话 [t…], 它们的摘要, 分页计数, 直接聊的子对话 [(编号, 记录, 摘要)…])。只挑不生成行。"""
        with perf.part("chats.tops"):         # 对话列表这一块再细分（#796）：列出顶层对话、挑常驻的、生成行、子对话
            tops = self._tops(share.chat_filter(self, acct), settings)
            joined = self._joined(acct)
            listed = [t for t in tops if (self._listed(t) or t[1] in joined) and not self._blank_app(t)]
            live = [t for t in listed if not self._archived(t)]
        keep = {t[1] for t in live[:CHAT_PAGE]}
        summaries = {}
        with perf.part("chats.hot"):
            keep.update(t[1] for t in tops if t[1] not in keep and self._hot(t, summaries))
        byid = {t[1]: t for t in tops}
        for cid in list(keep):
            seen = set()
            while cid in byid and cid not in seen:
                seen.add(cid)
                keep.add(cid)
                cid = self._parent(byid[cid])
        more = {"older": sum(1 for t in live[CHAT_PAGE:] if t[1] not in keep),
                "archived": sum(1 for t in listed if self._archived(t) and t[1] not in keep),
                "next": _cursor(live[CHAT_PAGE - 1]) if len(live) > CHAT_PAGE else None}
        with perf.part("chats.subs"):
            subs = self._direct_subs(share.chat_filter(self, acct))
        return [t for t in tops if t[1] in keep], summaries, more, subs

    def _direct_subs(self, ok):
        """群成员的子对话里直接聊的那一轮（#417）：在干活、等批准、答完没看的也带在整体状态里，任务面板和角标算它。
        子对话不进「对话」列表（网页按 mention_of 认）。"""
        out = []
        for cid, m in self.chats().items():
            if not m.get("mention_of") or m.get("archived") or not ok(cid, m.get("agent")):
                continue
            summ = board_mod.summary(self.channel.logs, cid)
            if board_mod.board_kind(self.channel.logs, cid, m, summ) == "direct" and (m.get("busy") or m.get("limit") or self._stall(cid) or board_mod.attention(m, summ)):
                out.append((cid, m, summ))
        return out

    def chat_head_diff(self, have, acct=None):
        """网页手上这台电脑的对话行（have：编号）和现在整体状态里该带的差多少（#789）：要补上的行 enter、要拿掉的编号 leave、
        分页计数 more。标完成、置顶、删除之后网页据此就地改列表，不用整份重取；只给缺的生成行。"""
        have = {x for x in have if isinstance(x, str)}
        settings = self.ViewSettings()
        picked, summaries, more, subs = self._head(acct, settings)
        now = {t[1] for t in picked} | {cid for cid, _, _ in subs}
        enter = [self._row(t, settings, summaries.get(t[1])) for t in picked if t[1] not in have]
        enter += [self.chat_view(cid, m=m, summ=summ, settings=settings) for cid, m, summ in subs if cid not in have]
        return {"enter": share.mark_people(self, enter, acct), "leave": sorted(have - now), "more": more}

    def _last_msg(self, cid, m, summ):
        """个人空间的群最后一条消息（#1144）：{agent, name, text}，网页写成「名字: 内容」；agent、name 都空是自己说的。"""
        say = (summ or {}).get("last_say")
        if not say:
            return None
        aid, name = say.get("agent") or "", say.get("name") or ""
        if say.get("host"):
            aid = m.get("agent") or ""
        elif say.get("sub") or say.get("chat"):
            src = self.chats_view().get(say.get("sub") or say["chat"]) or {}
            aid, name = src.get("agent") or "", "" if src.get("agent") else "其他对话"
        elif say.get("person") == people.creator(self, cid):
            name = ""
        a = agents.get(aid) if aid else None
        return {"agent": aid, "name": a["name"] if a else name, "text": say["text"]}

    def _space_fields(self, cid, m, summ):
        return {"space_chat": True, "space_icon": m.get("space_icon"), "free_talk": bool(m.get("free_talk")),
                **({"last_msg": self._last_msg(cid, m, summ)} if space_group(m) else {}),
                "space_started": bool((summ or {}).get("ever_direct") or m.get("members") or m.get("space_icon") is not None)}

    def inbox_rows(self, acct=None):
        """只列本人在个人空间发起的聊天。空的单聊尚未发言，不占消息列表。"""
        rows = []
        owners = share.owner_map(self)
        for cid, m in self.chats().items():
            if not m.get("space_chat") or not m.get("agent") or owners.get(cid) != acct:
                continue
            if not board_mod.top_level(m, cid) or any(m.get(k) for k in
                    ("archived", "company", "staff", "schedule", "pocket", "app", "temp")):   # company / staff：一人公司（已下线）留下的对话
                continue
            summ = board_mod.summary(self.channel.logs, cid) or {}
            row = self._space_fields(cid, m, summ)
            if not row["space_started"]:
                continue
            row.update({k: m.get(k) for k in ("title", "agent", "busy", "pin", "last_active", "brief", "created")})
            row.update(id=cid, members=[a for a in m.get("members") or [] if a != m.get("agent")],
                       unread=board_mod.unread(m, summ), attention=board_mod.attention(m, summ),
                       # 定时任务那一轮交给员工的提示不是你说的话，列表预览不显示它（#1076）
                       ask="" if summ.get("sched_last") else board_mod.ask_preview(summ.get("last_user")))
            rows.append(row)
        return {"rows": share.mark_people(self, rows, acct), "inbox": True, "space_chat": True}

    def chat_page(self, acct=None, before=None, archived=False, q="", groups=False, app="", web=False, status=False, tag=""):
        if app and status:
            return self.app_status(acct, app)
        out = self._tag_page(acct, tag, q) if tag else self._chat_page(acct, before, archived, q, groups, app, web)
        share.mark_people(self, out.get("rows") or [], acct)    # 多人群聊（#419）：按这个人自己看到哪算
        return out

    def _app_owned(self, m, aid=None):
        """应用开的对话：aid 给了就只认这个应用。"""
        a = ((m.get("temp") or {}).get("app") or m.get("app") or {}).get("id")
        return bool(a) and (aid is None or a == aid)

    def app_status(self, acct, app):
        """应用的「历史」按钮上的状态（#863）：几个在干活（后台任务对话也算）、几个有新回答没看。"""
        aid = _app_of({"id": app, "name": app})
        aid = aid and aid["id"]
        ok = share.chat_filter(self, acct)
        busy = unread = 0
        for cid, m in self.chats().items():
            if not aid or not self._app_owned(m, aid) or m.get("mention_of") or m.get("side_of") or m.get("archived") \
                    or m.get("app_hidden") or not ok(cid, m.get("agent")):
                continue
            if m.get("busy"):
                busy += 1
            elif not m.get("bg_task") and board_mod.attention(m, board_mod.summary(self.channel.logs, cid)) in ("done", "err"):
                unread += 1                   # 后台任务对话的结果在应用里看，不算没看
        return {"busy": busy, "unread": unread}

    def _chat_page(self, acct=None, before=None, archived=False, q="", groups=False, app="", web=False):
        """/api/chats：「对话」列表里 before 之后（更早）的一页、已归档的一页、按标题和摘要搜；全部群聊；
        app：这个应用开过的对话（临时对话和 Agent 的都算，#616 应用里的「历史」）。{rows, next}，next 是下一页从哪开始。
        app 的第一页：置顶的全部 + 最近一页 + 已完成一页，next / next_done 分别翻（#863）；before 翻没完成的，archived 翻已完成的。
        app + web：应用里的「网页」一组，网页里的对话（不是应用开的，和 Agent 的也算），没完成的、最近的在前（#863）。"""
        ok = share.chat_filter(self, acct)
        tops = self._tops(ok)
        at = _uncursor(before) if before else None
        page = lambda sel: ([self._row(t) for t in sel[:CHAT_PAGE]], _cursor(sel[CHAT_PAGE - 1]) if len(sel) > CHAT_PAGE else None)
        after = lambda ts: [t for t in ts if at is None or (t[0], t[1]) < at]
        if app and web:
            sel = after([t for t in tops if t[2] is not None and not self._app_owned(t[2]) and not self._archived(t)
                         and not self._blank_app(t)])
            rows, nxt = page(sel)
            return {"rows": rows, "next": nxt}
        if app:
            aid = _app_of({"id": app, "name": app})
            aid = aid and aid["id"]
            # 已完成的也给（应用的历史里收在底部一组），应用里点了「不显示」的不给（app_hidden，网页里照常在，#720）
            mine = [t for t in tops if aid and t[2] is not None and ((t[2].get("temp") or {}).get("app") or t[2].get("app") or {}).get("id") == aid
                    and not t[2].get("mention_of") and not t[2].get("side_of") and not t[2].get("app_hidden") and not self._blank_app(t)]
            live = [t for t in mine if not self._archived(t)]
            rest = after([t for t in live if t[2].get("pin") is None])
            done = after([t for t in mine if self._archived(t)])
            if archived:
                rows, nxt = page(done)
                return {"rows": rows, "next": nxt}
            if before:
                rows, nxt = page(rest)
                return {"rows": rows, "next": nxt}
            pins = sorted((t for t in live if t[2].get("pin") is not None), key=lambda t: t[2]["pin"])
            r1, nxt = page(rest)
            r2, nxt_done = page(done)
            return {"rows": [self._row(t) for t in pins] + r1 + r2, "next": nxt, "next_done": nxt_done}
        if groups:                            # 定时任务里选「发到群聊」
            return {"rows": [self._row(t) for t in tops if t[2] is not None and t[2].get("agent") and t[2].get("members")
                             and not self._archived(t)], "next": None}
        joined = self._joined(acct)
        tops = [t for t in tops if (self._listed(t) or t[1] in joined) and not self._blank_app(t)]
        if q:
            words = q.lower().split()
            hit = [t for t in tops if all(w in self._text(t) for w in words)]
            # 只在搜索时补成员子会话，不混进分页和任务计数。沿用对话可见范围。
            chats, settings = self.chats(), self.ViewSettings()
            for cid, m in chats.items():
                aid, of = m.get("agent"), m.get("mention_of")
                if not of or not aid or m.get("side_at") or not ok(cid, aid) or board_mod.retired(chats.get(of) or {}):   # 一人公司（已下线）留下的大群里的不补
                    continue
                info = settings.agent(aid) or {}
                fields = [m.get("title"), m.get("brief"), (chats.get(of) or {}).get("title"), info.get("name"),
                          board_mod.summary(self.channel.logs, cid).get("last_user")]
                haystack = " ".join(filter(None, fields)).lower()
                if all(w in haystack for w in words):
                    hit.append((m.get("last_active") or "", cid, m, None))
            hit.sort(key=lambda t: (t[0], t[1]), reverse=True)
            return {"rows": [self._row(t) for t in hit[:CHAT_PAGE]], "next": None}
        sel = [t for t in tops if self._archived(t) == bool(archived) and (at is None or (t[0], t[1]) < at)]
        return {"rows": [self._row(t) for t in sel[:CHAT_PAGE]], "next": _cursor(sel[CHAT_PAGE - 1]) if len(sel) > CHAT_PAGE else None}

    def _text(self, t):
        if t[2] is None:
            return (t[3].get("title") or "").lower()
        m = t[2]
        return " ".join([m.get("title") or self._fork_title(t[1], m) or "新对话", m.get("brief") or ""]).lower()

    TAG_PAGE = 200

    def _tag_page(self, acct, tag, q=""):
        """/api/chats?tag=：打了这个标签的对话（和 Agent 的也算，同一类事常跨几个 Agent），没完成的在前、已完成的在后，各按最近排；
        tag=* 是「未分类」，只看「对话」列表里的（和 Agent 的已经按 Agent 分了）。q 给了就只在里面搜（#880）。"""
        ok = share.chat_filter(self, acct)
        joined = self._joined(acct)
        rows = [t for t in self._tops(ok) if not self._blank_app(t)]
        mark = lambda t: t[2] if t[2] is not None else t[3]
        if tag == tags_mod.NONE:
            sel = [t for t in rows if (self._listed(t) or t[1] in joined) and not mark(t).get("tags")]
        else:
            tag = tags_mod.clean(tag)
            sel = [t for t in rows if tag and tag in (mark(t).get("tags") or [])]
        if q:
            words = q.lower().split()
            sel = [t for t in sel if all(w in self._text(t) for w in words)]
        live = [t for t in sel if not self._archived(t)][:self.TAG_PAGE]
        done = [t for t in sel if self._archived(t)][:self.TAG_PAGE]
        return {"rows": [self._row(t) for t in live + done], "next": None}

    def tag_counts(self, acct=None):
        """设置里的标签列表（#880）：这台电脑的标签和各有几个对话（已完成的也算）。"""
        ok = share.chat_filter(self, acct)
        n = tags_mod.counts([(t[1], t[2] if t[2] is not None else t[3]) for t in self._tops(ok)])
        names = tags_mod.vocab()
        names += [k for k in n if k not in names]
        return {"tags": [{"name": k, "count": n.get(k, 0)} for k in names], "auto": tags_mod.auto_on()}

    # ----- 列表里的标记：重命名、置顶、星标、已完成、图标、颜色、从列表里去掉 -----

    def mark_chat(self, cid, changes):
        changes = {k: v for k, v in (changes or {}).items() if k in MARKS}
        if "icon" in changes and changes["icon"] not in ICONS + [None]:
            raise Problem("没有这个图标。")
        if "color" in changes and changes["color"] not in COLORS + [None]:
            raise Problem("没有这个颜色。")
        if "title" in changes:
            changes["title"] = " ".join((changes["title"] or "").split())[:60] or None
            changes["title_set"] = bool(changes["title"])      # 手动改过名，不再自动起标题（#67）
            changes["title_auto"] = None
        if "tags" in changes:                 # 标签（#880）：手动改过的不再自动打；用了新名字记进这台电脑的标签列表
            changes["tags"] = tags_mod.clean_list(changes["tags"]) or None
            changes["tags_set"], changes["tags_auto"] = True, None
            tags_mod.remember(changes["tags"] or [])
        if "star" in changes:                 # 老网页还会发星标：就是置顶（#347）
            star = changes.pop("star")
            changes.setdefault("pin", True if star else None)
        if changes.get("pin") is True:
            changes["pin"] = -time.time()         # 新置顶的排在最上面
            changes["pinned_at"] = time.time()    # 置顶的先后：应用的标签栏按它排，后置顶的在后面（#863）
        elif "pin" in changes and changes["pin"] is None:
            changes["pinned_at"] = None
        if "archived" in changes:
            changes["archived_at"] = time.time() if changes["archived"] else None
        if cid.startswith("x:"):
            marks = registry.read_state(self.home).get("marks") or {}
            was = bool(marks.get(cid, {}).get("archived"))
            m = {**marks.get(cid, {}), **changes}
            marks[cid] = {k: v for k, v in m.items() if v not in (None, False, "")}
            registry.write_state(self.home, marks=marks)
            if "archived" in changes and bool(changes["archived"]) != was:
                self._done_mark(cid, bool(changes["archived"]), changes.get("archived_at"))
            return {}
        if "hidden" in changes:
            raise Problem("网页里的对话直接删除。")
        chats = self.chats()
        if cid not in chats:
            raise Problem("找不到这个对话。")
        was, tasks = bool(chats[cid].get("archived")), []
        for k, v in changes.items():
            if v in (None, False, ""):
                chats[cid].pop(k, None)
            else:
                chats[cid][k] = v
        if "archived" in changes:             # 群聊标为已完成：成员在里面的子对话跟着走（#409）
            for m in chats.values():
                if m.get("mention_of") == cid:
                    for k in ("archived", "archived_at"):
                        if changes[k] in (None, False, ""):
                            m.pop(k, None)
                        else:
                            m[k] = changes[k]
            chats[cid].pop("archived_with", None)
            if bool(changes["archived"]) != was:
                tasks = self._mark_tasks(chats, cid, changes["archived_at"])
        self.store.write(chats)
        # 保存之后再取快照，完成记录和响应复用同一份最新的对话。
        with registry.snapshot():
            row = self.chat_view(cid)
            if "archived" in changes and bool(changes["archived"]) != was:
                self._done_mark(cid, bool(changes["archived"]), changes.get("archived_at"), row)
                for c in tasks:
                    self._done_mark(c, bool(changes["archived"]), changes.get("archived_at"))
            return row

    def _mark_tasks(self, chats, cid, at):
        """主对话标为已完成：它派出去、已经停下来的任务一起标（#1167）；在干活的、在等批准或额度的、置顶的不动。
        取消完成：那次一起标的一起取消。返回改了哪些对话。at：标的时间，取消时是 None。"""
        if not at:
            out = [c for c, m in chats.items() if m.get("archived") and m.get("archived_with") == cid]
            for c in out:
                for k in ("archived", "archived_at", "archived_with"):
                    chats[c].pop(k, None)
            return out
        running = {r["chat"] for r in self.job_runs.values() if not r.get("state")}
        out, todo = [], [cid]
        while todo:
            of = todo.pop()
            for c, m in chats.items():
                if m.get("dispatched_from") != of or m.get("archived") or m.get("pin") is not None or m.get("account") != chats[cid].get("account"):
                    continue
                if m.get("busy") or m.get("limit") or c in running or self.channel.bg_of.get(c) or self.mentions.crew(c, m) \
                        or board_mod.summary(self.channel.logs, c).get("pending"):
                    continue
                m.update(archived=True, archived_at=at, archived_with=cid)
                out.append(c)
                todo.append(c)
        return out

    def set_chapter(self, cid, key, name):
        """章节（#25）：key 是消息的「类型:时间」，name 为空就取消。"""
        if not isinstance(key, str) or not re.fullmatch(r"(user|answer|note|mention):[\d.]+", key):
            raise Problem("找不到这条消息。")
        name = " ".join((name or "").split())[:40]
        if cid.startswith("x:"):
            marks = registry.read_state(self.home).get("marks") or {}
            ch = dict((marks.get(cid) or {}).get("chapters") or {})
        else:
            chats = self.chats()
            if cid not in chats:
                raise Problem("找不到这个对话。")
            ch = dict(chats[cid].get("chapters") or {})
        if name:
            ch[key] = name
        else:
            ch.pop(key, None)
        if cid.startswith("x:"):
            marks.setdefault(cid, {})["chapters"] = ch
            registry.write_state(self.home, marks=marks)
        else:
            chats[cid]["chapters"] = ch
            self.store.write(chats)
        return {"chapters": ch}

    # ----- 文档预览和编辑（#34） -----

    def doc_versions(self, cid, path, outside=False):
        """对话里这个文件的各版本：Agent 发的、用户上传的、用户在预览里改的。不在记录里的文件不给看。
        outside：回答里写到的工作目录外的文件也给看（ws_outside，#1084），这一版带 ro（只能看）。"""
        if cid == devices.FS_CHAT:            # 设备管理里打开的：只有现在这一版（#100）
            if not devices.allowed_file(path):
                raise Problem("找不到这个文件。")
            return [{"by": "me", "at": os.path.getmtime(path), "snap": None}]
        out = []
        for r in self.channel.logs.read(cid):
            if r.get("type") in ("file", "edit", "ver") and r.get("path") == path:     # ver：助手直接改了没重新发（#511）
                out.append({"by": "me" if r["type"] == "edit" else "agent", "at": r.get("at"), "snap": r.get("snap"),
                            "via": "edit" if r["type"] == "ver" else r.get("via"), "mtime": r.get("mtime")})
            elif r.get("type") == "user":
                out += [{"by": "me", "at": r.get("at"), "snap": f["path"]} for f in r.get("files") or [] if f.get("path") == path]
        if self.ws_in(cid, path) and os.path.isfile(path):     # 工作区里的文件（#206）：现在这一版就是最新的
            if not out or out[-1].get("snap") and out[-1].get("mtime") != os.path.getmtime(path):
                out.append({"by": "me", "at": os.path.getmtime(path), "snap": None})
        elif not out and outside and os.path.isfile(path) and self.ws_outside(cid, path):
            out.append({"by": "me", "at": os.path.getmtime(path), "snap": None, "ro": True})
        if not out:
            raise Problem("找不到这个文件。")
        return out

    def doc_view(self, cid, path, v=None, outside=False):
        self._doc_scan(cid)                   # 在 Word 里存过盘的先记一版，版本列表里马上看得到
        vs = self.doc_versions(cid, path, outside)
        src = path
        if v not in (None, "") and int(v) < len(vs) - 1:      # 旧版本看副本；最新的看原文件
            src = vs[int(v)].get("snap")
            if not src or not os.path.isfile(src):
                raise Problem("这一版没有留底。")
        try:
            out = docs.view(src, os.path.dirname(path))
        except docs.Problem as e:
            raise Problem(str(e))
        out.update(name=os.path.basename(path), path=path, file=src, versions=[{"by": x["by"], "at": x["at"], "via": x.get("via")} for x in vs],
                   v=len(vs) - 1 if src == path else int(v), latest=src == path)
        if vs[-1].get("ro"):
            out["editable"] = False
        return out

    def doc_reveal(self, cid, path, outside=False):
        """在访达里选中对话里的这个文件（#392）：能打开预览的就能显示，不限工作目录。回答里写到的文件夹也行（#1084）。"""
        if not (outside and self.ws_outside(cid, path)):
            self.doc_versions(cid, path)
        if not os.path.exists(path):
            raise Problem("找不到这个文件了。")
        subprocess.run(["open", "-R", path], capture_output=True)

    def doc_open(self, cid, path):
        """用默认的程序打开对话里的这个文件（#511，Word 文档改原文件，不用下载一份）。记下打开时的修改时间，
        之后存过盘就记一版「你在 Word 里改的」，下一次发消息时告诉助手（_doc_scan）。"""
        self.doc_versions(cid, path)
        if not os.path.isfile(path):
            raise Problem("找不到这个文件了。")
        subprocess.run(["open", path], capture_output=True)
        chats = self.chats()
        if cid in chats:
            opened = dict(chats[cid].get("doc_opened") or {})
            opened.setdefault(path, os.path.getmtime(path))
            chats[cid]["doc_opened"] = opened
            self.store.write(chats)

    def _doc_ver(self, cid, path, rec):
        """给对话里的文档记一版（留底）。内容和上一版留的底一样就不记（比如助手刚发过这份）。"""
        import filecmp
        last = next((v for v in reversed(self.doc_versions(cid, path)) if v.get("snap")), None)
        try:
            if last and os.path.isfile(last["snap"]) and filecmp.cmp(last["snap"], path, shallow=False):
                return False
            mtime = os.path.getmtime(path)
        except OSError:
            return False
        snap = docs.snapshot(self.channel.logs.folder, cid, path)
        rec = dict(rec, path=path, name=os.path.basename(path), mtime=mtime, **({"snap": snap} if snap else {}))
        diff = docs.change_summary(last["snap"], snap) if last and snap else None    # 比上一版改了什么（#513）
        if diff is not None:
            rec["diff"] = diff
        self.channel._emit(cid, self.channel.logs.append(cid, rec))
        return True

    def _doc_scan(self, cid):
        """用 Word 打开过的文档存过盘：记一版「你在 Word 里改的」，下一次发消息时告诉助手。"""
        if cid == devices.FS_CHAT:
            return
        opened = dict((self.chats().get(cid) or {}).get("doc_opened") or {})
        if not opened:
            return
        hits = []
        for p, t in list(opened.items()):
            try:
                now = os.path.getmtime(p)
            except OSError:
                opened.pop(p)
                continue
            if now != t:
                opened[p] = now
                try:
                    if self._doc_ver(cid, p, {"type": "edit", "id": "edit-" + uuid.uuid4().hex[:10], "via": "word"}):
                        hits.append(p)
                except Problem:
                    opened.pop(p)
        chats = self.chats()
        if cid in chats:
            if opened:
                chats[cid]["doc_opened"] = opened
            else:
                chats[cid].pop("doc_opened", None)
            if hits:
                chats[cid]["doc_edits"] = sorted(set(chats[cid].get("doc_edits") or []) | set(hits))
            self.store.write(chats)

    def _doc_agent_vers(self, cid):
        """助手这一轮直接改了对话里出现过的文档（没重新发）：记一版「Agent 改的」；用 Word 打开过的从新的修改时间重记，
        免得算成用户改的。"""
        rows = self.channel.logs.read(cid)
        last = rows[-1] if rows and rows[-1].get("type") == "answer" else {}
        mine = {os.path.realpath(f.get("path") if isinstance(f, dict) else f) for f in last.get("changed") or []}
        if not mine:
            return
        clash = [p for p in self._doc_in_word(cid) if os.path.realpath(p) in mine]
        if clash:                             # 改了用户正在 Word 里开着的文档：提醒用户保存前先处理（#515），记在打开它的那个对话里
            names = "、".join(f"「{os.path.basename(p)}」" for p in clash)
            chats = self.chats()
            at = next((c for c in self._doc_scope(cid) if set(clash) & set(chats[c].get("doc_opened") or {})), cid)
            self.channel._emit(at, self.channel.logs.append(at, {"type": "note", "text":
                f"Agent 刚改了{names}，它还在 Word 里开着。在 Word 里直接保存会盖掉 Agent 的改动："
                "要保留 Agent 改的，先关掉不保存，再重新打开接着改；要保留你在 Word 里改的，就照常保存。"}))
        docs_in = {}
        for r in rows:
            for p in [r.get("path")] if r.get("type") in ("file", "edit", "ver") else \
                     [f.get("path") for f in r.get("files") or []] if r.get("type") == "user" else []:
                if p and os.path.realpath(p) in mine:
                    docs_in.setdefault(os.path.realpath(p), p)
        for p in docs_in.values():
            if os.path.isfile(p):
                try:
                    self._doc_ver(cid, p, {"type": "ver", "by": "agent"})
                except Problem:
                    pass
        chats = self.chats()
        hit = False
        for c in self._doc_scope(cid):        # 外层对话里用 Word 打开的也从新的修改时间重记
            opened = chats[c].get("doc_opened") or {}
            for p in opened:
                if os.path.realpath(p) in mine and os.path.exists(p):
                    opened[p], hit = os.path.getmtime(p), True
        if hit:
            self.store.write(chats)

    def doc_save(self, cid, path, text, mtime):
        self.doc_versions(cid, path)
        if not isinstance(text, str):
            raise Problem("内容不对。")
        try:
            saved = docs.save(path, text, mtime)
        except docs.Problem as e:
            raise Problem(str(e))
        self.channel.user_saved[(cid, os.path.realpath(path))] = saved
        if cid == devices.FS_CHAT:
            return self.doc_view(cid, path)
        rec = {"type": "edit", "id": "edit-" + uuid.uuid4().hex[:10], "path": path, "name": os.path.basename(path)}
        log_ = self.channel.logs.read(cid)
        last = log_[-1] if log_ else None
        if last and last.get("type") == "edit" and last.get("path") == path and last.get("id"):
            rec["id"] = last["id"]            # 连着几次保存（工作区里自动保存）算一次，不在对话里刷屏
            old = last.get("snap")
            if old and os.path.isfile(old) and os.path.dirname(old) == docs.snap_dir(self.channel.logs.folder, cid):
                try:
                    os.remove(old)
                except OSError:
                    pass
        snap = docs.snapshot(self.channel.logs.folder, cid, path)
        if snap:
            rec["snap"] = snap
        self.channel._emit(cid, self.channel.logs.append(cid, rec))
        chats = self.chats()
        if cid in chats:                       # 下一次发消息时告诉助手
            chats[cid]["doc_edits"] = sorted(set(chats[cid].get("doc_edits") or []) | {path})
            self.store.write(chats)
        return self.doc_view(cid, path)

    def _doc_edits(self, cid):
        self._doc_scan(cid)
        chats = self.chats()
        paths = (chats.get(cid) or {}).pop("doc_edits", None)
        if paths:
            self.store.write(chats)
        # 写「用户」不写「我」：群聊里这句排在其他 Agent 的回答后面，写「我」会被当成那个 Agent 改的（#598）
        return ("（用户自己改过这些文件，以现在的内容为准：" + "、".join(paths) + "。要再改它们就在现在的文件上改；"
                "用脚本、模板重新生成会盖掉用户的修改，确实要重新生成，先把用户改的地方合进去）\n\n" if paths else "") + \
            self.doc_word_note(cid)

    def _doc_scope(self, cid):
        """这个对话和它的外层（群成员的子对话、侧边对话）：文档在外层打开，成员在自己的子对话里干活（#515）。"""
        chats, out = self.chats(), []
        while cid and cid in chats and cid not in out:
            out.append(cid)
            cid = chats[cid].get("mention_of") or chats[cid].get("side_of")
        return out

    def _doc_in_word(self, cid):
        """用 Word 打开过、现在还开着的文档（#515），连外层对话里打开的。"""
        chats = self.chats()
        return list(dict.fromkeys(p for c in self._doc_scope(cid) for p in (chats[c].get("doc_opened") or {}) if docs.office_open(p)))

    def doc_word_note(self, cid):
        """还在 Word 里开着的文档：每次交给 Agent 时带上，让它先别改。"""
        busy = self._doc_in_word(cid)
        return ("（我正在 Word 里编辑这些文件，先别改它们，不然我在 Word 里保存时会盖掉你的改动。要改就先告诉我改哪里，"
                "或者另存一份再改：" + "、".join(busy) + "）\n\n") if busy else ""

    # ----- 飞书、微信、终端里的对话 -----

    def external_chats(self, aid=None, terminal=False, *, settings=None):
        """各 Agent 在飞书、微信里的对话（terminal=True 时加上终端、桌面端里开的）。网页里接着聊过的不重复列。"""
        mine = set()                          # 网页对话自己的会话（接着别处聊出来的分支有新编号，原来那个照常列出）
        for c in self.chats().values():
            mine |= {c.get("session_id"), c.get("codex_session_id")} | set(c.get("left_sids") or [])   # 退回丢下的也不列（#434）
        rows = []
        for a_id, a in agents.all_agents().items():
            if aid and a_id != aid:
                continue
            a = dict(a, id=a_id)
            base, cwd = a.get("base") or "claude", agents.cwd(a)
            key = registry.sid_key(base)
            for where, k, c in (settings.channel_chats(cwd) if settings else registry.all_chats(cwd)):
                sid = c.get(key)
                if not sid or sid in mine:
                    continue
                mine.add(sid)
                kind = "群「%s」" % c["name"] if c.get("name") else "群聊" if c.get("type") == "group" else "私聊"
                from . import history
                try:
                    t = c.get("title") or history.title(base, sid, cwd) or f"{where}{kind}"
                except Exception:                 # 对话记录读不了不影响列表
                    t = f"{where}{kind}"
                rows.append({"id": "x:" + sid, "sid": sid, "agent": a_id, "agent_name": a["name"], "source": where,
                             "title": t, "last_active": c.get("last_active"),
                             "busy": bool(c.get("busy")), "base": base, "external": True, "dir": a.get("dir")})
            if terminal and base == "claude":
                sessions = _terminal_sessions(cwd)
                start, shown = len(rows), 0
                for x in sessions:
                    if x.session_id in mine:
                        continue
                    mine.add(x.session_id)
                    shown += 1
                    title = " ".join((x.custom_title or x.summary or x.first_prompt or "终端里的对话").split())[:30]
                    rows.append({"id": "x:" + x.session_id, "sid": x.session_id, "agent": a_id, "agent_name": a["name"],
                                 "source": "终端", "title": title, "base": base, "external": True, "busy": False,
                                 "last_active": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(x.last_modified / 1000)),
                                 "dir": a.get("dir"), "_extra": shown > 15})
                self._forks(a_id, cwd, rows)
                # 只列最近 15 个，再加上它们是从哪个分出来的（整棵树）
                byid = {r["id"]: r for r in rows[start:]}
                keep = {r["id"] for r in rows[start:] if not r["_extra"]}
                for cid in list(keep):
                    seen = set()
                    while cid in byid and cid not in seen:
                        seen.add(cid)
                        keep.add(cid)
                        cid = byid[cid].get("parent")
                rows[start:] = [r for r in rows[start:] if r["id"] in keep]
                for r in rows[start:]:
                    r.pop("_extra", None)
        marks = registry.read_state(self.home).get("marks") or {}
        out = []
        seen = getattr(self, "_ext_seen", None)
        if seen is None:
            seen = self._ext_seen = {}
        now = time.time()
        for r in rows:
            mk = marks.get(r["id"]) or {}
            if mk.get("hidden"):
                continue
            r.update({k: v for k, v in mk.items() if k not in ("hidden", "chapters")})
            seen[r["id"]] = (now, dict(r))
            if mk.get("archived"):
                r["delete_at"] = delete_at({**mk, "last_active": r.get("last_active")}, archive_days())
            out.append(r)
        return out

    def _forks(self, aid, cwd, rows):
        """终端里分叉出来的对话挂到原来那个下面（原来那个可能是网页对话）。"""
        from . import history
        ids = {r["sid"]: r["id"] for r in rows if r.get("agent") == aid}
        for cid, c in self.chats_view().items():
            if c.get("agent") == aid and c.get("session_id") and board_mod.top_level(c, cid):
                ids.setdefault(c["session_id"], cid)
        try:
            parents = history.fork_parents(list(ids), cwd)
        except Exception:
            log.exception("认分叉出错")
            return
        for r in rows:
            p = parents.get(r.get("sid")) if r.get("agent") == aid else None
            if p and p in ids and ids[p] != r["id"]:
                r["parent"] = ids[p]

    def _external(self, cid):
        sid = cid[2:]
        hit = getattr(self, "_ext_seen", {}).get(cid)      # 列表里刚列过的直接用，不再把所有 Agent 的对话列一遍（#32）
        if hit and time.time() - hit[0] < 120:
            return dict(hit[1])
        for r in self.external_chats(terminal=True):
            if r["sid"] == sid:
                return r
        r = self._old_terminal(sid)
        if r:
            self.__dict__.setdefault("_ext_seen", {})[cid] = (time.time(), dict(r))
            return r
        raise Problem("找不到这个对话。")

    def _old_terminal(self, sid):
        """列表只列最近 15 个终端对话，更早的用链接打开时到各 Agent 的会话记录里找（#367）。"""
        if not re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", sid or ""):
            return None
        if any(sid in (c.get("session_id"), c.get("codex_session_id")) for c in self.chats().values()):
            return None                       # 网页里接着聊过的，列表里列的是那个网页对话
        mk = (registry.read_state(self.home).get("marks") or {}).get("x:" + sid) or {}
        if mk.get("hidden"):
            return None
        from claude_agent_sdk import get_session_info
        for a_id, a in agents.all_agents().items():
            if (a.get("base") or "claude") != "claude":
                continue
            try:
                x = get_session_info(sid, directory=agents.cwd(dict(a, id=a_id)))
            except Exception:
                x = None
            if not x:
                continue
            title = " ".join((x.custom_title or x.summary or x.first_prompt or "终端里的对话").split())[:30]
            r = {"id": "x:" + sid, "sid": sid, "agent": a_id, "agent_name": a["name"], "source": "终端",
                 "title": title, "base": "claude", "external": True, "busy": False,
                 "last_active": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(x.last_modified / 1000)),
                 "dir": a.get("dir")}
            r.update({k: v for k, v in mk.items() if k not in ("hidden", "chapters")})
            return r
        return None

    def external_detail(self, cid):
        from . import history
        r = self._external(cid)
        a = agents.get(r["agent"])
        ch = ((registry.read_state(self.home).get("marks") or {}).get(cid) or {}).get("chapters") or {}
        term = r["source"] == "终端" and r["base"] == "claude"
        return dict(r, log=history.read(r["base"], r["sid"], agents.cwd(a)), progress=None, readonly=True,
                    model=None, effort=None, temp=False, chapters=ch, linkable=term,
                    open_elsewhere=history.open_elsewhere(r["sid"]) if term else None,
                    sig=history.sig(r["base"], r["sid"], agents.cwd(a)))

    def chat_sig(self, cid):
        """网页停在终端、桌面端的对话上时隔几秒问一次：记录变了就重新取，桌面端开没开着也跟着变。"""
        from . import history
        if cid.startswith("x:"):
            r = self._external(cid)
            a = agents.get(r["agent"])
            sid, base = r["sid"], r["base"]
        else:
            m = self.meta(cid)
            if m.get("away") and not m.get("origin"):     # 转到微信、飞书接着聊过（#212）
                a = agents.get(m["agent"]) if m.get("agent") else None
                base = self._effective(m)["base"]
                sid = m.get(registry.sid_key(base))
                return {"sig": history.sig(base, sid, agents.cwd(a) if a else None) if sid else None, "open_elsewhere": None}
            if not self._linked(m):
                return {"sig": None, "ctx": m.get("ctx")}   # ctx：别的电脑上的群聊来取成员的占用（#964）
            a = agents.get(m["agent"]) if m.get("agent") else None
            sid, base = m["origin"], self._effective(m)["base"]
        return {"sig": history.sig(base, sid, agents.cwd(a) if a else None),
                "open_elsewhere": history.open_elsewhere(sid) if base == "claude" else None}

    def continue_chat(self, cid, text, files):
        """在网页里接着别处的对话聊：另开一个网页对话。终端、桌面端里的接着原来的会话聊，内容回得去；
        飞书、微信里的从那个对话分支出来，原来那边不受影响。"""
        check_message(self, text, files)
        r = self._external(cid)
        if r["source"] == "终端" and r["base"] == "claude":     # 终端、桌面端里的：接着原来的会话聊（#94）
            new = self.call(self.new_chat, agent=r["agent"], link=r["sid"], title=r["title"], source=r["source"])
        else:                                 # 飞书、微信那边的进程一直连着会话，两边一起写会乱：分支
            new = self.call(self.new_chat, agent=r["agent"], fork_from=r["sid"], title=r["title"], source=r["source"])
        send(self, new, text, files)
        return {"id": new}

    @staticmethod
    def _locate(rows, index, at, kind):
        """网页说的第 index 条：带了 at 就按 at 找那条 kind 记录，下标只当参考（网页开久了下标可能和这边对不上，#288）。"""
        ok = isinstance(index, int) and 0 <= index < len(rows) and rows[index].get("type") == kind
        if not isinstance(at, (int, float)) or ok and abs((rows[index].get("at") or 0) - at) < 1e-3:
            return index
        hit = [i for i, r in enumerate(rows) if r.get("type") == kind and abs((r.get("at") or 0) - at) < 1e-3]
        return min(hit, key=lambda i: abs(i - index) if isinstance(index, int) else 0) if hit else index

    def fork_chat(self, cid, index, src="log", at=None, title=None, todo=False, mention=None):
        """从这个对话的第 index 条回答分出一个新对话：之前的内容带过去，之后两边各聊各的。
        mention：从临时 Agent、群成员的这份回答分（记录的 id）。
        todo：待办里回复、原对话已经往后聊了（#667），分出来的叫待办的标题、列表里标「待办」。
        src=earlier：从接着聊之前（终端、桌面端里）的回答分；终端、桌面端的对话（x:）直接按记录里的编号分。"""
        if mention:
            return self._fork_mention(cid, mention)
        if cid.startswith("x:") or src == "earlier":
            return self._fork_history(cid, index)
        m = self.meta(cid)
        rows = self.channel.logs.read(cid)
        index = self._locate(rows, index, at, "answer")
        if not isinstance(index, int) or not 0 <= index < len(rows) or rows[index].get("type") != "answer":
            raise Problem("找不到这条回答。")
        base = self._effective(m)["base"]
        # 定时任务另开会话答的（#632，run_chat）不是这个对话的会话，从它分就分它自己的会话
        last = max([i for i, r in enumerate(rows) if r.get("type") == "answer" and not r.get("run_chat")] or [-1])
        fork = rows[index].get("fork") or {}
        sid = m.get(registry.sid_key(base))
        busy = bool(m.get("busy"))
        if (base == "codex" and not fork.get("at") and not rows[index].get("run_chat")
                and (busy or index != last)):    # 以前的 Codex 回答没记轮次（#1018）：按内容在会话记录里找
            from . import history
            turn = history.codex_turn_of(sid, rows[index].get("text"))
            fork = {"sid": sid, "at": turn} if turn else fork
        # 执行中（#634）：只能按记下的位置分，不能「接到最新」，否则会带上正在做的这一轮
        if busy and not fork.get("at"):
            raise Problem("等它这一轮做完再分叉。")
        if index == last and sid and not busy:
            at = None if base == "codex" else fork.get("at")
        elif fork.get("at"):                  # Codex 的 at 是轮次编号，第一次开口时截到这一轮（codex.fork_thread）
            sid, at = fork.get("sid") or sid, fork["at"]
        else:
            raise Problem("这条回答之后的内容分不开，只能从最后一条回答分叉。")
        if not sid:
            raise Problem("这个对话还没开始，没法分叉。")
        extra = {}
        if todo:
            tt = " ".join(str(title or "").split())[:60]
            extra = {"todo_of": True, **({"title": tt, "title_set": True} if tt else {})}
        return {"id": self._fork_new(cid, m, rows, range(index + 1), rows[index], sid, at, extra)[0]}

    def _fork_new(self, cid, m, rows, keep, row, sid, at, extra):
        """建分叉出来的对话：keep 是带过去的记录（rows 的下标），row 是从哪条回答分的。
        返回 (新对话, {原来的临时 Agent、群成员的子会话: 新的})。"""
        t = m.get("temp")
        # 还没答完的 @ 不带：结果只会回到原对话，带过来就一直停在「正在处理」
        kept = [i for i in keep if rows[i].get("type") in FORK_COPY
                and not (rows[i]["type"] == "mention" and rows[i].get("state") == "queued")]
        # 标题留空：分出来以后的第一句话当标题
        new = self.new_chat(agent=m.get("agent"), temp=dict(t) if t else None, fork_from=sid, fork_at=at, parent=cid,
                            via="chats" if m.get("via_chats") else None)
        subs = {}
        chats = self.chats()
        if new in chats:
            chats[new].update(extra, fork_note=True, fork_upto=len(kept))
            if m.get("cwd"):                  # 在别的目录干活的：会话记录按目录存，换了目录接不上
                chats[new]["cwd"] = m["cwd"]
            chats[new]["fork_row"] = row.get("at")   # 原对话里从哪条回答分的：Codex 没有 fork_at，靠它在原回答下标出来
            if t and not t.get("dir"):        # 没选目录的临时对话：接着用原来那个临时目录（会话记录按目录存）
                chats[new]["temp"]["scratch"] = t.get("scratch") or cid
            subs = {**multichat.fork_subs(self, chats, new, rows, kept), **multichat.fork_members(self, chats, new, rows, kept)}
            self.store.write(chats)
            self._fork_group(cid, new)
        for i in kept:                        # 带着 fork：在新对话里也能从之前的回答再分
            self.channel.logs.append(new, multichat.moved(rows[i], subs))
        return new, subs

    def _fork_mention(self, cid, rid):
        """从临时 Agent、群成员的回答分叉（#855）：分出来还是这个对话（群还是群），内容截到这一问为止；
        主会话接到这一问之前它自己的最后一条回答，临时 Agent、群成员各接自己到这一问的会话。"""
        m = self.meta(cid)
        rows = self.channel.logs.read(cid)
        row = next((r for r in rows if r.get("type") == "mention" and r.get("id") == rid), None)
        if not row or row.get("state") != "done" or m.get("mention_of") or m.get("side_of"):
            raise Problem("找不到这条回答。")
        keep = multichat.round_rows(rows, row)
        if not keep:
            raise Problem("找不到这条回答对应的问题。")
        base = self._effective(m)["base"]
        main = [i for i, r in enumerate(rows) if r.get("type") == "answer" and not r.get("run_chat")]
        mine = [i for i in main if i in set(keep)]
        sid = at = None
        extra = {"fork_mention": True}
        f = next((rows[i]["fork"] for i in reversed(mine) if (rows[i].get("fork") or {}).get("at")), None)
        if f and base == "claude":
            sid, at = f.get("sid") or m.get(registry.sid_key(base)), f["at"]
        elif mine and base == "codex" and mine[-1] == main[-1] and not m.get("busy"):
            sid = m.get(registry.sid_key(base))
        elif mine and base == "codex":        # 截到这一问之前它自己的最后一条回答那一轮（#1018）
            from . import history
            r = rows[mine[-1]]
            f = r.get("fork") or {}
            cur = m.get(registry.sid_key(base))
            if not f.get("at") and not r.get("run_chat"):
                f = {"sid": cur, "at": history.codex_turn_of(cur, r.get("text"))}
            if f.get("at"):
                sid, at = f.get("sid") or cur, f["at"]
        if mine and not sid:                  # 会话截不到这里：把之前的问答写给它
            extra["fork_text"] = True
        new, subs = self._fork_new(cid, m, rows, keep, row, sid, at, extra)
        return {"id": new, "sub": subs.get(row.get("chat"))}

    def _fork_group(self, cid, new):
        """群聊分叉出来还是群聊（#855）：成员、群聊说明和各成员在这个群里的模型设置带过去。
        答过话的成员接着自己的会话（multichat.fork_members），没说过话的在新群里从头看。"""
        chats = self.chats()
        m, rec = chats[cid], chats[new]
        ms = [a for a in m.get("members") or [] if a != m.get("agent")]
        if not ms:
            return
        rec["members"] = ms
        for k in ("note", "note_at", "member_set", "kb_dirs"):
            if m.get(k):
                rec[k] = copy.deepcopy(m[k])
        self.store.write(chats)
        for aid in ms:
            old = self.chats().get(self.mentions._active(cid, aid)) or {}
            own = {k: old[k] for k in ("model", "effort") if old.get(k)}
            if own and agents.get(aid):
                sub = self.mentions._ensure(new, aid, self.chat_view(new).get("dir"), m.get("title") or "群聊")
                chats = self.chats()
                chats[sub].update(own)
                self.store.write(chats)

    def handoff_prep(self, cid, kind):
        """转到微信 / 飞书接着聊（#212）之前：找到 Agent 接的那个渠道，算出要接上的会话和位置。"""
        m = self.meta(cid)
        a = agents.get(m.get("agent")) if m.get("agent") else None
        if not a or m.get("mention_of") or m.get("side_of") or share.chat_owner(self, cid):
            raise Problem("这个对话转不过去。")
        if m.get("cwd") and m["cwd"] != agents.cwd(a):
            raise Problem("这个对话转不过去。")
        hit = [(p, path) for k, p, path in agents.linked_paths(a["id"]) if k == kind]
        if not hit:
            return {"need_connect": True}
        proc, path = hit[0]
        base = self._effective(m)["base"]
        rows = self.channel.logs.read(cid)
        if m.get("busy"):                     # 不分支、接着同一个会话聊，所以要等这一轮做完
            raise Problem("等它这一轮做完再转。")
        sid = m.get(registry.sid_key(base))
        last = next((r for r in reversed(rows) if r.get("type") == "answer"), None)
        if not sid or not last:
            raise Problem("还没有回答，没什么可接着聊的。")
        req = {"session_id": sid, "link": True, "title": m.get("title") or "网页里的对话", "last_reply": last.get("text") or "",
               "model": m.get("model"), "effort": m.get("effort"), "project": path}
        return {"proc": proc, "req": req}

    def handoff_note(self, cid, label):
        """转过去以后：网页对话里加一条分隔、标成章节；之后那边说的从会话记录里读出来穿插显示（chat_detail 的 elsewhere）。"""
        rec = self.channel.logs.append(cid, {"type": "note", "divider": True, "text": f"以下是在{label}里接着聊的"})
        chats = self.chats()
        if cid in chats:
            m = chats[cid]
            m["away"] = (m.get("away") or [])[-9:] + [{"to": label, "at": rec.get("at") or time.time()}]
            if rec.get("at"):
                m["chapters"] = dict(m.get("chapters") or {}, **{f"note:{rec['at']}": f"转到{label}"})
            self.store.write(chats)
        self.channel._emit(cid, rec)

    def _back_from_away(self, cid, m):
        """转到微信、飞书以后，第一次回网页里说话：加一条分隔。"""
        away = m.get("away") or []
        if not away or away[-1].get("back"):
            return
        chats = self.chats()
        if cid in chats:
            chats[cid]["away"][-1]["back"] = time.time()
            self.store.write(chats)
        self.channel._emit(cid, self.channel.logs.append(cid, {"type": "note", "divider": True, "text": "以下是回到网页接着聊的"}))

    def _fork_history(self, cid, index):
        d = self.chat_detail(cid)
        rows = d["log"] if cid.startswith("x:") else d.get("earlier") or []
        if d.get("busy"):
            raise Problem("等它这一轮做完再分叉。")
        if not isinstance(index, int) or not 0 <= index < len(rows) or rows[index].get("type") != "answer":
            raise Problem("找不到这条回答。")
        if d["base"] == "codex" or not rows[index].get("uuid"):
            raise Problem("这条回答分不了叉。")
        sid = d["sid"] if cid.startswith("x:") else self.meta(cid)["origin"]
        new = self.new_chat(agent=d.get("agent"), fork_from=sid, fork_at=rows[index]["uuid"], parent=cid)
        chats = self.chats()
        if new in chats:
            chats[new].update(fork_note=True, fork_upto=index + 1, fork_title=d.get("title"))
            chats[new]["fork_row"] = rows[index].get("at")
            self.store.write(chats)
        for r in rows[:index + 1]:
            self.channel.logs.append(new, {k: v for k, v in r.items() if k not in ("uuid", "elsewhere")})
        return {"id": new}

    # ----- 退回（#24） -----

    def _rewind_plan(self, rows, i, base, m=None):
        """退回到第 i 条（自己发的消息）之前：返回 (文件恢复到哪条消息, 接到哪个会话, 接到哪条)；退不了返回 None。"""
        if base != "claude" or not 0 <= i < len(rows) or rows[i].get("type") != "user" or rows[i].get("by"):
            return None
        own = [r.get("type") == "answer" and not r.get("run_chat") for r in rows]   # 定时任务另开会话答的不算（#632）
        prev = self._rewind_anchor(rows, i)
        sid = at = None
        if not prev and m and m.get("continued_at") and m.get("origin"):
            # 接着终端、桌面端的对话聊的第一条：接回转过来之前那边的最后一条回答
            from . import history
            a = agents.get(m["agent"]) if m.get("agent") else None
            before = [r for r in history.read(base, m["origin"], agents.cwd(a) if a else None)
                      if r["type"] == "answer" and (r.get("at") or 0) < m["continued_at"]]
            if not before or not before[-1].get("uuid"):
                return None
            sid, at = m["origin"], before[-1]["uuid"]
        elif prev:
            f = prev.get("fork") or {}
            if not f.get("at"):
                return None
            sid, at = f.get("sid"), f["at"]
        nxt = next((r for r, o in zip(rows[i + 1:], own[i + 1:]) if o), None)
        return (nxt or {}).get("prompt"), sid, at

    @staticmethod
    def _rewind_anchor(rows, i):
        """第 i 条之前最近一份答完的回答：会话接到这里。出错、停止的那几轮没有能接的位置，往前找（#630）；一份都没有返回 None。"""
        return next((r for r in reversed(rows[:i]) if r.get("type") == "answer" and not r.get("run_chat")
                     and r.get("state") not in ("error", "stopped")), None)

    def rewindable(self, cid, rows):
        m = self.meta(cid)
        base = self._effective(m)["base"]
        out = {}
        if base != "claude":
            return out
        turns, chats, bases = rewind.turns(rows), self.chats_view(), {}
        for i, r in enumerate(rows):
            if r.get("type") == "user":
                p = self._rewind_plan(rows, i, base, m)
                if p:
                    ps = rewind.plans(self, rows, i, turns, chats, bases)
                    out[i] = {"files": bool(p[0]) or any(not x["stuck"] and not x["row"].get("multi") for x in ps),
                              "turns": sum(1 for x in rows[i:] if x.get("type") == "user")}
                    stuck = rewind.names(self, m, ps)
                    if stuck:                 # 退不了的成员：确认框里说明
                        out[i]["stuck"] = stuck
        return out

    def _rewind_steps(self, cid, rows, index, files_at, plans):
        """恢复文件要动哪些会话：群主和各成员，这几轮没改过文件的不用管。"""
        mine = [r for r in rows[index:] if rewind.host_in([r])]
        host = [{"chat": cid, "files_at": files_at, "since": mine[0].get("at") or 0, "touched": rewind.touched(mine)}] if mine else []
        return [s for s in host + [rewind.step(self, p) for p in plans if not p["stuck"]] if s["files_at"]]

    async def rewind_preview(self, cid, index, at=None):
        """退回第 index 条时会恢复哪些文件（相对工作目录）。"""
        m = self.meta(cid)
        rows = self.channel.logs.read(cid)
        index = self._locate(rows, index, at, "user")
        plan = self._rewind_plan(rows, index if isinstance(index, int) else -1, self._effective(m)["base"], m)
        if not plan or m.get("busy") or rewind.busy(self, cid):
            return {"files": []}
        steps = self._rewind_steps(cid, rows, index, plan[0], rewind.plans(self, rows, index))
        got = await asyncio.gather(*(self._bridge(s["chat"]).chat(s["chat"], "p2p").rewind(s["files_at"], None, None, dry=True)
                                     for s in steps), return_exceptions=True)
        top, files = os.path.realpath(self._bridge(cid).path), {}
        for s, x in zip(steps, got):
            if isinstance(x, BaseException):
                log.warning("算不出会恢复哪些文件", exc_info=x)
                continue
            own = os.path.realpath(self._bridge(s["chat"]).path)
            for f in map(os.path.realpath, x):
                if f.startswith(top + os.sep):
                    files[f] = os.path.relpath(f, top)
                elif f.startswith(own + os.sep):   # 成员在自己的副本里改的：写明是谁的，几个人的副本里可能是同名文件
                    files[f] = f"{os.path.relpath(f, own)}（{self.mentions._agent_name(self.meta(s['chat']).get('agent'))}）"
                else:
                    files[f] = f
        return {"files": list(files.values())}

    async def rewind_chat(self, cid, index, files, at=None):
        m = self.meta(cid)
        if m.get("busy"):
            raise Problem("它还在回答，先停下再退回。")
        if rewind.busy(self, cid):
            raise Problem("群里还有人没答完，先停下再退回。")
        rows = self.channel.logs.read(cid)
        index = self._locate(rows, index, at, "user")
        plan = self._rewind_plan(rows, index if isinstance(index, int) else -1, self._effective(m)["base"], m)
        if not plan:
            raise Problem("这条消息退不回去。")
        files_at, sid, at = plan
        members, host = rewind.plans(self, rows, index), rewind.host_in(rows[index:])
        left = {m.get("session_id"), m.get("codex_session_id")} | {(r.get("fork") or {}).get("sid") for r in rows[index:]
                                                                    if not r.get("run_chat")}
        left -= {m.get("origin")}             # 接着终端、桌面端聊的：原来那个对话照常列
        gone = {id(r) for p in members for r in p["cut"]}
        try:                                  # 先记下要退掉的记录里发过的文件（#1024）：记不下就整个不退，文件、会话、记录都不动
            self.channel.logs.keep(cid, [x for x in rows[:index] if id(x) not in gone])
            for p in members:
                if not p["stuck"]:
                    self.channel.logs.keep(p["sub"], rewind._cut_log(self, p)[0])
        except (OSError, storage.Unreadable):
            log.warning("没能留下保护标记，先不退回：%s", cid, exc_info=True)
            raise Problem(KEEP_FAIL.format(what="退回"))
        try:
            if files:                         # 先恢复完文件再动会话：中途出错时会话都还在，可以重来
                await rewind.restore(self, self._rewind_steps(cid, rows, index, files_at, members))
            await rewind.sessions(self, members)
            if host:                          # 只 @ 了成员、群主没参与：它的会话不用动
                await self._bridge(cid).chat(cid, "p2p").rewind(None, sid, at)
        except RuntimeError as e:
            raise Problem(str(e))
        except Exception as e:
            raise Problem(f"退回失败：{e}")
        # 补充进前一轮的那句被撤了，那份回答也一起撤（回答的是两句合起来的）
        rows, r = [x for x in rows[:index] if id(x) not in gone], rows[index]
        self.channel.logs.replace(cid, rows)
        self.channel.progress_of.pop(cid, None)
        rewind.forget(self, cid, rows, members)
        if host:
            self._leave_sids(cid, left)
            rewind.host_forget(self, cid, rows, self._rewind_anchor(rows, len(rows)))
        return {"text": r.get("text") or "", "files": r.get("files") or []}

    def _leave_sids(self, cid, sids):
        """退回丢下的会话（#434）：还留在 Agent 的工作目录里，记在对话上，Agent 的列表不再把它们当终端里的对话列出来。"""
        chats = self.chats()
        m = chats.get(cid)
        if not m:
            return
        now = {m.get("session_id"), m.get("codex_session_id")}
        old = m.get("left_sids") or []
        add = [x for x in sids if x and x not in now and x not in old]
        if add:
            m["left_sids"] = (old + add)[-50:]
            self.store.write(chats)

    async def peer_task(self, cid, aid, prompt, title, kind=None, of=None, shown=None, depth=0, side=False, of_machine=None,
                        cfg=None):
        """别的电脑上的群聊交给这台电脑的 Agent：在这里开（或接着）一个对话做，马上回一个编号，那边再来问结果。"""
        from .session import Task
        if kind != "mention":                 # 还没升级的电脑派来的项目任务：项目已经拿掉了（#935）
            raise Problem("它所在的电脑上的 ccim 已经没有「项目」了，改在群聊里 @ 它。")
        if not agents.get(aid):
            raise Problem("这台电脑上没有这个 Agent。")
        if not re.fullmatch(r"m-[\w-]+", cid or ""):
            raise Problem("对话编号不对。")
        taken(self, "别的电脑派来了任务")       # 这边只在内存里记着编号，重启就没了：能放开才接（#1170）
        self.store.deleted.discard(cid)
        chats = self.chats()
        if cid not in chats:
            chats[cid] = {"type": "p2p", "agent": aid, "title": title, "remote_project": True,
                          "created": registry.now(), "last_active": registry.now(), "mention_of": of,
                          **({"side_at": True} if side else {})}   # 侧边对话里被 @ 的（#290）
        if of_machine:                        # 群聊在哪台电脑上：子对话里点「在 xx 群聊 @ 了它」跳过去（#409）
            chats[cid]["mention_machine"] = of_machine
        self.store.write(chats)
        start = time.time()
        b = self._bridge(cid)
        chat = b.chat(cid, "p2p")
        self.channel._emit(cid, self.channel.logs.append(cid, {"type": "user", "text": shown or prompt, "files": [],
                                                                "from_chat": of}))
        if isinstance(cfg, dict):             # 群里给它选的模型、思考深度（#855）：和上次不一样才换
            saved = b.saved(cid)
            for k in ("model", "effort"):
                v = cfg.get(k) if k in cfg else False
                if v is False or (v is not None and not (isinstance(v, str) and 0 < len(v) < 80)):
                    continue
                if (saved.get(k) or None) != (v or None):
                    chat.set(**{k: v}) if v else chat.follow(k)
        task = Task(prompt if side else self._far_note(of_machine) + prompt)
        task.depth = int(depth or 0)
        task.group = of
        chat.submit(task)
        return {"token": self.peer_watch(cid, task, start)}

    def peer_watch(self, cid, task, start=None):
        """这台电脑上为别的电脑做的一轮（task）：记个编号，那边隔一会儿来问进度和结果（peer_result）。
        群成员自己开的一轮（#873）也走这里，由群所在的电脑来取。返回编号。"""
        start = time.time() if start is None else start
        token = uuid.uuid4().hex
        self.peer_results[token] = None       # 活可能做很久：先回个编号，那边隔一会儿来问结果
        self.peer_runs[token] = (cid, start)

        async def wait():
            try:
                state, answer = await task.future
            except Exception as e:
                state, answer = "error", str(e)
            state = {"ok": "done"}.get(state, state)
            last = next((r for r in reversed(self.channel.logs.read(cid))
                         if r.get("type") == "answer" and r.get("at", 0) >= start), {}) if state == "done" else {}
            self.peer_results[token] = {"done": True, "state": state, "text": answer or last.get("text") or "",
                                        "steps": last.get("steps") or [], "said": last.get("said"),
                                        "elapsed": last.get("elapsed"), "ctx": (self.chats().get(cid) or {}).get("ctx")}
        t = asyncio.ensure_future(wait())
        self.background.add(t)
        t.add_done_callback(self.background.discard)
        return token

    def _far_note(self, mid):
        """群聊在别的电脑上（#593）：告诉被 @ 的成员群在哪台、它在哪台，群里说到的文件多半不在它这台上。"""
        if not mid or mid == self.peers.me["id"]:
            return ""
        there = next((x["name"] for x in self.peers.machines() if x["id"] == mid), "") or "另一台电脑"
        return (f"（这个群聊在「{there}」上，你在「{self.peers.me.get('name') or '这台电脑'}」上。群里说到的文件、路径，"
                f"群里其他 Agent 做出来的东西，一般在「{there}」上，不在你这台：要用的话用 run_on_machine 到「{there}」上取，"
                f"或者用 ask_agent 请群里的 Agent 给你）\n\n")

    async def peer_ask(self, cid, by, to, text, depth=0):
        """别的电脑上的群成员 by 用 ask_agent 找人（#593）：在这台电脑上的群聊 cid 里替它 @ 对方；找的是群的主 Agent 就交给主 Agent
        （和本机成员一样不等）。回 {"rids": [[编号, 名字]], "main": 主 Agent 的名字}，各人的回答用 peer_ask_result 来问。"""
        from . import groups
        m = self.chats().get(cid)
        if not m or not m.get("agent") or by not in groups.known(m):
            raise Problem("找不到这个群聊，或者你已经不在这个群里了。")
        text = str(text or "").strip()
        if not text:
            raise Problem("text 是空的。")
        taken(self, "别的电脑上的群成员来找人")
        main = m["agent"]
        to = [a for a in dict.fromkeys(to or []) if a and a != by]
        out = {"rids": [], "main": ""}
        if main in to:
            mine = [r for r, (c, a, _) in list(self.mentions.where.items())
                    if c == cid and a == by and r in self.mentions.running and self.mentions.asker.get(r) == main]
            name = self.mentions._agent_name(main)
            if mine:                          # 主 Agent 正等着它这一轮的回答，再起一轮就重复了
                raise Problem(f"这件事就是{name}交给你的，它在等你的回答：要对它说的直接写在回答里，答完它就收到了。")
            self._to_main(cid, by, text, depth)
            out["main"] = name
            to.remove(main)
        if to:
            r = await self.mentions.send(cid, text, to, by=by, depth=depth)
            out["rids"] = [[rid, self.mentions._agent_name(rid.split(":", 1)[1])] for rid in r["rids"]]
        return out

    def peer_ask_result(self, rid):
        """peer_ask 里 @ 的那个人答完没有：{done, state, text}。"""
        if rid in self.ask_done:
            return self.ask_done[rid]
        f = self.mentions.waiters.get(rid)
        if f is None:
            raise Problem("unknown")
        if not f.done():
            return {"done": False}
        self.mentions.waiters.pop(rid, None)
        u = f.result() if not f.cancelled() else {"state": "stopped"}
        r = {"done": True, "state": {"ok": "done"}.get(u.get("state"), u.get("state")), "text": u.get("text") or ""}
        self.ask_done[rid] = r                # 回给那边的这次没送到，再来问还在
        while len(self.ask_done) > 200:
            self.ask_done.pop(next(iter(self.ask_done)))
        return r

    def peer_result(self, token):
        if token not in self.peer_results:
            raise Problem("unknown")
        r = self.peer_results[token]
        cid, start = self.peer_runs.get(token) or (None, 0)
        if r is not None:
            self.peer_results.pop(token, None)
            self.peer_runs.pop(token, None)
        # 被 @ 的 Agent 打开了这台电脑上的应用（#337）、发的文件和聊天记录（#357）：交给那边，记到用户看着的对话里
        rows = [x for x in (self.channel.logs.read(cid) if cid else [])
                if x.get("type") in ("app", "file", "chatlog", "appcard") and x.get("at", 0) >= start]
        apps = [{"app": x.get("app"), "name": x.get("name"), "icon": x.get("icon") or "", "at": x.get("at")}
                for x in rows if x["type"] == "app"]
        sent = [{k: x[k] for k in ("type", "at", "path", "size", "source") + appcard.FIELDS if k in x}
                for x in rows if x["type"] != "app"]
        # 还在做：带上这一轮的进度，那边群里能看到它在做哪一步（#833）
        live = None if r is not None or not cid else self.channel.progress_of.get(cid)
        return dict(r or {"done": False}, apps=apps, sent=sent, **({"progress": live} if live else {}))

    def run(self, coro, timeout=30):
        track = perf.current()
        if track is None:
            return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)
        sent = time.monotonic()                # 接口请求：在主循环里排了多久、执行了多久分开记（#783）

        async def timed():
            start = time.monotonic()
            perf.add("loop_wait", (start - sent) * 1000, track)
            try:
                return await coro
            finally:
                perf.add("loop_run", (time.monotonic() - start) * 1000, track)
        return asyncio.run_coroutine_threadsafe(timed(), self.loop).result(timeout)

    def call(self, fn, *args, **kw):
        """在主循环里执行（state.json 只在主循环里改，不和 Chat 的保存抢）。"""
        async def go():
            return fn(*args, **kw)
        return self.run(go())

    def bg(self, coro, mail=False):
        """不等结果的（发消息：回答通过 SSE 推过去）。mail：是用户发来的消息，收好之前不重启（#1170）。"""
        done = drain.post(self.home) if mail else None
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        fut.add_done_callback(lambda f: f.exception() and log.error("处理出错", exc_info=f.exception()))
        if done:
            fut.add_done_callback(done)

    def ask(self, req):
        pass

    async def shutdown(self):
        if getattr(self, "peers", None):
            self.peers.stop()
        self.quitting = True
        if not registry.read_state(self.home).get("quit"):   # 重启：正在干活的对话留给托管进程（#1151）；关停就照旧停下
            await asyncio.gather(*(c.detach() for b in self.bridges.values() for c in b.chats.values()
                                   if getattr(c, "link", None) or getattr(c, "taking", None) or c.starting()))
        for b in list(self.bridges.values()):
            await b.shutdown()
        await drain.seal(self.home)           # 这期间发来的消息收完、存好（#1170）

    # ----- 重启前的等待和交接（#1170） -----

    def unsettled(self, keeps=True):
        """现在重启会打断、会丢的：正在跑、排着的对话，还有在它们外面的——跑着的定时任务、在别的电脑上做的 @、正在合的需求、还没交回去的结果。
        给 drain.Gate：[{chat 点过去的对话, title, agent, base, from, since}]；soft 是收尾的事，只等一小会儿。"""
        out, chats, seen = [], self.chats_view(), set()

        def row(cid, **kw):
            m = chats.get(cid) or {}
            top = m.get("mention_of") or m.get("side_of") or m.get("shown_in") or cid   # 群成员、侧边对话：点过去是外面那个对话
            tm = chats.get(top) or m
            a = agents.get(m.get("agent")) if m.get("agent") else None
            kind = "sched" if m.get("schedule") else "at" if m.get("mention_of") else "task" if m.get("dispatched_from") else "chat"
            seen.add(cid)
            out.append({"chat": cid, "open": top if top in chats else None, "title": tm.get("title") or m.get("title") or "",
                        "agent": (a or {}).get("name"), "from": kind, **kw})
        for b in list(self.bridges.values()):
            for cid, c in list(b.chats.items()):
                c.reap()
                busy = c.unsettled(keeps)
                if busy:
                    row(cid, **c.wait_row(busy, chats.get(cid) or {}))
        limited = {cid for cid, m in chats.items() if m.get("limit")} | {
            cid for b in list(self.bridges.values()) for cid, c in list(b.chats.items()) if getattr(c, "parked", None)}
        parked = lambda cid: cid in limited or any(x.startswith(f"m-{cid}-") for x in limited)   # 自己或群成员在等额度刷新：几个小时的事，不等它
        for rid in list(self.mentions.running):
            sub, task = self.mentions.tasks.get(rid) or (None, None)
            cid = (self.mentions.where.get(rid) or (None,))[0]
            if sub == "remote":               # 在别的电脑上做：那台不在线的等不到，不等
                if self._reachable(task[0]):
                    row(task[1] if task[1] in chats else cid, base=None, since=rid, **{"from": "at"})
            elif cid and sub not in seen and not parked(sub):   # 刚交过去还没进队列，或者做完了正在记结果
                row(sub or cid, key=rid, soft=True)
        for rid in list(self.schedules.running):
            sid, _, run = rid.partition(":")
            s = self.schedules.all().get(sid) or {}
            own = [c for c in (f"s-{sid}-{run}", f"s-{sid}-{(s.get('target') or {}).get('id')}", (s.get("target") or {}).get("id")) if c in chats]
            if not any(c in seen for c in own) and not any(parked(c) for c in own):
                out.append({"chat": own[0] if own else None, "open": own[0] if own else None, "title": s.get("name") or "定时任务",
                            "from": "sched", "since": rid})
        for wid in list(self.works):          # 任务做完了，结果正要交回去
            run = self.job_runs.get(wid) or {}
            if run.get("state") and run.get("chat") not in seen:
                row(run["chat"], key=wid, soft=True)
        for token, r in list(self.peer_results.items()):   # 替别的电脑做完的，那边还没来取
            if r is not None:
                row((self.peer_runs.get(token) or (None,))[0], key=token, soft=True)
        for x in list(self.remote_runs.values()):    # 别的电脑让这台执行的命令
            out.append({"chat": None, "title": f"{x}执行的命令", "from": "remote"})
        if self.dev and self.dev._shipping():
            out.append({"chat": None, "title": f"正在上线 {'、'.join(self.dev.job.get('names') or [])}", "from": "ship"})
        return out

    def _reachable(self, mid):
        try:
            return any(x["id"] == mid and x.get("online") for x in self.peers.machines())
        except Exception:
            return False

    def waiting_changed(self):
        """在等的对话变了：网页重新取整体状态，等待条换上。一串变化合成一次。"""
        if not getattr(self, "_wait_push", False) and self.loop and self.loop.is_running():
            self._wait_push = True

            def go():
                self._wait_push = False
                self._sys_changed("dev")
            self.loop.call_later(2, go)

    def take_held(self, skip=(), only=None, live=None):
        """交接时收下的接着处理，照来的先后：用户的话、交回的结果、最后那一两秒到的任务。重启好了，或者没停成（live，见 drain.restore）。
        派来的任务和重启打断的一样，接上等结果的那一方；没停成的话那一方还在等，不用接。"""
        for cid, m in list(self.chats().items()):
            if not m.get("handover") or cid in skip or only not in (None, cid):
                continue
            try:
                b = self._bridge(cid)
                for task in drain.restore(b, cid, b.chat(cid, "p2p"), live, lost=lambda c=cid: self._not_done(c),
                                          back=lambda x, done, c=cid: self.hand_back(c, x["back"], x["text"], x.get("depth") or 0, done=done)):
                    task.free = self._nobody_waits(cid)
                    self.mentions.resumed(cid, task)
                    jobs.resumed(self, cid, task)
            except Exception:
                log.warning("[%s] 重启前收下的消息没接上", cid[-6:], exc_info=True)

    def _not_done(self, cid):
        self.channel._emit(cid, self.channel.logs.append(cid, {"type": "note", "text": "重启前的一条消息没记下是谁说的，没有执行。要做的话请再说一次。"}))

    # ----- HTTP -----

    def serve(self):
        port = self.entry.get("port") or PORT
        server = None
        for p in range(port, port + 20):
            try:
                server = Server(("127.0.0.1", p), _handler(self))
                break
            except OSError:
                continue
        if not server:
            raise RuntimeError(f"端口 {port}～{port + 19} 都被占用了")
        server.daemon_threads = True
        perf.working = lambda: len(self.channel.progress_of)   # 每条接口记录带上当时有几个对话在干活（#783）
        self.web_port = server.server_address[1]
        registry.write_state(self.home, port=self.web_port)
        try:
            apps_mod.ensure()             # Agent 做应用前要读这里的 README（#103）
        except OSError:
            log.exception("应用目录建不了")
        threading.Thread(target=server.serve_forever, name="web", daemon=True).start()
        log.info("网页：http://127.0.0.1:%d/", server.server_address[1])
        return server


def _cursor(t):
    """翻页的位置：最后活跃 + 编号（同一秒的也分得开）。"""
    return f"{t[0]}|{t[1]}"


def _uncursor(c):
    at, _, cid = str(c).partition("|")
    return at, cid


_TERM = {}                                    # 工作目录 → (目录里会话文件的样子, 取的时刻, 结果)
_TERM_LOCK = threading.Lock()
TERM_TTL = 60


def _terminal_sessions(cwd):
    """这个目录在终端、桌面端开过的 Claude Code 对话（最近 40 个）。每次都把会话文件读一遍要零点几秒，
    Agent 页又取得很勤（#584）：没有新会话就用上次的，最多一分钟重取一次。只看有没有新文件、不看修改时间：
    网页对话在干活时它的会话文件每秒都在变，看修改时间就等于不缓存；终端对话的最近活跃时间因此最多晚一分钟。"""
    try:
        from claude_agent_sdk._internal.sessions import _canonicalize_path, _find_project_dir
        d = _find_project_dir(_canonicalize_path(cwd))
        sig = frozenset(e.name for e in os.scandir(d) if e.name.endswith(".jsonl")) if d else frozenset()
    except Exception:
        sig = None                            # 认不出文件夹：不用缓存
    with _TERM_LOCK:
        hit = _TERM.get(cwd)
    if sig is not None and hit and hit[0] == sig and time.time() - hit[1] < TERM_TTL:
        return hit[2]
    try:
        from claude_agent_sdk import list_sessions
        # 先去掉定时任务开的再取 40 个，不然每小时跑的会把真正的终端对话挤掉（#1060）；limit 只截结果，不传也不多读文件
        out = [x for x in list_sessions(directory=cwd) if not own_session(x)][:40]
    except Exception:
        out = []
    if sig is not None:
        with _TERM_LOCK:
            _TERM[cwd] = (sig, time.time(), out)
    return out


def _defaults(base, path):
    """不传参数时 Claude Code / Codex 自己会用的模型和思考深度（只用于显示）。"""
    if base == "codex":
        from .codex import defaults
        return defaults(path)
    if base == "dsh" or base in registry.ACP_BASES:
        return None, None
    m, e, _ = registry.claude_defaults(path)
    return m, e


def _int(v, default, lo, hi):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


def _snapshot(fn):
    with registry.snapshot():
        return fn()


# ---------- HTTP 接口 ----------

def _handler(pf):
    from . import web as console
    from . import groups as groups_mod
    from . import schedules as schedules_mod

    class Handler(BaseHTTPRequestHandler):
        server_version = "ccim"
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _host_ok(self):
            return (self.headers.get("Host") or "").rsplit(":", 1)[0] in ("127.0.0.1", "localhost")

        def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
            data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
            self._st, self._sz = code, len(data)
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            if getattr(self, "_pt", None):
                self.send_header("Server-Timing", f"app;dur={self._pt.took():.1f}")   # 网页拿它分出网络和后台各花了多久
            self.send_header("Content-Length", str(len(data)))
            if "Cache-Control" not in (extra or {}):
                self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _guest(self, method, path, q, body):
            """共享电脑上访客的请求（#154）：不让做的回 403，返回访客的账号编号（主人返回 None）。"""
            acct = share.account_of(self.headers)
            skills_mod.SPACE.set(acct)            # 访客装、改的 Skill 在它自己那一份里（#154）
            if not acct and path.startswith("/api/") and path != "/api/events":
                try:                              # 主人被拉进访客的群聊（#419）：在那里也只能做群成员能做的
                    share.check_people(pf, None, method, path, q, body)
                except share.Denied as e:
                    self._send(403, {"error": str(e)})
                    return None, True
            if not acct or not path.startswith("/api/") or path == "/api/events":
                return None, False
            from urllib.parse import unquote
            name = unquote(self.headers.get("X-Account-Name") or "")
            try:
                share.remember(pf, acct, name, share.share_of(self.headers))
                share.check(pf, acct, method, path, q, body)
                share.check_people(pf, acct, method, path, q, body)
            except share.Denied as e:
                self._send(403, {"error": str(e)})
                return acct, True
            return acct, False

        def _from_agent(self):
            """这个连接是不是 Agent 运行的命令连过来的（#714）。一个连接上的请求都来自同一个进程，只查一次。"""
            if not hasattr(self, "_agent"):
                self._agent = origin.agent_request(self.client_address, self.server.server_address[1])
            return self._agent

        def _guard(self):
            if not self._host_ok() or self.headers.get("X-CCIM") != "1":
                self._send(403, {"error": "forbidden"})
                return False
            return True

        def _api(self, fn):
            if not self._guard():
                return
            try:
                body = fn() or {}
            except (Problem, console.Problem, schedules_mod.Problem, devices.Problem, storage.Problem, LogKept, skills_mod.Problem, desk_mod.Problem, space_mod.Problem,
                    remote_mod.Problem, ValueError) as e:
                self._send(getattr(e, "status", 400), {"error": str(e)})
            except SystemExit as e:
                self._send(400, {"error": str(e.code)})
            except textapi.Failed as e:
                self._send(e.status, {"error": str(e), "code": e.code})
            except Exception as e:
                log.exception("接口出错")
                self._send(500, {"error": f"出错了：{e}"})
            else:
                try:
                    with perf.part("send"):
                        self._send(200, body)
                except (BrokenPipeError, ConnectionResetError, TimeoutError):   # 对方等不及先断开了，接口本身没出错（#440）
                    self._st, self.close_connection = 499, True

        def _remote(self, body=None):
            """网页要操作另一台电脑上的东西（X-Machine）：交给那台电脑执行。返回 True 表示已处理。"""
            mid = self.headers.get("X-Machine") or \
                (parse_qs(urlparse(self.path).query).get("machine") or [""])[0]   # 图片等 <img> 带不了头，用参数
            if not mid or mid == pf.peers.me["id"]:
                return False
            path = urlparse(self.path).path
            if path == "/api/file" and self.command == "GET":   # 链接、<img>、<video> 带不了 X-CCIM 头
                if not self._host_ok() or not self._fs_ok():
                    self._send(403, b"forbidden", "text/plain")
                else:
                    filesend.serve_peer(self, pf.peers, mid)
                return True
            if not self._guard():
                return True
            if body is None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)) if self.command == "POST" else b""
            from .peers import Offline, Slow
            try:
                with perf.part("forward"):
                    status, ctype, data = pf.peers.forward(mid, self.command, self.path, body,
                                                           {k: self.headers[k] for k in ("X-Name", "Content-Type") if self.headers.get(k)})
            except Offline as e:
                name = next((m["name"] for m in pf.peers.machines() if m["id"] == mid), "那台电脑")
                if self.command == "POST" and path in ("/api/chat/send", "/api/chat/mention"):
                    pf.peers.queue_out(mid, "POST", self.path, body)
                    self._send(200, {"queued": True, "machine": name})
                elif isinstance(e, Slow):
                    self._send(504, {"error": f"「{name}」有点忙，稍后再试。", "slow": True})
                else:
                    self._send(503, {"error": f"「{name}」现在离线，等它连上再试。"})
                return True
            except Exception as e:
                log.exception("转交出错")
                self._send(502, {"error": f"出错了：{e}"})
                return True
            self._send(status, data, ctype)
            return True

        def _timed(self, fn):
            """接口耗时记进性能数据（#286）：经总控转来的、要转给别的电脑的都记上来处、去处。"""
            u = urlparse(self.path)
            self._st = self._sz = None
            if not u.path.startswith("/api/") or u.path in ("/api/events", "/api/perf"):
                self._pt = None
                return fn()
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            to = self.headers.get("X-Machine") or q.get("machine")
            with perf.Track("api", f"{self.command} {u.path}", via="peer" if self.headers.get("X-From-Peer") else None,
                            to=to if to and to != pf.peers.me["id"] else None, src=perf.src_of(self.headers),
                            **perf.ctx_of(q)) as t:
                self._pt = t
                try:
                    return fn()
                finally:
                    t.status, t.size = getattr(self, "_st", None), getattr(self, "_sz", None)

        def do_GET(self):
            self._timed(self._get)

        def _get(self):
            filesend.unname(self)
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.path in appupdate.PATHS:            # 安卓客户端的新版本（#1090）：就在这台电脑上，不看 X-Machine
                return self._guard() and appupdate.serve(self, self._send)
            if u.path.startswith("/api/") and u.path != "/api/events" and self._remote():
                return
            # 成员检查、工作区定位也读 state.json，和后面的详情共用这一次请求的快照。
            if u.path in ("/api/chat", "/api/chat/sig", "/api/file/part", "/api/state", "/api/agent",
                          "/api/agent/recent", "/api/chats"):
                with registry.snapshot():
                    return self._local_get(u, q)
            return self._local_get(u, q)

        def _local_get(self, u, q):
            acct, denied = self._guest("GET", u.path, q, None)
            if denied:
                return
            if u.path in ("/", "/index.html"):
                if not self._host_ok():
                    return self._send(403, b"forbidden", "text/plain")
                code, data, h = page_reply(self.headers, q)
                return self._send(code, data, "text/html; charset=utf-8", {**h, **frame_headers(appconn.origins() if q.get("embed") == "app" else [])})
            if u.path in STATIC:
                if not self._host_ok():
                    return self._send(403, b"forbidden", "text/plain")
                data, ctype = static_file(u.path)
                return self._send(200, data, ctype, STATIC_CACHE)
            if u.path == "/api/events":
                return self._events()
            if u.path == "/api/file":
                return self._file(q.get("chat", ""), q.get("path", ""), q.get("part", ""), q.get("as", ""))
            if u.path == "/api/file/part":
                return self._file_part(q)
            routes = {
                "/api/state": lambda: shared_state(pf, acct, bool(q.get("local")), encoded=True),
                "/api/dirs": lambda: list_dirs(q.get("path") or "", share.root(acct) if acct else None),
                "/api/skills": lambda: {"skills": skills_mod.view_listing()},
                "/api/skills/detail": lambda: skills_mod.detail(q.get("name", "")),
                "/api/skills/local": lambda: {"skills": skills_mod.local_list()},
                "/api/skills/file": lambda: skills_mod.read_file(q.get("name", ""), q.get("path", "")),
                "/api/skills/market": lambda: skills_mod.market(q.get("name", ""), q.get("repo") or None),
                "/api/agent/skills": lambda: {"groups": skills_mod.agent_skills(_agent(q.get("id")))},
                "/api/agent/skill": lambda: skills_mod.agent_detail(_agent(q.get("id")), q.get("group", ""), q.get("name", "")),
                "/api/agent/skill/file": lambda: skills_mod.agent_read(_agent(q.get("id")), q.get("group", ""), q.get("name", ""), q.get("path", "")),
                "/api/skills/manifest": lambda: skills_mod.manifest(),
                "/api/chats": lambda: head_diff(pf, acct, q.get("have")) if q.get("head") == "1" else
                    pf.chat_page(acct, q.get("before") or None, q.get("archived") == "1", (q.get("q") or "").strip(),
                                 q.get("groups") == "1", (q.get("app") or "").strip(), q.get("web") == "1", q.get("status") == "1",
                                 (q.get("tag") or "").strip()),
                "/api/tags": lambda: (_owner_only(acct), pf.tag_counts(acct))[1],
                # 只读：在请求线程里算，不占主循环（#335）；一个个对话取视图要反复读 state.json，快照里只读一遍
                "/api/board": lambda: (lambda page: pf.shared.get(("board", acct, page), lambda: board_response(pf, acct, page)))(_wait_page(q)),
                # 「等你处理」往下翻、展开一组时按编号取整行（#1112）
                "/api/board/open": lambda: _snapshot(lambda: {"rows": board_mod.open_by_ids(
                    pf, [x for x in (q.get("ids") or "").split(",") if x][:board_mod.WAIT_PAGE * 4], lambda cid: share.owner_map(pf).get(cid) == acct)}),
                # 给应用的任务（#1028）：在干活的、等你处理的，含和 Agent 的对话
                "/api/tasks": lambda: tasks_response(pf, acct, _int(q.get("limit"), 20, 0, 200), q.get("detail") == "1"),
                "/api/board/day": lambda: _snapshot(lambda: board_mod.day(pf, q.get("d", ""), lambda cid: share.owner_map(pf).get(cid) == acct, acct is None, acct)),
                # 复盘的 Agent 在别的电脑上时，从这台拉这几天的材料（#364）
                "/api/board/material": lambda: _snapshot(lambda: {"material": board_mod.material(
                    pf, *board_mod.check_range(q.get("from", ""), q.get("to", "")), lambda cid: share.owner_map(pf).get(cid) == acct, local=False, acct=acct)}),
                "/api/board/review_views": lambda: {"views": board_mod.views(registry.global_config())},
                "/api/desk": lambda: _snapshot(lambda: desk_mod.panel(pf, acct)),   # 总台右边一栏（#543）：访客不给
                "/api/dev": lambda: pf._dev().overview(fresh=bool(q.get("fresh"))),
                "/api/chat": lambda: chat_detail(pf, q.get("id", ""), acct),
                "/api/chat/turn_diff": lambda: pf.turn_call(turnsnap.diff, q.get("id", ""), q.get("turn", "")),
                "/api/chat/people": lambda: pf.call(people.view, pf, q.get("id", ""), people.me(acct)),
                "/api/chat/sig": lambda: pf.chat_sig(q.get("id", "")),
                "/api/doc": lambda: pf.doc_view(q.get("chat", ""), q.get("path", ""), q.get("v"), self._owner_view()),
                "/api/apps": lambda: {"apps": apps_mod.listing()},
                "/api/appagent": lambda: app_info(q.get("app", ""), acct, pf, others=not self.headers.get("X-From-Peer")),
                "/api/appconn": lambda: appconn_list(pf, acct),
                "/api/appconn/info": lambda: appconn_info(q.get("app", ""), acct),
                "/api/app": lambda: apps_mod.page(q.get("id", "")),
                "/api/app/sig": lambda: {"sig": apps_mod.data_sig(q.get("id", "")), "psig": apps_mod.page_sig(q.get("id", ""))},
                "/api/app/query": lambda: {"rows": apps_mod.query(q.get("id", ""), q.get("coll", ""), q.get("q", ""))} if not q.get("rid")
                    else {"row": apps_mod.query(q.get("id", ""), q.get("coll", ""), rid=q["rid"])},
                "/api/app/list": lambda: apps_mod.data_list(q.get("id", ""), q.get("dir", "")),
                "/api/app/read": lambda: apps_mod.data_read(q.get("id", ""), q.get("path", "")),
                "/api/ws/ls": lambda: pf.ws_call(q.get("chat", ""), workspace.ls, q.get("path", ""), q.get("hidden") == "1"),
                "/api/profile/memory": lambda: pf.profile_memory(q.get("agent", "")),     # 档案页（#989）
                "/api/profile/mem": lambda: pf.profile_mem("read", q.get("agent", ""), q.get("kind", ""), q.get("name", "")),
                "/api/profile/outputs": lambda: pf.profile_outputs(q.get("agent", "")),
                "/api/profile/ws": lambda: pf.profile_ws(q.get("agent", "")),
                "/api/agent": lambda: pf.shared.get(("agent", q.get("id", ""), acct), lambda: share.filter_agent_chats(pf, agent_view(pf, q.get("id", ""), detail=True), acct)),   # 同时到的只算一次（#440）
                "/api/agent/recent": lambda: agent_recent(pf, q.get("id", ""), acct, at=q.get("at")),
                "/api/schedule": lambda: pf.call(pf.schedules.detail, q.get("id", "")),
                "/api/schedule/list": lambda: schedule_list(pf, acct, q),   # ccim schedule list；应用按仓库过滤、带版本号（#847）
                # 动态只读，按当前账号筛选和查回复共用请求快照，不占发消息的主循环。
                "/api/schedule/feed": lambda: _snapshot(lambda: pf.schedules.feed(my_schedules(pf, acct), q.get("agent") or None, q.get("task") or None)),
                "/api/space/me": lambda: space_mod.me(acct),
                "/api/space": lambda: _snapshot(lambda: pf.inbox_rows(acct)) if q.get("inbox") == "1" else
                    space_mod.transfers(acct) if q.get("transfer") == "1" else space_mod.view(acct, notes=q.get("todos") != "1"),   # 个人空间（#542）
                vault.PREFS: lambda: vault.preferences(acct),
                "/api/logs": lambda: {"text": console.logs(q.get("proc", ""))},
                "/api/recent": lambda: {"folders": console.recent_folders()},
                "/api/job": lambda: (console.JOBS[q["id"]].view() if q.get("id") in console.JOBS else console._missing()),
                "/api/fs/info": lambda: devices.overview(registry.pdir(pf.home)),
                "/api/fs/ls": lambda: devices.ls(q.get("path") or "~", q.get("hidden") == "1"),
                "/api/fs/scan": lambda: pf.cleaner.view(),
                "/api/fs/ccim": lambda: pf.storage.view(),
                "/api/fs/ccim/snap": lambda: pf.storage.snap_preview(),
                "/api/fs/perms": lambda: {"perms": devices.perms(fresh=True)},
                "/api/fs/res": lambda: devices.resources(),
                "/api/bases/jobs": lambda: bases.jobs(),
                "/api/acp/login": lambda: _acp_login("login_view", q.get("id")),       # 网页上登录 ACP 底座（#703）
                "/api/remote": lambda: remote_mod.info(),
                "/api/slash": lambda: {"skills": slash_skills(q, acct), "builtin": slash_builtin(q)},          # 输入 / 时列出的 Skill（#381）
                "/api/models": lambda: models_now(),                             # 打开模型选择时取最新的（#499）
                "/api/usage": lambda: {"text": pf.run(usage_report(q.get("dir") or "", q.get("base")), timeout=90)},   # 新对话页的 /usage
                "/api/perf": lambda: perf.summary(q.get("hours") or 24),
                "/api/perf/turns": lambda: turn_times(pf, q.get("days") or 30),
                "/api/feature_usage": lambda: uselog.summary(),
                "/api/diary/home": lambda: pf.diary_home_view(),         # 日记存在哪台电脑（#376）
                "/api/diary/info": lambda: diary_mod.info(),            # 这台上的日记文件夹、能用什么打开
            }
            if u.path in routes:
                return self._api(routes[u.path])
            self._send(404, {"error": "not found"})

        def do_POST(self):
            try:
                with drain.mail(pf.home) if self.path in ("/api/chat/send", "/api/chat/mention") else contextlib.nullcontext():
                    self._timed(self._post)
            finally:
                if post_changes_state(self.path):
                    pf.shared.changed()
                    if not urlparse(self.path).path.startswith("/api/chat/"):
                        # 改设置、装底座、登录、升级这类操作之后：版本信息和底座状态下一次当场重查，不给旧的（#805）
                        pf.sysview.expire()
                        from . import runtime, upgrade
                        upgrade._shown.expire()
                        for d in list(runtime._described.values()):
                            d.expire()

        def _post(self):
            if (getattr(pf, "quitting", False) or drain.leaving(pf.home)) and not (self.path == "/api/chat/send" and drain.taking(pf.home)):
                # 就要停了：只收能存好、起来后处理的（发给对话的消息，#1170）；@、派任务、远程命令、停止这些做不到，请对方过几秒再试
                self.close_connection = True
                return self._send(503, {"error": "ccim 正在重启，过几秒再试。"})
            u = urlparse(self.path)
            if u.path.startswith(USER_ONLY) and u.path not in AGENT_OK and not appconn.by_key(self.headers.get("X-CCIM-App")) \
                    and self._from_agent():
                self.close_connection = True      # 没读请求体，这个连接不再用
                return self._send(403, {"error": "这个操作只能由用户在网页上做。"})
            if self._remote():
                return
            # 别的电脑转来的：/api/ws/reveal、/api/doc/reveal、/api/doc/open 只给这台电脑的主人（#322），访客不行
            if self.headers.get("X-From-Peer") and (u.path in ("/api/pick", "/api/reveal")
                                                     or u.path in ("/api/ws/reveal", "/api/doc/reveal", "/api/doc/open") and share.account_of(self.headers)):
                return self._send(403, {"error": "只能在这台电脑上用"})
            if u.path == "/api/upload":
                if self._guest("POST", u.path, {}, None)[1]:
                    return
                if parse_qs(u.query).get("transfer") == ["1"]:
                    acct = share.account_of(self.headers)
                    return self._api(lambda: space_mod.transfers(acct, self._upload()))
                return self._api(self._upload)
            if u.path in ("/api/voice/transcribe", "/api/voice/chunk"):   # 语音输入（#445、#556）：录音是裸 PCM，不是 JSON
                if self._guest("POST", u.path, {}, None)[1]:
                    return
                return self._api(lambda: self._voice(parse_qs(u.query)))
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            except ValueError:
                body = {}
            if not isinstance(body, dict):
                body = {}
            if getattr(self, "_pt", None):
                self._pt.ctx.update(perf.ctx_of(body=body))
            with perf.part("guest"):
                if u.path == "/api/chat/seen":
                    with registry.snapshot():
                        acct, denied = self._guest("POST", u.path, {}, body)
                else:
                    acct, denied = self._guest("POST", u.path, {}, body)
            if denied:
                return
            b = body.get
            routes = {
                "/api/chat/new": lambda: _new_reply(pf, pf.call(pf.new_chat, agent=b("agent"), temp=b("temp"),
                                                                 account=acct, space=b("space"), members=b("members"), via=b("via"))),
                "/api/appagent/bind": lambda: app_bind(b("app"), b("agent"), acct),
                "/api/appconn/connect": lambda: appconn_connect(body or {}, acct),
                "/api/appconn/disconnect": lambda: appconn_disconnect(pf, b("id"), acct),
                "/api/appconn/tools": lambda: appconn_tools(pf, body or {}, self.headers, acct),
                "/api/appconn/ping": lambda: (_owner_only(acct), pf.live.ping(b("app"), b("client")))[1],
                "/api/appconn/bye": lambda: (_owner_only(acct), pf.live.bye(b("app"), b("client")))[1],
                "/api/appconn/result": lambda: (_owner_only(acct), pf.live.result(b("call"), b("ok"), b("result") if b("ok") else (b("error") or "出错了")))[1],
                "/api/chat/send": lambda: send(pf, b("id"), b("text") or "", b("files") or [], b("ctx"), b("refs"), acct,
                                               bool(b("call")), b("at") or [], b("from_chat"), typed=bool(b("typed")), fwd=b("fwd")),
                "/api/helper": lambda: {"id": pf.run(pf.helper_chat(b("kind"), bool(b("fresh")), acct))},
                "/api/desk/reassign": lambda: {"card": pf.run(desk_mod.reassign(pf, b("desk") or "", b("card") or "",
                                                                                b("agent") or None, b("chat") or None))},
                "/api/pocket": lambda: {"id": pf.call(pf.pocket_chat, acct, bool(b("fresh")), b("base"))},
                "/api/pocket/settings": lambda: set_pocket(body),
                "/api/chat/side": lambda: side_new(pf, b("id"), bool(b("fresh")), acct),
                "/api/chat/sides": lambda: sides_of(pf, b("id"), bool(b("detail")), acct),
                "/api/chat/side/out": lambda: pf.call(pf.side_out, b("id")),
                "/api/chat/side/close": lambda: pf.run(pf.side_close(b("id"), b("closed") is not False)),
                "/api/side_tabs": lambda: set_side_tabs(b("value")),
                "/api/chat/continue": lambda: pf.continue_chat(b("id"), b("text") or "", b("files") or []),
                "/api/chat/stop": lambda: {"stopped": pf.run(pf.stop_chat(b("id")))},
                "/api/chat/skip": lambda: {"skipped": pf.run(pf.skip_step(b("id")))},
                "/api/chat/action": lambda: pf.run(pf.action(b("id"), b("mid"), b("value"))),
                "/api/chat/ship_back": lambda: ship_back(pf, str(b("id") or ""), str(b("mid") or ""), b("note") or "", acct),
                "/api/chat/set": lambda: pf.run(pf.set_chat(b("id"), b("key"), b("value"), b("member"))),
                # 带了 have（网页手上的对话编号）就连列表首页的变化一起回，网页不用再整份取（#789）
                "/api/chat/delete": lambda: with_head(pf, acct, b("have"), pf.call(pf.delete_terminal, b("id")) if str(b("id")).startswith("x:")
                                                      else pf.run(pf.delete_chat(b("id")))),
                "/api/chat/mark": lambda: with_head(pf, acct, b("have"), pf.call(pf.mark_chat, b("id"), b("changes"))),
                **{p: lambda: (pf.sync_wake.set(), {})[1] for p in SYNC_NOW},
                "/api/skills/install": lambda: skill_write(pf, install_skill, pf, body),
                "/api/skills/toggle": lambda: skill_write(pf, skills_mod.set_disabled, b("name"), not b("on")),
                "/api/skills/agents": lambda: skill_write(pf, skills_mod.set_agents, b("name"), b("agents") or []),
                "/api/skills/delete": lambda: skill_write(pf, skills_mod.delete, b("name")),
                "/api/skills/update": lambda: skill_write(pf, skills_mod.update, b("name"), pf.peers.me),
                "/api/skills/file/save": lambda: skill_write(pf, skills_mod.save_file, b("name"), b("path"), b("text"), b("mtime")),
                "/api/agent/skill/file/save": lambda: skills_mod.agent_save(_agent(b("id")), b("group"), b("name"), b("path"), b("text"), b("mtime")),
                "/api/agent/skill/share": lambda: skill_write(pf, lambda: {"names": skills_mod.agent_share(_agent(b("id")), b("group"), b("name"),
                                                                                                           pf.peers.me.get("name") or "")}),
                "/api/skills/export": lambda: skills_mod.export(b("keys")),
                "/api/chat/seen": lambda: seen_row(pf, b("id"), acct),
                "/api/chat/people": lambda: pf.run(pf.set_people(b("id"), people.me(acct), add=b("add") or [], remove=b("remove") or [])),
                "/api/chat/join": lambda: pf.run(pf.set_people(b("id"), people.me(acct), join=bool(b("accept")))),
                "/api/chat/dismiss": lambda: pf.call(pf.dismiss, b("id")),
                "/api/chat/kb_dir": lambda: pf.call(pf.set_kb_dir, b("id"), b("path"), b("label"), b("count"), b("prompt"), bool(b("remove"))),
                "/api/voice/prepare": lambda: voice.ENGINE.prepare(),
                "/api/voice/polish": lambda: pf.run(voice.polish(str(b("text") or ""), str(b("context") or ""), bool(b("light"))), 120),
                "/api/text": lambda: textapi.handle(pf, body, self._app_of()),   # 应用处理一小段文字（#983）
                "/api/upgrade": lambda: start_upgrade(bool(b("force"))),
                "/api/archive_days": lambda: set_archive_days(str(b("value"))),
                "/api/ctx_tip": lambda: set_ctx_tip(str(b("value"))),
                "/api/ctx_auto": lambda: set_ctx_auto(str(b("value"))),
                "/api/ctx_idle": lambda: set_ctx_idle(bool(b("on"))),
                "/api/translate": lambda: set_translate(body, acct),
                "/api/chat/translate": lambda: pf.call(pf.read_again, b("id"), str(b("of") or "")),
                "/api/tags": lambda: pf.call(tags_mod.edit, pf, str(b("op") or ""), b("name"), b("to")),   # 设置里管标签（#880）
                "/api/auto_tags": lambda: tags_mod.set_auto(bool(b("on"))),
                "/api/diary_cards": lambda: set_diary_cards(bool(b("on"))),
                "/api/diary_style": lambda: set_diary_style(str(b("value") or "")),
                # 日记存在哪台电脑（#376）：add / query 是飞书、微信的进程和别的电脑转来的（here），open 在这台上打开日记文件夹
                "/api/diary/add": lambda: pf.diary_write(b("text") or "", b("where") or "", b("at"), b("link"), bool(b("here")),
                                                         diary_files(b("files"))),
                "/api/diary/query": lambda: pf.diary_query(b("op"), body, bool(b("here"))),
                "/api/diary/home": lambda: {"machine": pf.peers.set_diary_home(str(b("machine") or ""))},
                "/api/diary/open": lambda: diary_mod.open_in(b("app")),
                "/api/diary/dir": lambda: diary_mod.set_dir(str(b("path") or "")),   # 换日记文件夹（#745），网页发到存日记的那台
                "/api/board/review_views": lambda: (registry.set_global(review_views=board_mod.clean_views(b("views")), review_prompt=None),
                                                    {"views": board_mod.views(registry.global_config())})[1],
                "/api/doc/reveal": lambda: pf.call(pf.doc_reveal, b("chat"), b("path"), self._owner_view()),
                "/api/doc/open": lambda: pf.call(pf.doc_open, b("chat"), b("path")),
                "/api/doc/save": lambda: pf.call(pf.doc_save, b("chat"), b("path"), b("text"), b("mtime")),
                "/api/app/write": lambda: apps_mod.data_write(b("id"), b("path"), b("text")),
                "/api/app/remove": lambda: apps_mod.data_remove(b("id"), b("path")),
                "/api/app/save": lambda: {"row": apps_mod.save(b("id"), b("coll"), b("rec")), "sig": apps_mod.data_sig(b("id"))},
                "/api/app/del": lambda: {**apps_mod.delete(b("id"), b("coll"), b("rid")), "sig": apps_mod.data_sig(b("id"))},
                "/api/app/rename": lambda: apps_mod.rename(b("id"), b("name")),
                "/api/ws/paths": lambda: pf.ws_paths(b("chat"), b("paths") or [], self._owner_view()),
                "/api/profile/mem/save": lambda: pf.profile_mem("save", b("agent"), b("kind"), b("name"), b("text"), b("mtime")),
                "/api/profile/mem/delete": lambda: pf.profile_mem("delete", b("agent"), "mem", b("name")),
                "/api/ws/reveal": lambda: pf.ws_call(b("chat"), workspace.reveal, b("path") or ""),
                "/api/ws/new": lambda: pf.ws_call(b("chat"), workspace.create, b("path") or "", b("name"), bool(b("dir"))),
                "/api/ws/rename": lambda: pf.ws_call(b("chat"), workspace.rename, b("path") or "", b("name")),
                "/api/ws/move": lambda: pf.ws_call(b("chat"), workspace.move, b("path") or "", b("to") or ""),
                "/api/ws/trash": lambda: pf.ws_call(b("chat"), workspace.trash, b("path") or ""),
                "/api/ws/restore": lambda: pf.ws_call(b("chat"), workspace.restore, b("token"), b("path") or ""),
                "/api/ws/put": lambda: pf.ws_call(b("chat"), workspace.put, os.path.join(registry.pdir(pf.home), "uploads"),
                                                  b("key"), b("path") or "", b("name")),
                "/api/chat/chapter": lambda: pf.call(pf.set_chapter, b("id"), b("key"), b("name")),
                "/api/chat/solo": lambda: pf.call(pf.solo_chat, b("id")),
                "/api/chat/fork": lambda: pf.call(pf.fork_chat, b("id"), b("index"), b("src") or "log", b("at"), b("title"), bool(b("todo")), b("mention")),
                "/api/chat/turn_revert": lambda: pf.turn_call(turnsnap.revert, b("id"), b("turn"), b("files") or None,
                                                              bool(b("force")), bool(b("dry_run"))),
                "/api/chat/rewind_preview": lambda: pf.run(pf.rewind_preview(b("id"), b("index"), b("at")), timeout=90),
                "/api/chat/rewind": lambda: pf.run(pf.rewind_chat(b("id"), b("index"), bool(b("files")), b("at")), timeout=120),
                "/api/peer/task": lambda: pf.run(pf.peer_task(b("chat"), b("agent"), b("prompt") or "", b("title") or "群聊",
                                                              b("kind"), b("of"), b("shown"), b("depth"),
                                                              bool(b("side")), b("of_machine"), b("cfg"))),
                "/api/chat/members": lambda: set_members(pf, b("id"), b("add") or [], b("remove") or []),
                "/api/chat/note": lambda: pf.call(groups_mod.set_note, pf, b("id"), b("text") or ""),
                "/api/chat/free": lambda: pf.call(groups_mod.set_free, pf, b("id"), bool(b("on"))),
                "/api/chat/came_from": lambda: pf.call(pf.set_came_from, b("id"), b("chat"), b("title"), b("who"), b("text")),
                "/api/peer/result": lambda: pf.call(pf.peer_result, b("token") or ""),
                "/api/peer/ask": lambda: owner_peer(self.headers, lambda: pf.run(pf.peer_ask(
                    b("chat"), b("by"), b("to") or [], b("text"), int(b("depth") or 0)))),
                "/api/peer/ask_result": lambda: owner_peer(self.headers, lambda: pf.call(pf.peer_ask_result, str(b("rid") or ""))),
                "/api/peer/awake": lambda: owner_peer(self.headers, lambda: pf.run(pf.mentions.awake_far(
                    str(b("chat") or ""), str(b("sub") or ""), str(b("agent") or ""), str(b("machine") or ""), str(b("token") or "")))),
                "/api/peer/work": lambda: owner_peer(self.headers, lambda: pf.call(pf.mentions.work_far,
                    str(b("chat") or ""), str(b("sub") or ""), str(b("agent") or ""), b("card") or {}, str(b("machine") or ""))),
                "/api/peer/job": lambda: owner_peer(self.headers, lambda: pf.call(jobs.begin_far, pf, body)),
                "/api/peer/job_state": lambda: owner_peer(self.headers, lambda: pf.call(
                    jobs.state, pf, str(b("id") or ""), str(b("chat") or ""))),
                "/api/peer/card": lambda: owner_peer(self.headers, lambda: pf.call(pf.mentions.card_far,
                    str(b("chat") or ""), str(b("sub") or ""), str(b("agent") or ""), b("card") or {}, str(b("machine") or ""))),
                "/api/peer/reply": lambda: owner_peer(self.headers, lambda: pf.call(pf.mentions.reply_far,
                    str(b("chat") or ""), str(b("sub") or ""), str(b("agent") or ""), str(b("key") or ""))),
                "/api/peer/note": lambda: owner_peer(self.headers, lambda: pf.call(pf.mentions.note_far,
                    str(b("chat") or ""), str(b("sub") or ""), str(b("agent") or ""), str(b("text") or ""), str(b("machine") or ""))),
                "/api/agent/pin": lambda: (agents.update(b("id"), pinned=bool(b("on"))), {})[1],
                "/api/chat/multi": lambda: pf.run(multichat.send(pf, body, acct)),
                "/api/chat/mention": lambda: mention(pf, b("id"), b("text") or "", b("to") or [], b("files") or [], acct,
                                                     b("at") or [], free=bool(b("free"))),
                "/api/chat/mention/stop": lambda: {"stopped": pf.run(pf.mentions.stop(b("rid") or ""))},
                "/api/chat/secret": lambda: answer_secret(pf, b("id"), b("password"), b("run"), bool(self.headers.get("X-From-Peer"))),
                "/api/peers/code": lambda: pf.peers.new_code(),
                "/api/peers/remove": lambda: pf.peers.remove(b("id")),
                "/api/peers/leave": lambda: leave_hub(pf),
                "/api/agent/save": lambda: save_agent(pf, b("id"), b("fields") or {}, acct),
                "/api/schedule/save": lambda: pf.call(pf.schedules.save, b("id"), b("fields") or {}, bool(self.headers.get("X-From-Peer"))),
                "/api/schedule/toggle": lambda: pf.call(pf.schedules.toggle, b("id"), b("on")),
                "/api/schedule/seen": lambda: pf.call(pf.schedules.seen, b("id")),
                "/api/schedule/seen_all": lambda: pf.call(pf.schedules.seen_all, my_schedules(pf, acct)),
                "/api/schedule/reply": lambda: pf.call(pf.schedules.reply, b("id"), b("run"), b("text"), people.me(acct), b("quote"), b("to")),
                "/api/schedule/hide": lambda: pf.call(pf.schedules.hide, b("id"), b("run"), b("on") is not False),
                "/api/schedule/star": lambda: pf.call(pf.schedules.star, b("id"), b("run"), bool(b("on"))),
                "/api/chat/todo_card": lambda: (_owner_only(acct), pf.todo_card(b("id"), b("text"), b("tid")))[1],   # /todo 留在对话里的卡片（#746）
                "/api/space/avatar": lambda: space_mod.set_avatar(acct, b("avatar")),
                "/api/space/me": lambda: space_mod.set_me(acct, b("nick"), b("ai")),   # 「我的」（#898）
                "/api/space/star": lambda: space_mod.star(acct, b("item"), b("on") is not False),
                "/api/space/todo/cmd": lambda: space_mod.todo_cmd(acct, b("text"), b("src")),   # /todo 内容（#746）
                "/api/space/todo/add": lambda: space_mod.todo_add(acct, b("text"), b("src"), b("quote")),   # 个人空间（#542）
                "/api/space/todo/set": lambda: space_mod.todo_set(acct, b("id"), b("done"), b("text"), b("defer"), b("branch")),
                "/api/space/todo/del": lambda: space_mod.todo_del(acct, b("id")),
                "/api/space/todo/restore": lambda: space_mod.todo_restore(acct, b("item")),
                "/api/space/todo/chat": lambda: space_mod.todo_chat(acct, b("chat"), bool(b("on")), b("src"), b("text")),   # 对话加到待办（#554）
                "/api/space/note/save": lambda: space_mod.note_save(acct, b("id"), b("title"), b("body")),
                "/api/space/note/del": lambda: space_mod.note_del(acct, b("id")),
                vault.SELECT: lambda: vault.select(acct, body, pf.peers.machines(), pf.peers.forward),
                vault.API: lambda: vault.device(acct, share.root(acct) if acct else None, body),
                "/api/schedule/bring": lambda: pf.call(pf.schedules.bring, b("id"), b("run")),
                "/api/schedule/seen_upto": lambda: pf.call(pf.schedules.seen_upto, b("items"), my_schedules(pf, acct)),
                "/api/schedule/delete": lambda: pf.run(pf.schedules.delete(b("id"))),
                "/api/schedule/run": lambda: pf.call(pf.schedules.run_now, b("id")),
                "/api/schedule/try": lambda: pf.run(pf.schedules.try_once(b("fields") or {}), 60),
                "/api/agent/delete": lambda: delete_agent(pf, b("id")),
                "/api/agent/draft": lambda: pf.run(pf.draft_agent(b("chat")), timeout=120),
                "/api/agent/connect": lambda: connect_agent(b("id"), b("channel")),
                "/api/chat/handoff": lambda: handoff_chat(pf, b("id"), b("channel"), b("fresh")),
                "/api/channel/start": lambda: console.start(b("proc")),
                "/api/channel/stop": lambda: console.stop(b("proc")),
                "/api/channel/restart": lambda: console.restart(b("proc"), bool(b("now"))),
                "/api/channel/disconnect": lambda: console.disconnect(b("path"), b("kind"), b("proc")),
                "/api/global": lambda: save_global(body),
                "/api/remote/allow": lambda: remote_mod.set_allow(b("on")),   # 别的电脑能不能在这台执行命令（#546）
                "/api/remote/exec": lambda: remote_exec(pf, body, self.headers),
                "/api/remote/job": lambda: remote_mod.job(body, self.headers),
                "/api/dev/try": lambda: pf._dev().try_(str(b("what") or "main")),
                "/api/dev/check": lambda: pf._dev().check(b("prs") or []),
                "/api/perf": lambda: (perf.web(b("items"), b("machine")), uselog.record(b("uses"), b("machine"))) and {},   # 功能使用跟着一起报（#533）
                "/api/dev/ship": lambda: pf._dev().ship(b("prs") or [], b("caller"), b("auto")),
                "/api/dev/unship": lambda: pf._dev().unship(b("pr")),                                # 取消还在排队的上线（#1104）
                "/api/dev/resolve": lambda: pf._dev().resolve(b("prs") or []),                       # 有冲突没合上的，一次交给 Agent 处理（#1117）
                "/api/dev/revert": lambda: pf._dev().revert(str(b("key") or "")),        # 撤回已上线的需求（#862）
                "/api/dev/dismiss": lambda: pf._dev().dismiss(str(b("key") or "")),      # 关掉顶部的推送
                "/api/dev/update": lambda: pf._dev().update(bool(b("web"))),
                "/api/pick": lambda: {"path": console.pick_folder()},
                "/api/reveal": lambda: console.reveal(b("path")),
                "/api/fs/mkdir": lambda: devices.mkdir(registry.pdir(pf.home), b("path"), b("name")),
                "/api/fs/rename": lambda: devices.rename(registry.pdir(pf.home), b("path"), b("name")),
                "/api/fs/trash": lambda: devices.trash(registry.pdir(pf.home), b("paths") or []),
                "/api/fs/put": lambda: devices.put(registry.pdir(pf.home), b("key"), b("path"), b("name")),
                "/api/fs/scan": lambda: pf.cleaner.start(),
                "/api/fs/clean": lambda: pf.cleaner.clean(b("paths") or []),
                "/api/fs/ccim/scan": lambda: pf.storage.start(),
                "/api/fs/ccim/clean": lambda: pf.storage.clean(b("names") or [], b("trees") or []),
                "/api/fs/ccim/restore": lambda: pf.storage.restore(b("id") or ""),
                "/api/fs/ccim/snap_limit": lambda: pf.storage.snap_limit(bool(b("on"))),
                "/api/fs/perm": lambda: devices.open_perm(b("key"), bool(b("reveal"))),
                "/api/bases/install": lambda: _bases_call(bases.install, b("base")),
                "/api/bases/login": lambda: _bases_call(bases.open_login, b("base")),
                "/api/bases/start": lambda: _bases_call(bases.start_gateway, b("base")),
                "/api/acp/login": lambda: _acp_login("login_start", b("base")),
                "/api/acp/login/code": lambda: _acp_login("login_code", b("id"), b("code")),
                "/api/acp/login/open": lambda: _acp_login("login_open", b("id")),      # 在这台电脑的浏览器里打开登录页（#734）
                "/api/acp/login/cancel": lambda: _acp_login("login_cancel", b("id")),
            }
            if u.path in routes:
                return self._api(routes[u.path])
            self._send(404, {"error": "not found"})

        def _owner_view(self):
            """这台电脑的主人自己在网页上看（不是访客，也不是接入的应用）：回答里写到的工作目录外的文件也能打开（#1084）。"""
            if self.headers.get("X-From-Peer"):
                return not share.account_of(self.headers) and not appconn.clean_id(self.headers.get("X-App"))
            return not appconn.by_key(self.headers.get("X-CCIM-App"))

        def _app_of(self):
            """哪个应用发来的：本机的看应用凭据，经总控来的由总控写明；都没有是空的。"""
            if self.headers.get("X-From-Peer"):
                return "hub:" + appconn.clean_id(self.headers.get("X-App"))
            return appconn.by_key(self.headers.get("X-CCIM-App")) or ""

        def _upload(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n > UPLOAD_LIMIT:
                self.close_connection = True      # 没读的内容不能留在连接里，当成下一个请求
                raise Problem("文件太大了（最多 100 MB）。")
            from urllib.parse import unquote
            name = re.sub(r"[/\\\x00]", "_", unquote(self.headers.get("X-Name") or "file"))   # 网页那边 encodeURIComponent 过
            d = os.path.join(registry.pdir(pf.home), "uploads")
            os.makedirs(d, exist_ok=True)
            key = os.path.join(d, uuid.uuid4().hex[:10] + "-" + name)
            left = n
            try:
                with open(key, "wb") as f:
                    while left > 0:
                        try:
                            chunk = self.rfile.read(min(left, 1 << 20))
                        except (ConnectionError, TimeoutError):   # 传到一半断了、停住太久（#1130）
                            break
                        if not chunk:
                            break
                        f.write(chunk)
                        left -= len(chunk)
            finally:
                if left > 0:                  # 没传完的不留在磁盘上，这个连接也不再用
                    self.close_connection = True
                    os.remove(key)
            if left > 0:
                raise Problem("文件没传完，再试一次。")
            out = {"key": key, "name": name, "size": n}
            view = viewable_copy(key, name)
            if view:
                out["view"] = view
            return out

        def _voice(self, q):
            n = int(self.headers.get("Content-Length") or 0)
            if n > voice.LIMIT:
                self.close_connection = True
                raise Problem("录音太长了，分几段说。")
            data = self.rfile.read(n)
            if len(data) < n:
                raise Problem("录音没传完，再试一次。")
            if "sid" not in q:
                return voice.ENGINE.transcribe(data)
            try:
                return voice.ENGINE.chunk(q["sid"][0], int(q.get("seq", ["0"])[0]), data, q.get("final", ["0"])[0] == "1")
            except ValueError as e:
                raise Problem(str(e))

        def _file_ok(self, chat, path):
            """只给这个对话记录里出现过的文件：Agent 发出来的、用户发过去的。设备管理里的按它的范围（#100）。"""
            if chat == "@transfer":
                return space_mod.transfer_ok(share.account_of(self.headers), path,
                                             os.path.join(registry.pdir(pf.home), "uploads"))
            if chat == devices.FS_CHAT:
                return devices.allowed_file(path)
            if os.path.isfile(path) and pf.ws_in(chat, path):    # 工作区里的文件（#206）
                return True
            if os.path.isfile(path) and self._owner_view() and pf.ws_outside(chat, path):    # 回答里写到的工作目录外的文件（#1084）
                return True
            return os.path.isfile(path) and any(
                r.get("type") in ("file", "edit") and path in (r.get("path"), r.get("snap"))   # snap：旧版本的留底，下载用
                or r.get("type") in ("user", "diary") and any(f.get("path") == path for f in r.get("files") or [])
                or r.get("type") == "chatlog" and any(x.get("image") == path for x in r.get("items") or [])
                or r.get("type") == "appcard" and path in appcard.paths(r)
                for r in pf.channel.logs.read(chat))

        def _fs_ok(self):
            """设备管理里的文件（chat=@fs）能打开主目录里的任何文件：只给这个网页自己（别的网站嵌进来的不给）。"""
            q = parse_qs(urlparse(self.path).query)
            if (q.get("chat") or [""])[0] != devices.FS_CHAT or self.headers.get("X-From-Peer"):
                return True
            return self.headers.get("Sec-Fetch-Site") in (None, "same-origin", "none")

        def _file(self, chat, path, part="", as_=""):
            if not self._host_ok() or not self._fs_ok():
                return self._send(403, b"forbidden", "text/plain")
            if not self._file_ok(chat, path):
                return self._send(404, b"not found", "text/plain")
            if part:     # Word 预览里的一张图（#495）：地址带着文件的修改时间，可以缓存
                try:
                    data, ctype = docs.docx_part(path, part)
                except docs.Problem:
                    return self._send(404, b"not found", "text/plain")
                return self._send(200, data, ctype, {"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"})
            if as_ == "pdf" and docs.kind(path) == "pptx":    # PPT 转成的 PDF（#651）
                try:
                    pdf = docs.ppt_pdf(path)
                except (docs.Problem, OSError):
                    pdf = None
                if not pdf:
                    return self._send(404, b"not found", "text/plain")
                return filesend.serve_local(self, pdf)
            filesend.serve_local(self, path)

        def _file_part(self, q):
            """别的电脑来取一段（#76）：文件信息 + 这一段。"""
            if not self._guard():
                return
            chat, path = q.get("chat", ""), q.get("path", "")
            if not self._file_ok(chat, path):
                return self._send(404, b"not found", "text/plain")
            try:
                start, n = int(q.get("start") or 0), int(q.get("len") or 0)
            except ValueError:
                return self._send(400, b"bad range", "text/plain")
            self._send(200, filesend.read_part(path, start, n), "application/octet-stream")

        def _events(self):
            if not self._host_ok():
                return self._send(403, b"forbidden", "text/plain")
            q = pf.channel.events.subscribe()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(b": hi\n\n")
                self.wfile.flush()
                while pf.channel.events.alive(q):
                    try:
                        ev = q.get(timeout=15)
                        data = "data: " + json.dumps(ev, ensure_ascii=False) + "\n\n"
                    except queue.Empty:
                        data = ": ping\n\n"           # 保活，也让断开的连接尽快发现
                    self.wfile.write(data.encode())
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                pf.channel.events.unsubscribe(q)
                self.close_connection = True

    return Handler


# ---------- 接口用到的操作 ----------

def check_message(pf, text, files):
    if not (text or "").strip() and not files:
        raise Problem("消息是空的。")
    up = os.path.realpath(os.path.join(registry.pdir(pf.home), "uploads")) + os.sep
    for f in files:
        if not isinstance(f, dict) or not os.path.isfile(f.get("key") or "") or not os.path.realpath(f["key"]).startswith(up):
            raise Problem("文件没传上来，再试一次。")


def diary_of(pf, cid, text, files, acct):
    """/diary 开头的（#363）：记日记，不发给助手。不是的返回 None。"""
    from . import diary as diary_mod
    if diary_mod.parse(text) is None:
        return None
    if acct:
        raise Problem("共享的电脑上不能记日记。")
    return pf.diary(cid, text, files)


def todo_of(pf, cid, text, acct):
    """/todo 内容（#746）：直接加到这台电脑的待办，不交给助手。不是的返回 None。"""
    if not space_mod.TODO_CMD.match(re.sub(r"^(?:>[^\n]*\n)*\s*", "", text or "")):
        return None
    def src():
        c = pf.chats().get(cid) or {}
        return {"chat": cid, "title": c.get("title") or "", "agent": c.get("agent") or ""}
    r = space_mod.todo_cmd(acct, text, None if acct else pf.call(src))
    pf.todo_card(cid, r["item"]["text"], r["item"]["id"])
    return {"ok": True, "chat": cid, **r}


def diary_files(fs):
    """别的电脑转来的日记附件（#394）：[{name, b64}] → [{name, data}]。"""
    try:
        return [{"name": str(f.get("name") or "file"), "data": base64.b64decode(f.get("b64") or "")} for f in fs or []]
    except (ValueError, AttributeError):
        raise Problem("日记的附件没传完整，再试一次。")


def slash_skills(q, acct):
    from . import slash
    a = agents.get(q.get("agent")) if q.get("agent") else None
    return slash.listing(os.path.expanduser(q.get("dir") or ""), a, acct or (a or {}).get("account"))


def slash_builtin(q):
    from . import slash
    return slash.builtins(os.path.expanduser(q.get("dir") or ""))


async def usage_report(d, base=None):
    from . import usage
    if base == "codex":
        return await asyncio.to_thread(usage.codex_report)
    d = os.path.expanduser(d)
    return await usage.report(d if d and os.path.isdir(d) else os.path.expanduser("~"))


def chat_detail(pf, cid, acct=None):
    """对话内容。被邀请进群、还没同意的（#419）：只给邀请，不给记录。被拉进群的人带上自己是什么身份。"""
    if cid and not cid.startswith("x:") and people.root(pf, cid) in people.visible_map(pf):
        who = people.me(acct)
        st = people.state_of(pf, cid, who)
        mine = {} if st == "creator" else {"sides": None}   # 侧边对话只有建群的人能看（#1178）
        if st == "invited":
            p = next((p for p in people.people(pf, cid) if p["id"] == who), {})
            return dict(pf.chat_view(cid), **mine, log=[], chapters={}, rewind=[], progress=None, sub_progress={},
                        invite={"by": people.name_of(p.get("by") or people.OWNER)}, people_role=st,
                        people_view=dict(people.view(pf, cid, who), people=[]))
        return dict(pf.chat_detail(cid), **mine, people_role=st, people_view=people.view(pf, cid, who))
    return pf.chat_detail(cid)


def side_new(pf, cid, fresh, acct=None):
    """开侧边对话，顺带它的内容（#490）：网页不用再取一次。"""
    sid = pf.run(pf.side_chat(cid, fresh))
    return {"id": sid, "chat": chat_detail(pf, sid, acct)}


def sides_of(pf, cid, detail=False, acct=None):
    """侧边对话列表；cur 是点开先看哪个：等批准的、有新回答的，都没有就是最后开的（#1178）。
    detail 时顺带它的内容（#490：网页空闲时先取好，点开直接显示）。"""
    r = pf.sides(cid)
    if r["open"]:
        r["cur"] = next((x["id"] for st in ("ask", "new", None) for x in reversed(r["open"]) if st in (None, x["state"])), None)
    if detail and r["open"]:
        try:
            r["detail"] = chat_detail(pf, r["cur"], acct)
        except Problem:
            pass
    return r


def owner_peer(headers, fn):
    """只接主人自己的别的电脑转来的（#593）。"""
    if not headers.get("X-From-Peer") or headers.get("X-Account"):
        raise Problem("只接受主人自己的电脑转来的请求。")
    return fn()


def my_schedules(pf, acct):
    return [sid for sid, s in pf.schedules.all().items() if share.of_schedule(pf, dict(s, id=sid)) == acct]


def space_group(m):
    """个人空间里建的群（#1097）：没 @ 谁的话只记进群里，谁也不回，@ 到谁谁回。"""
    return bool(m.get("space_chat") and (m.get("members") or m.get("space_icon") is not None) and not m.get("mention_of"))


def fwd_of(fwd):
    """个人空间里转发来的消息（#1147）：出处（哪个群或单聊、谁说的），显示在气泡上，也告诉员工。不是转发返回 None。"""
    if not isinstance(fwd, dict):
        return None
    where, who = str(fwd.get("where") or "").strip()[:60], str(fwd.get("who") or "").strip()[:40]
    return {"where": where, "who": who} if where or who else None


def send(pf, cid, text, files, ctx=None, refs=None, acct=None, call=False, at=(), from_chat=None, hidden=None, mark=None,
         typed=False, fwd=None):
    came = time.time()
    if from_chat:                             # 别的对话里的 Agent 发来的（#586）：署名显示，不当成用户说的
        if not isinstance(from_chat, str):
            raise Problem("from_chat 要写对话编号。")
        if files:
            raise Problem("带 from_chat 时只能发文字。")
        check_message(pf, text, [])
        pf.call(pf.message_from, from_chat, cid, text, acct)
        return {"ok": True, "chat": cid}
    check_message(pf, text, files)
    d = diary_of(pf, cid, text, files, acct)
    if d:
        return d
    t = todo_of(pf, cid, text, acct)
    if t:
        return t
    at = [a for a in at if isinstance(a, str)][:20]
    m = pf.meta(cid)
    if m.get("mention_of") and not m.get("side_at"):   # 群成员的会话只属于群聊（#873）：私聊它就分叉出独立对话，网页跳过去
        cid = pf.call(pf.split_sub, cid)
    f = fwd_of(fwd)
    if f:                                     # 转发来的（#1147）：引用部分是转发的原文，后面是用户的留言
        mark = {**(mark or {}), "fwd": f}
        src = "、".join(x for x in (f["where"], f"{f['who']}说的" if f["who"] else "") if x)
        note = f"（上面引用的是用户转发给你的一条消息，出自{src}；引用后面如果还有话，是用户的留言。）"
        hidden = f"{hidden}\n\n{note}" if hidden else note
    # typed：网页上用户自己在输入框里发的。定时任务、上线卡片等也走这里，它们不受个人空间群「没 @ 不回」的约束
    hush = typed and space_group(m)
    coro = pf.send(cid, (text or "").strip(), files, ctx=ctx, refs=refs, who=people.me(acct), call=call, at=at,
                   hidden=hidden, mark=mark, hush=hush, came=came)
    if drain.closed(pf.home):                 # 正要重启：存好了才说收到，没存好就照实报错（#1170）
        fut = asyncio.run_coroutine_threadsafe(coro, pf.loop)
        try:
            fut.result(20)
        except TimeoutError:
            fut.cancel()                      # 已经要告诉对方没成：别在后面又悄悄存下、做了
            raise Problem("ccim 正在重启，过几秒再试。")
    else:
        pf.bg(coro, mail=True)
    return {"ok": True, "chat": cid}


def ship_back(pf, cid, mid, note, acct):
    """上线确认卡片上的「打回」（#1073）：只有电脑主人能点。"""
    if acct or not pf.dev:
        raise Problem("这里不能打回。")
    from . import shipcard
    return shipcard.back(pf, cid, mid, str(note))


def set_members(pf, cid, add, remove):
    from . import groups
    if add and pf.meta(cid).get("mention_of"):
        cid = pf.call(pf.split_sub, cid)
    return {"members": pf.call(groups.set_members, pf, cid, add, remove), "chat": cid}


def answer_secret(pf, sid, password, run, from_peer=False):
    from . import admin
    if run == "dialog":                       # 在另一台电脑上看：在这台 Mac 上弹系统授权窗口
        password = admin.DIALOG
    elif run and from_peer:
        raise Problem("开机密码只能在这台电脑自己的网页里输。")
    elif run and not password:
        raise Problem("先输入开机密码。")
    if not pf.channel.answer_secret(sid or "", password if run else None):
        raise Problem("这张卡片已经处理过或作废了。")
    return {}


def list_dirs(path, top=None):
    """网页里选另一台电脑上的文件夹：列出子文件夹。top：共享电脑上的访客只能在它的专属文件夹里选（#154）。"""
    home = top or os.path.expanduser("~")
    d = os.path.realpath(os.path.expanduser(path or "~"))
    if top and not share.inside(d, top):
        d = top
    if not os.path.isdir(d):
        raise Problem("找不到这个文件夹。")
    try:
        names = sorted(n for n in os.listdir(d) if not n.startswith(".") and os.path.isdir(os.path.join(d, n)))
    except PermissionError:
        raise Problem("没有权限打开这个文件夹。")
    return {"path": d, "parent": os.path.dirname(d) if d != "/" and d != top else None, "home": home, "dirs": names[:500]}


def _agent(aid):
    a = agents.get(aid or "")
    if not a:
        raise Problem("找不到这个 Agent。")
    return a


def skill_write(pf, fn, *args):
    """改了平台 Skill：叫别的电脑马上来同步，网页刷新。"""
    r = fn(*args)
    skills_mod.changed()
    return r if isinstance(r, dict) else {"result": r}


def install_skill(pf, body):
    if body.get("url"):
        names = skills_mod.install_github(body["url"])
    elif body.get("key"):
        names = skills_mod.install_upload(body["key"], registry.pdir(pf.home), body.get("name") or "")
    elif body.get("local"):
        names = skills_mod.import_local(body["local"], pf.peers.me.get("name") or "", pf.peers.me.get("id") or "")
    else:
        raise Problem("选一个来源。")
    return {"names": names}


class Busy(Problem):
    """就要重启，接不了这件事：对方过几秒再试。"""
    status = 503


def taken(pf, why):
    """接一件存不下来、只能现在做的事（别的电脑派来的任务、@、命令）之前叫，在主循环里：正要重启就放开接着等；
    已经被认领、放不开了就不接，照实让对方再试。"""
    gate = drain.of(pf.home)
    if gate and not gate.release(why):
        raise Busy("ccim 正在重启，过几秒再试。")


def remote_exec(pf, body, headers):
    key = uuid.uuid4().hex
    pf.call(taken, pf, "要执行别的电脑的命令")
    pf.remote_runs[key] = " ".join(x for x in (str(body.get("from") or "")[:30], str(body.get("by") or "")[:30]) if x) or "别的电脑"
    try:
        return remote_mod.execute(body, headers)
    finally:
        pf.remote_runs.pop(key, None)


def leave_hub(pf):
    pf.peers.leave()
    from . import runtime
    runtime.schedule_restart(pf.home, delay=2)
    return {}


def mention(pf, cid, text, to, files, acct=None, at=(), free=False):
    check_message(pf, text, files)
    d = diary_of(pf, cid, text, files, acct)
    if d:
        return d
    t = todo_of(pf, cid, text, acct)
    if t:
        return t
    if pf.meta(cid).get("mention_of"):
        cid = pf.call(pf.split_sub, cid)
    m = pf.meta(cid)
    at = [a for a in at if isinstance(a, str)][:20]
    who = people.me(acct)
    crowd = cid in people.visible_map(pf)
    person = pf.call(people.label, pf, cid, who) if crowd else None
    from . import groups
    owner = m.get("agent") or (groups.MAIN if "temp" in m else None)
    main = bool(owner and owner in to)
    others = [a for a in to if a != owner]
    outs = []
    if m.get("agent") and not m.get("side_of"):   # 点了不在群里的（#957）：不拉人、不发给它，交给群主看要不要找
        outs = [a for a in others if a not in groups.members(m) and (agents.get(a) or pf.peers.agent_home(a))]
        others = [a for a in others if a in groups.members(m)]
    if outs:
        from . import commands
        body = re.sub(r"^(?:>[^\n]*(?:\n|$))*\s*", "", text or "")
        if commands.ours(body) or re.match(r"/worktree(?:\s|$)", body, re.I):
            raise Problem(f"「{pf.mentions._agent_name(outs[0])}」不在这个对话里，先把它拉进来，才能对它用命令。")
        if not others:
            return send(pf, cid, text, files, acct=acct, call=crowd, at=at,
                        mark={"at_out": outs, **({"at_main": True} if main else {})}, hidden=pf.mentions.outside_note(m, outs, also=main))
    free = bool(free and space_group(m) and m.get("free_talk") and main and others)   # 自由讨论（#1102）：网页把群主和成员都放进 to
    if main and not others and not free:   # 只 @ 了这个对话本来的 Agent：就是和它说话（#811）
        return send(pf, cid, text, files, acct=acct, call=crowd, at=at)
    quiet = crowd and not main and not outs and pf.call(people.quiet, pf, cid)    # 主 Agent 没被 @：下次轮到它时带上这句
    mark = {"at_out": outs, **({} if main else {"call_auto": True})} if outs else None
    out = dict(pf.run(pf.mentions.send(cid, (text or "").strip(), others, files, person=person,
                                      quiet=quiet, call_main=main or bool(outs), mark=mark, outside=outs, free=free)),
               chat=cid)
    if crowd:
        pf.call(people.ping, pf, cid, at)
    return out


def _busy_of(a, paths=None):
    """这个 Agent 在各处（网页、飞书、微信）有没有在干活，在干什么。"""
    from . import web as console
    rows = []
    if paths is None:
        paths = agents.linked_paths(a["id"])
    for kind, proc, path in paths:
        rows += [c for c in console._all_chats(proc) if c.get("busy")]
    return rows


def title_text(text):
    """用户的话当标题：网页的引用（> 开头的行）拼在最前面，有正文用正文，只有引用就用引用的字。"""
    body = re.sub(r"^(?:>[^\n]*(?:\n|$))*", "", text or "").strip()
    return " ".join((body or re.sub(r"^>\s?", "", text or "", flags=re.M)).split())


def schedule_list(pf, acct, q):
    """vault：只要写进这个仓库或在这个仓库里建的（#847）。ver：和现在的版本号一样就只回 {ver, same}，不给全量。"""
    ver = pf.call(pf.schedules.version)
    if q.get("ver") and q["ver"] == ver:
        return {"ver": ver, "same": True}
    rows = [x for x in pf.call(pf.schedules.summary) if share.of_schedule(pf, x) == acct]
    if q.get("vault"):
        v = os.path.normpath(q["vault"])
        rows = [x for x in rows if v in ((x.get("dest") or {}).get("vault"), (x.get("origin") or {}).get("vault"))]
    return {"schedules": rows, "ver": ver}


def agent_view(pf, aid, detail=False, activity=None, *, settings=None):
    from . import web as console
    a = settings.agent(aid) if settings else agents.get(aid)
    if not a:
        raise Problem("找不到这个 Agent。")
    if activity is None:
        activity = pf.store.activity()
    last, busy, doing = activity.get(aid, ("", False, None))
    paths = agents.linked_paths(aid)
    if not busy:
        external = _busy_of(a, paths)
        if external:
            busy, doing = True, (external[0].get("steps") or [None])[-1]
    chans = []
    seen = set()
    for kind, proc, path in paths:
        for ch in console._channels(path):
            if ch["proc"] not in seen and ((kind == "feishu" and ch["kind"] != "weixin") or (kind == "weixin" and ch["kind"] == "weixin")):
                seen.add(ch["proc"])
                chans.append(dict(ch, path=path))
    cwd = agents.cwd(a)
    defaults = settings.model if settings else _defaults
    view = {**a, "cwd": cwd, "busy": busy, "doing": doing,
            "channels": chans, "defaults": dict(zip(("model", "effort"), defaults(a.get("base") or "claude", cwd)))}
    external_chats = settings.channel_chats(cwd) if settings else registry.all_chats(cwd)
    view["last_active"] = max([last] + [c.get("last_active") or "" for _, _, c in external_chats]) or None
    if detail:
        view["chats"] = _agent_chats(pf, aid, settings) + pf.external_chats(aid, terminal=True)
        view["chats"].sort(key=lambda r: r.get("last_active") or "", reverse=True)
    return view


def far_group(m):
    """群成员的子会话、群在别的电脑上（#593）：返回群所在的电脑编号，不然 None。侧边对话里被 @ 的不算。"""
    if m.get("mention_of") and m.get("remote_project") and m.get("mention_machine") and not m.get("side_at"):
        return m["mention_machine"]
    return None


def _listed_member(pf, cid, m, summ=None):
    return bool(m.get("side_at"))             # 群成员的子会话不再列（#873）：私聊是分叉出来的独立对话


def _dispatched_by(chats, c):
    """谁派的这个任务对话（#888）。以前没记的：派出的对话（或它的侧边对话）里有这个 Agent 被 @ 的子对话，
    就是它被 @ 后自己开的；不然算派出那个对话的 Agent。"""
    if c.get("dispatched_by"):
        return c["dispatched_by"]
    src, ag = c.get("dispatched_from"), c.get("agent")
    for m in chats.values():
        o = m.get("mention_of")
        if o and m.get("agent") == ag and (o == src or (chats.get(o) or {}).get("side_of") == src):
            return ag
    return (chats.get(src) or {}).get("agent")


def _agent_chats(pf, aid, settings=None):
    """Agent 页左边列表里它的网页对话。它当群主的群聊就是它自己的对话；只是成员的不列它在群里的子会话（#873，
    私聊是分叉出来的独立对话），侧边对话里被 @ 的照旧列，标题用群名（自己改过名的用自己的），带 member。"""
    rows, chats = [], pf.chats_view()
    settings = settings or pf.ViewSettings()  # 几百行共用一份（#1195）：每行新建一份，就每行都把全部对话翻一遍找侧边对话
    for cid, c in chats.items():
        if c.get("agent") != aid:
            if c.get("dispatched_from") and (chats.get(c["dispatched_from"]) or {}).get("agent") == aid \
                    and not (chats.get(c["dispatched_from"]) or {}).get("mention_of") and _dispatched_by(chats, c) == aid:
                rows.append(dict(pf.chat_view(cid, settings=settings), task_of=aid))   # 它派给别的 Agent 的任务对话（#586）：挂在派出的对话下面；
                                                                    # 群里被 @ 的成员自己开的不算（#888）
            continue
        if pf._blank_app(("", cid, c, None)) or c.get("bg_task") or board_mod.retired(c):   # 一人公司（已下线）留下的固定窗口不列
            continue
        if c.get("mention_of") and not _listed_member(pf, cid, c):
            continue
        v = pf.chat_view(cid, settings=settings)
        if c.get("mention_of"):               # 子对话自己改过名的用自己的名字（#409 第二轮），没改过的用群名
            v.update(member=True, title=v["title"] if c.get("title_set") else v["group"]["title"])
        rows.append(v)
    return rows


def agent_recent(pf, aid, acct=None, n=5, at=None):
    """头像卡片（#298、#307）：这个 Agent 最近的任务。它自己的对话、在别的对话里被 @ 时做的那份（子对话，#409），
    再加飞书、微信里的；不含归档。{rows, total}，被 @ 的那份带 of（在哪个对话里）。
    at：网页正看着的对话，它在这里的子对话排第一条，带 here（#409）。"""
    if not agents.get(aid):
        raise Problem("找不到这个 Agent。")
    ok, chats, picks = share.chat_filter(pf, acct), pf.chats(), []
    for cid, m in chats.items():
        if m.get("archived") or not ok(cid, m.get("agent")):
            continue
        if m.get("agent") == aid and m.get("mention_of"):
            if m["mention_of"] == at or _listed_member(pf, cid, m):
                picks.append((m.get("last_active") or "", cid, m["mention_of"]))
        elif board_mod.top_level(m, cid) and m.get("agent") == aid:
            picks.append((m.get("last_active") or "", cid, None))
    ext = [r for r in pf.external_chats(aid) if ok(r["id"], aid) and not r.get("archived")]
    picks += [(r.get("last_active") or "", r["id"], r) for r in ext]
    picks.sort(key=lambda t: t[0], reverse=True)
    picks.sort(key=lambda t: not (at and t[2] == at))
    rows = []
    for _, cid, x in picks[:n]:
        if isinstance(x, dict):
            rows.append(x)
            continue
        r = pf.chat_view(cid)
        if x:
            r["of"] = {"id": x, "title": (chats.get(x) or {}).get("title") or "对话"}
            r.update(member=True, title=r["title"] if (chats.get(cid) or {}).get("title_set") else r["group"]["title"], here=x == at)
        rows.append(r)
    return {"rows": rows, "total": len(picks)}


HAVE_MAX = 5000


def head_diff(pf, acct, have):
    """have：编号列表，或它的 JSON（GET 参数）。在请求线程的快照里算，不占主循环。"""
    if isinstance(have, str):
        try:
            have = json.loads(have)
        except ValueError:
            have = None
    if not isinstance(have, list) or len(have) > HAVE_MAX:
        raise Problem("参数不对。")
    with registry.snapshot(), perf.part("head"):
        return pf.chat_head_diff(have, acct)


def with_head(pf, acct, have, out):
    """改列表的操作做完后（out 是它的结果），网页带了 have 就把列表首页的变化放进 head。"""
    if not isinstance(have, list):
        return out
    return dict(out or {}, head=head_diff(pf, acct, have))


def seen_row(pf, cid, acct):
    """标已读，返回改后的那一行（#789）：未读、待处理标记按这个人自己看到哪算。行在请求线程里取，不占主循环。"""
    pf.call(pf.people_seen, cid, acct)
    with registry.snapshot():
        if not isinstance(cid, str) or cid not in pf.chats():
            return {}
        return share.mark_people(pf, [pf.chat_view(cid)], acct)[0]


def _json_response(view):
    return json.dumps(view, ensure_ascii=False, separators=(",", ":")).encode()


def tasks_response(pf, acct, limit, detail=False):
    """给应用的任务（#1037）：桌面助理这类应用一收到推送就来拉，几个 Agent 同时干活时来得很密。
    挑行、排序、等你处理的那些行同时到的只算一次、没改动就接着用（跟着推送和改动作废，同 /api/board）；
    在干活的那几行每次现取，进度推送不作废这份结果，正在做哪一步不能用旧的。"""
    keep = lambda cid: share.owner_map(pf).get(cid) == acct
    pick = pf.shared.get(("tasks", acct, limit), lambda: _snapshot(lambda: board_mod.task_pick(pf, acct, limit)))
    with registry.snapshot():
        return board_mod.tasks(pf, keep, limit, pick=pick, detail=detail)


def _wait_page(q):
    """/api/board 带 wait（排法）的是认分页的网页（#1112）：(排法, 显示法)；不带的（旧网页）照旧给全部整行。"""
    if q.get("wait") not in board_mod.WAIT_ORDERS:
        return None
    return q["wait"], q.get("view") if q.get("view") in board_mod.WAIT_VIEWS else "agent"


def board_response(pf, acct, page=None):
    """看板只通过 HTTP 返回。在 Shared 内完成编码，多个页面复用同一份字节。"""
    with registry.snapshot():
        view = board_mod.stats(pf, lambda cid: share.owner_map(pf).get(cid) == acct, acct is None, acct, page)
    with perf.part("json"):
        return _json_response(view)


def shared_state(pf, acct, local, *, encoded=False):
    """本机网页和总控转来的 local=1 共用同一份本机状态。合并结果跟着这份状态一起过期。"""
    view, derived, encode_lock = pf.shared.get(("state", acct), lambda: (state(pf, acct), {}, threading.Lock()))
    # 不在 Shared 计算本机状态时等其他电脑，否则互相询问会卡住。merged_state 复制各行后再标电脑。
    merged = not local and not acct
    if merged:
        with perf.part("merge"), pf._merge_lock:
            if "merged" not in derived:
                derived["merged"] = pf.peers.merged_state(view)
                pf.merged_last = time.time(), derived["merged"]
            view = derived["merged"]
    if not encoded:
        return view
    # 只在同一个账号、同一代结果内共享，不能用合并锁挡住 local=1。
    key = "merged_json" if merged else "local_json"
    with perf.part("json"), encode_lock:
        if key not in derived:
            derived[key] = _json_response(view)
        return derived[key]


DESK_APP = "ccim-pocket"                     # 桌面助理（Mac 上的悬浮球）登记的应用编号


def state(pf, acct=None):
    """acct：共享电脑上访客的账号，只给它自己的；主人（None）看不到访客的（#154）。"""
    from . import upgrade
    part = perf.part                          # 每块花多久记进这条请求的性能记录（#783）
    with part("chats"):
        settings = pf.ViewSettings()
        chats, more = pf.chat_head(acct, settings=settings)
    with part("activity"):
        activity = pf.store.activity()
    with part("ccim"):
        version = dict(upgrade.status(lazy=True), **({"dev": pf.dev.badge(), "notices": pf.dev.notices(),
                                                      "ships": pf.dev.ships(), "pr_states": pf.dev.pr_states(),
                                                      "restart_wait": pf.dev.restart_wait()} if pf.dev else {}))
        version["desk"] = pf.desk_on()       # 桌面助理开着：网页顶部不显示上线推送（#1048）
    with part("agents"):
        agent_rows = [agent_view(pf, aid, activity=activity, settings=settings) for aid in agents.all_agents()]
    with part("schedules"):
        schedule_rows = pf.schedules.summary()
    with part("defaults"):
        model_defaults = {"claude": settings.model("claude", os.path.expanduser("~")),
                          "codex": settings.model("codex", os.path.expanduser("~"))}
    with part("bases"):                       # 底座装没装、配好没有；哪种系统（#522）
        codex, dsh, perms, base_status, os_kind = pf.sysview.get(wait=False)
    with part("models"):
        model_list = models_now()
        from . import models
        model_efforts = {"codex": models.codex_levels()}    # Codex 每个模型能选的思考深度（#1049）
    with part("filter"):
        return share.filter_state(pf, {
            "ccim": version,
            "agents": agent_rows,
            "chats": chats, "chat_more": more,
            "schedules": schedule_rows,
            "owner_name": people.owner_name(),    # 这台电脑主人的名字：网页上没有账号名时拿它当「当前账号」
            "global": settings.config, "defaults": model_defaults,
            "codex": codex, "dsh": dsh, "home": os.path.expanduser("~"), "perms": perms,
            "bases": base_status, "os": os_kind,
            "caps": ["side_at", "far_work", jobs.CAP],      # 别的电脑看这台支持什么（side_at：侧边对话里被 @，#290；far_work：别的电脑上的群成员开任务，#875）
            "models": model_list, "efforts": model_efforts}, acct)


def _new_reply(pf, cid):
    return {"id": cid, "agent": (pf.chats().get(cid) or {}).get("agent")}


def models_now():
    from . import models
    return {"claude": models.claude(), "codex": models.codex()}


def save_agent(pf, aid, fields, acct=None):
    if not acct:                              # 账号只在访客新建时由 share.check 定
        fields.pop("account", None)
    src = None if aid else fields.pop("from_chat", None)
    fields.pop("from_chat", None)
    if src:                                   # 临时对话保存为 Agent（#318）：底座跟对话一致，否则会话接不上
        base, path, chosen = pf.call(pf.adoptable, src)
        fields["base"] = base
        if not fields.get("dir") and not chosen:
            fields["dir"] = path              # 没选过目录：它的临时目录就是 Agent 的工作目录，做出来的文件都在
            os.makedirs(path, exist_ok=True)
    if fields.get("base") == "codex":
        from . import web as console
        if not console._codex():
            raise Problem("这台电脑上还没装 Codex。装好 ChatGPT 桌面版后再选。")
    if fields.get("effort") == "persistent":       # 持续工作只在单个对话里选（#1049）
        raise Problem("持续工作只能在对话里单独选，不能设成默认。")
    if fields.get("base") == "dsh" and not dsh_status()["ready"]:
        raise Problem("这台电脑上还没装 DeepSeek Harness。")
    if fields.get("base") in registry.ACP_BASES:
        from . import web as console
        console._acp_ok(fields["base"])
    if fields.get("dir"):
        d = os.path.realpath(os.path.expanduser(fields["dir"].strip()))
        if not os.path.isdir(d):
            raise Problem("找不到这个工作目录。")
        if d == "/":
            raise Problem("工作目录不能是整个硬盘，选一个具体的文件夹。")
        if d == os.path.realpath(os.path.expanduser("~")) and not fields.get("confirmed"):
            return {"confirm": "home"}        # 主目录：网页上说明影响，用户确认后再带 confirmed 保存（#50）
    apply = fields.pop("apply", None)
    if aid:
        before = agents.get(aid) or {}
        new = agents.clean(fields)
        keys = [] if new.get("base", before.get("base")) != before.get("base") else \
            [k for k in ("model", "effort") if k in new and new[k] != before.get(k)]
        old_dir = agents.cwd(before)
        moved = "dir" in new and (new["dir"] or None) != (before.get("dir") or None)
        dir_ok = fields.pop("dir_ok", None)
        n = len(pf.call(pf.agent_chats, aid)) if moved and not dir_ok else 0
        if n:                                 # 换目录：告诉用户聊过的对话还在原来的目录（#387）
            return {"confirm": "dir", "count": n, "dir": old_dir}
        n = len(pf.call(pf.agent_chats, aid, keys, True)) if keys and apply not in ("live", "new") else 0
        if n:
            return {"confirm": "apply", "count": n}   # 网页上选用不用到已开的对话（#387）
        if moved:
            pf.call(pf.keep_dir, aid, old_dir)
        if keys:
            agents.mark_apply(aid, "new" if apply == "new" else "live")   # 先写，飞书、微信看到新设置时就知道怎么办
        a = agents.update(aid, **fields)
        if keys:
            pf.call(pf.apply_agent, aid, keys, before, apply != "new")
        if bool(a.get("chrome")) != bool(before.get("chrome")) or (a.get("role") or "") != (before.get("role") or ""):
            pf.call(pf.relaunch_agent, aid)
        if a.get("mate") and not before.get("mate"):
            pf.call(pf.mate_chat, aid)
    else:
        a = agents.create(**fields)
        if src:
            pf.run(pf.adopt_chat(src, a["id"]))
    return {"id": a["id"], "chat": src}


def delete_agent(pf, aid):
    from . import web as console
    a = agents.get(aid)
    if not a:
        return {}
    if any(c.get("agent") == aid and c.get("busy") for c in pf.chats().values()):
        raise Problem("它还在干活，先停下再删。")
    for kind, proc, path in agents.linked_paths(aid):
        console.disconnect(path, kind, proc)
    agents.remove(aid)
    return {}


def connect_agent(aid, channel):
    """给 Agent 接飞书或微信：扫码（复用控制台的接入流程），接好后把登记关联到这个 Agent。"""
    from . import web as console
    a = agents.get(aid)
    if not a:
        raise Problem("找不到这个 Agent。")
    path = agents.cwd(a)
    if channel == "feishu" and registry.get(path) and registry.get(path).get("agent_id") not in (None, aid):
        other = agents.get(registry.get(path)["agent_id"])
        raise Problem(f"这个工作目录的飞书机器人已经给了「{(other or {}).get('name', '另一个 Agent')}」。")
    job = console.connect(path, channel, a.get("base") or "claude", confirmed=True)
    if job.get("id") in console.JOBS:
        console.JOBS[job["id"]].agent_id = aid
    return job


def handoff_chat(pf, cid, kind, fresh=False):
    """网页对话转到这个 Agent 的微信 / 飞书私聊接着聊（#212）。渠道没在跑就先启动。"""
    from . import daemon, handoff
    from . import web as console
    prep = pf.call(pf.handoff_prep, cid, kind)
    if prep.get("need_connect"):
        return prep
    proc, label = prep["proc"], "微信" if kind == "weixin" else "飞书"
    started = not daemon.running(proc)
    if started:
        console.start(proc)
    elif kind == "weixin" and "weixin-handoff" not in (registry.read_state(proc).get("caps") or []):
        raise Problem("微信那边要先重启一下：在 Agent 设置里点微信的「重启」，再转。")
    res = handoff.request(proc, dict(prep["req"], fresh=bool(fresh)), timeout=90 if started else 30)
    if not res.get("ok"):
        raise Problem(f"没转过去：{res.get('error') or '没有响应'}")
    where = "微信" if kind == "weixin" else f"飞书「{(registry.get(proc) or {}).get('bot_name') or '机器人'}」"
    pf.call(pf.handoff_note, cid, label)
    return {"ok": True, "where": where, "label": label}


def start_upgrade(force):
    """网页上点了升级（#37）：手头的对话做完才重启，不用先问；force 是不等了（#1170）。"""
    from . import upgrade
    try:
        return {"job": upgrade.start(force)}
    except ValueError as e:
        raise Problem(str(e))


def archive_days(config=None):
    """已完成的对话多少天没有新消息就清理；0 = 不清理。"""
    v = (registry.global_config() if config is None else config).get("archive_days") or "30"
    return 0 if v == "never" else int(v) if str(v).isdigit() else 30


def turn_times(pf, days):
    """开发页「对话启动」（#1164）：最慢的几次带上对话现在的标题，删掉了的没有。"""
    out, view = perf.turns(days), pf.chats_view()
    for r in out["slowest"]:
        m = view.get(r.get("chat"))
        r["title"] = (m.get("title") or "新对话") if m else None
        r["open"] = (m.get("mention_of") or r["chat"]) if m else None
        r["agent_name"] = (agents.get(r.get("agent")) or {}).get("name") if r.get("agent") else None
    return out


def delete_at(m, days):
    """已完成的对话什么时候清理（时间戳）：标完成时、最后一条消息，取晚的那个，再过 days 天。没标完成或不清理返回 None。"""
    if not days or not m.get("archived"):
        return None
    last = 0
    if m.get("last_active"):
        try:
            last = time.mktime(time.strptime(m["last_active"][:19], "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            pass
    return max(m.get("archived_at") or time.time(), last) + days * 86400


SIDE_TABS = 3                                                    # 侧边对话同时开着的标签，默认几个（#476）


def set_side_tabs(v):
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise Problem("没有这个选项。")
    if not 1 <= n <= 8:
        raise Problem("没有这个选项。")
    registry.set_global(side_tabs=None if n == SIDE_TABS else n)
    return {"side_tabs": n}


def set_diary_cards(on):
    """聊天里显示不显示日记卡片（#363），默认显示；只影响网页上的显示，日记照记。"""
    registry.set_global(diary_cards=None if on else "off")
    return {"diary_cards": on}


DIARY_STYLES = ("note", "paper")   # 不在里面的都按默认的卡片（#378）


def set_diary_style(v):
    """聊天里日记卡片的样式（#378）：卡片（默认）、便签、横线纸。"""
    v = v if v in DIARY_STYLES else None
    registry.set_global(diary_style=v)
    return {"diary_style": v}


POCKET = {"on": True}


def pocket_settings():
    """右下角助理的设置（#294）：只有开不开。以前存过的默认底座、模型、思考深度不再用（#1013）。"""
    g = registry.global_config().get("pocket") or {}
    return {**POCKET, **{k: g[k] for k in POCKET if k in g}}


def set_pocket(body):
    s = pocket_settings()
    if "on" in body:
        s["on"] = bool(body["on"])
    registry.set_global(pocket=s)
    return {"pocket": s}


def set_translate(body, acct=None):
    """中英翻译（#966）：开关、只看中文还是中英对照、对哪些底座生效。访客改的只管它自己的对话。"""
    try:
        return translate.save(body, acct)
    except ValueError as e:
        raise Problem(str(e))


CTX_TIPS = ("20", "40", "60", "80", "off")


def set_ctx_tip(v):
    """上下文到多少万 token 提示开新对话（#686），off = 不提示。"""
    if v not in CTX_TIPS:
        raise Problem("没有这个选项。")
    registry.set_global(ctx_tip=v)
    return {"ctx_tip": v}


CTX_AUTOS = ("auto", "20", "30", "60", "off")


def set_ctx_auto(v):
    """上下文到多少万 token 自动压缩（#686），auto = 跟着 Claude Code 自己的，off = 快满时才压。会话下次连上时生效。"""
    if v not in CTX_AUTOS:
        raise Problem("没有这个选项。")
    registry.set_global(ctx_auto=v)
    return {"ctx_auto": v}


def set_ctx_idle(on):
    """长对话空闲时先压缩好（#686）。"""
    v = "on" if on else "off"
    registry.set_global(ctx_idle=v)
    return {"ctx_idle": v}


def set_archive_days(v):
    if v not in ("7", "30", "90", "never"):
        raise Problem("没有这个选项。")
    registry.set_global(archive_days=v)
    return {"archive_days": v}


def _bases_call(fn, base):
    try:
        return fn(str(base or ""))
    except ValueError as e:
        raise Problem(str(e))


def _acp_login(fn, *args):
    from . import acp
    try:
        return getattr(acp, fn)(*args)
    except (ValueError, RuntimeError) as e:
        raise Problem(str(e))


def dsh_status():
    from . import dsh
    return dsh.status()


def _sys_view():
    from . import web as console
    return console._codex(), dsh_status(), devices.perms(), bases.status(), devices.os_kind()


def save_global(body):
    if (body.get("dsh_key") or "").strip():
        from . import dsh
        dsh.save_key(body["dsh_key"])
    keys = ("model", "effort", "codex_model", "codex_effort")
    if any((body.get(k) or "").strip() == "persistent" for k in ("effort", "codex_effort")):
        raise Problem("持续工作只能在对话里单独选，不能设成默认。")
    return registry.set_global(**{k: (body.get(k) or "").strip() or None for k in keys if k in body})


# ---------- ccim web ----------

def open_in_browser():
    """确保平台在后台常驻，然后在浏览器里打开。"""
    import webbrowser
    from . import daemon
    h, _ = ensure_registered()
    if not daemon.running(h):
        print("正在启动…", flush=True)
        daemon.start_always(h, "web")
    u = url()
    print(f"ccim：{u}", flush=True)
    webbrowser.open(u)
