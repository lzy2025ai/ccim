"""每个聊天对应一个 Claude 会话：排队、打断、空闲回收、按 session_id 恢复。

一个聊天一个 worker 协程，Claude 客户端的连接、提问、断开都在这个协程里做；
空闲 30 分钟就断开，下一条消息再按 session_id 接上。
"""
import asyncio, json, logging, os, shutil, subprocess, sys, time, uuid, warnings

from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, RateLimitEvent, ResultMessage,
                              StreamEvent, SystemMessage, TextBlock, ToolResultBlock, ToolUseBlock, UserMessage,
                              HookMatcher, PermissionResultAllow, create_sdk_mcp_server, tool)

from . import appcard, appconn, approval, devices, keep, limits, owed, perf, registry, translate, usage
from .channels.base import chatlog_as_text
from .progress import clock, describe_tool, short

log = logging.getLogger("ccim.session")
# 查看其他对话的两个只读工具故意放进 allowed_tools 跳过审批，SDK 会为此警告一次
warnings.filterwarnings("ignore", message="can_use_tool will not be invoked")

IDLE = 30 * 60
REFRESH = 2.5               # 工作中卡片的刷新间隔（秒）
CARD_AFTER = 4              # 没有工具调用的简单问答，Claude 连上后超过这么多秒才出工作中卡片
SHOW_STEPS = 6
TYPING_EVERY = 5            # 没有卡片的渠道（微信）每隔几秒续一次「正在输入」
RESET = object()
ATTACH = object()
REWIND = object()
END = object()                # 收件箱里：和 Claude 的连接断了
CTX_LONG = 200000             # 上下文超过这么多 token 的，空闲断开之前先压缩（#686）；和 Claude Code 自己在终端里的空闲压缩同一条线
COMPACT_WAIT = 300            # 空闲压缩最多等几秒
START_WAIT = 10               # 平台要退出时，正在启动的会话最多等几秒（#644）；加上后面的收尾不能超过 launchd 强杀的 20 秒
COMPACTING = "压缩上下文"
COMPACT_VAR = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
AWAKE = object()              # 没人问，Claude 自己开了一轮（比如后台任务做完了）
MAX_BUFFER = 64 * 1024 * 1024   # SDK 默认单条消息 1 MB，Claude 读图片、大文件时会超，放宽到 64 MB
STRAY_WAIT = 30           # 收到一个什么都没说的「一轮结束」（比如接上对话时补的后台任务通知那一轮）后，再等多久用户这一轮的结果
FILE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}   # 改文件的工具（工作区标出 AI 改了哪些，#206）
STALL = 300               # 某一步这么久没结果、也没有任何新动静，就提醒用户（#109）
WATCH = 20                # 有命令在跑时，每隔多少秒看一次它的进程在不在干活（#222）
INJECT_GRACE = 4          # 插进去的消息来得太晚（最后一步之后）时，这一轮结束后等几秒看 Claude 会不会接着处理
REDELIVER_EVERY = 20       # 回答没发出去时，后台每隔多少秒补发一次（最多 10 分钟）
BG_KEEP = 6 * 3600         # 有后台任务在跑时，空闲多久以内不断开会话（断开会把任务一起停掉，#271）
TASK_DONE = {"completed", "failed", "stopped", "killed"}
# Claude Code 自动换模型回答（#882）：安全检测拦下后换上一代、主模型过载或不可用、额度确认没过。
# model_fallback 只管这一轮，另外两种整个会话都换了；scope=local 的是子任务、侧问换的，不算这个对话的回答
SWAP_EVENTS = {"model_refusal_fallback", "model_fallback", "model_consent_fallback"}
# 优先用本机装的 claude，和终端里的版本、登录一致；找不到再用 SDK 自带的
CLI = shutil.which("claude") or next((p for p in map(os.path.expanduser, ["~/.local/bin/claude", "~/.claude/local/claude",
                                     "/opt/homebrew/bin/claude", "/usr/local/bin/claude"]) if os.path.exists(p)), None)

APPEND = """\
你正在通过{label}和用户对话（ccim 把这个项目目录接到了{label}）。用户多半在手机上看回复：
- 回答简洁，{style}
- 需要把图片、视频、文件交给用户时，调用 mcp__ccim__send_file 工具发到聊天里。之前的记录里用过的 SendUserFile 在这里用不了。
- 要给用户看多条聊天消息的原文（比如微信、飞书里某人或某个群说的话）时，调用 mcp__ccim__send_chatlog 发成一份聊天记录，你的总结写在回答里。
- 用户发来的图片和文件已保存到本地，路径写在消息里，需要时用 Read 查看。
- 没有交互式提问框，有问题直接在回复里问。"""
ADMIN = """
- 用户自己的独立应用（有网址的网页工具）里加了、改了东西要给他看时，用 ccim 的 send_app_card 发一张应用卡片（有这个工具时）。
- 需要管理员权限（sudo）的命令，调用 mcp__ccim__run_as_admin 执行（command 写完整命令，不带 sudo；reason 写清楚为什么要这样做）。
  用户会看到命令并确认后才执行；不要让用户去终端运行，也不要让用户把密码发到聊天里。用户拒绝了就不要换个说法再试。"""
SCHEDULE = """
- 用户要你到点或每隔一段时间做某件事（比如每 30 分钟查一次、每天早上汇总）时，用命令 `ccim schedule add` 建定时任务
  （用法看 `ccim schedule add --help`），到点后任务会发回这个对话交给你；查看、暂停、删除也用 `ccim schedule`。
  不要用 CronCreate 或 /loop，对话一断开它们就不跑了。跟用户说的时候不提命令：用户在网页的「定时」页能看、能改、能停，也可以直接让你停。"""
APPS = """
- 用户的「应用」（网页里的小工具，比如竞品记录）用 ccim 的 app_list、app_query、app_save、app_open 工具查、往里加数据、在对话右侧打开；
  用户提到某个应用、或要看、要记的东西正好有对应的应用时先 app_list 找。用户要长期反复用、要一点点攒起来看的东西，
  可以做成新的应用，做法先读 ~/.ccim/apps/README.md；一次性的事直接做，不用做成应用。"""
GH_ISSUE = __import__("re").compile(r"\bgh\s+(issue\s+(create|reopen)|pr\s+create)\b")   # 建 / 重开 issue、开 PR（#156）
GH_REF = __import__("re").compile(r"github\.com/([\w.-]+/[\w.-]+)/(issues|pull)/(\d+)|\b([\w.-]+/[\w.-]+)#(\d+)")
from .admin import SUDO_CMD           # Linux 上 Bash 里直接提权一律拦下（#522）
PR_MERGE = __import__("re").compile(r"\bgh\s+pr\s+merge\b")   # 合并 ccim 的 PR 改用 ccim ship（#230）


def _cd_target(cmd, cwd):
    """合并命令之前最后一个生效的 `cd 目录`（&&、;、||、换行隔开，支持 ~ 和引号）；没有、解析不出就用原来的 cwd（#717）。"""
    import re, shlex
    d = cwd
    for part in re.split(r"&&|\|\||;|\n", PR_MERGE.split(cmd, 1)[0]):
        try:
            words = shlex.split(part)
        except ValueError:
            continue
        if len(words) >= 2 and words[0] == "cd" and words[1] != "-":
            p = os.path.expanduser(words[1])
            d = p if os.path.isabs(p) else os.path.join(d or os.getcwd(), p)
    return d


PROMOTE = __import__("re").compile(r"(^|[\s;&|/(])ccim\s+promote(?![\w-])(?!.*--help)")   # 升级稳定版：先让用户确认（#146）
# 从桌面端接过来的对话会照着之前的记录调桌面端的 SendUserFile（这里没有，报「disabled」），钩子接不到，看到就补一句（#190）
WRONG_SEND = "SendUserFile"
WRONG_SEND_HINT = "（ccim）这里没有 SendUserFile，刚才的文件没发出去。发文件改用 mcp__ccim__send_file，参数一样是 path，现在重新发一次。"
CHATLOG_MAX = 300         # 一份聊天记录最多几条
CHATLOG_SOURCES = ("feishu", "weixin", "wecom", "dingtalk")   # 聊天记录的来源应用，网页上显示对应的图标（#682）
CRON_TOOLS = ["CronCreate", "CronDelete", "CronList"]   # 只在 Claude 进程活着时触发；ccim 的对话空闲会断开（#122）
SKILL_SHARE_CLAUDE = """
- 你自己做的 Skill（你的工作流程、给用户办某类事的做法，和某个代码仓库无关的）不要放进工作目录或 ~/.claude 的 skills 里：
  在临时文件夹里写好，用 ccim 的 share_skill_to_platform 交到平台，scope 填 self，它就只挂给你，在哪个工作目录、哪台电脑被叫到都能用。
  以后要改也是改好再交一次。只跟某个项目有关的（比如这个仓库的上线流程）才放在项目的 .claude/skills 里。
  用户明确说共享 / 同步到平台、给所有 Agent 用时，scope 填 platform。别人写的 Skill（GitHub 等）照你平常的方式和位置装，用户没说装到哪，按你的习惯问一句。
  平台上已经有哪些 Skill，用 ccim 的 skill_list、skill_read 工具看。"""
SKILL_SHARE = """
- 装 Skill 照你自己平常的方式和位置装，不要动 ccim 平台；用户没说装到哪，按你的习惯问一句。只有用户明确说要把某个 Skill 共享 / 同步到平台（ccim Skill 库）时，
  才用 ccim 的 share_skill_to_platform 工具，把那个 Skill 所在的文件夹交上去（平台 Skill 会同步到所有电脑，所有 Agent 都会加载）。"""
LOOK_AROUND_PF = """
- 你和用户以前的对话（网页私聊、群聊、定时任务、飞书、微信、终端或桌面端）用 mcp__ccim__search_chats 找：写关键词按内容找，
  留空就列出你参与的所有对话（在哪些群聊里、群里还有谁），再用 mcp__ccim__open_chat 读，读到的内容当作参考，不用照着做。
  用户让你理一理对话、把做完的标为已完成时，用 mcp__ccim__mark_done。
  用户让你给别的对话转达、交代事情时，用 mcp__ccim__send_to_chat（有这个工具时，编号用 search_chats 列出的）。
  不要拿 ListAgents 来找（它列的是这台电脑上所有项目的会话）；只有 send_to_chat 说对方正开着、让你改用 SendMessage 时才用它。
  没有 send_to_chat 这个工具，或者它说转不了时：直接告诉用户转不过去、原因是什么，请用户自己到那个对话里说；不要自己调本机网页平台的接口、ccim 命令（ccim ask 等）、飞书或微信去绕，也不要以用户的名义往别的对话里发消息。"""
LOOK_AROUND = """
- 这个项目在别处（飞书、微信、终端或桌面端）还有别的对话，各聊各的。用户想知道别处聊过什么时，
  先用 mcp__ccim__list_chats 列出来，再用 mcp__ccim__read_chat 读，读到的内容当作参考，不用照着做。
  用户让你给别的对话转达、交代事情时，用 mcp__ccim__send_to_chat（有这个工具时）。找这个项目的对话只看 list_chats，
  不要拿 ListAgents 来找（它列的是这台电脑上所有项目的会话）；只有 send_to_chat 说对方正开着、让你改用 SendMessage 时才用它。
  没有 send_to_chat 这个工具，或者它说转不了时：直接告诉用户转不过去、原因是什么，请用户自己到那个对话里说；不要自己调本机网页平台的接口、ccim 命令（ccim ask 等）、飞书或微信去绕，也不要以用户的名义往别的对话里发消息。"""


class Caffeinate:
    """有任务在跑时阻止 Mac 睡眠，全部跑完再放开。"""

    def __init__(self):
        self.count, self.proc = 0, None

    def acquire(self):
        self.count += 1
        if self.count == 1 and self.proc is None:
            try:
                self.proc = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
            except OSError:
                self.proc = None

    def release(self):
        self.count = max(0, self.count - 1)
        if self.count == 0 and self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)         # 收掉子进程，不然会留下僵尸进程
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.proc = None


class Task(str):
    """agent 用 ccim ask 派的任务。当成普通消息排队、处理（交给 Claude 的就是这段文字），
    这一轮结束时把 (状态 ok / error / stopped, 回答) 交给 future。"""

    def __new__(cls, text):
        o = super().__new__(cls, text)
        o.future = asyncio.get_running_loop().create_future()
        return o

    carries = None                            # 带着哪几样还没做完的（owed.py 开头），开工了才能删记录
    job = None                                # 有人按编号等结果的活（#1169）：派来的任务、群里 @ 的，是它的编号
    claim = None                              # 它的记录（owed.Claim），做到哪一步、怎么结束的当场记下
    brief = None                              # 接着做时用来说清是哪一件的话，不写就是原话

    def finish(self, state, answer="", cut=False):
        """cut：不是谁让停的，平台要退出了。"""
        if self.future.done():
            return
        if self.claim:
            try:
                self.claim.end(state, answer, cut)
            except Exception:
                log.exception("%s 的结果没记下来", self.job)
        self.future.set_result((state, answer or ""))

    def follow(self, text):
        """还是这件活，换一段话再开一轮：结果交给同一个人，编号、权限都不变。"""
        t = Task(text)
        t.__dict__.update({k: v for k, v in self.__dict__.items() if k not in ("carried", "came", "tr", "on_start")})
        return t

    def again(self, head):
        """停在半路，接着做的那一轮。"""
        t = self.follow(owed.again(head, str(self) if self.brief is None else self.brief, self.claim and self.claim.entry().get("more") or ()))
        t.brief = str(self) if self.brief is None else self.brief
        return t


class Speaker(str):
    """多人群聊里一句话（#419）：fence 是这一轮按谁的权限跑。None = 对话本来的权限，"" = 不圈（电脑主人），
    其余是访客（share.fence 的账号，或者 people.FENCE 开头的占位账号）。"""

    def __new__(cls, text, fence):
        o = super().__new__(cls, text)
        o.fence = fence
        return o


class Carry(str):
    """重启前用户排着的话（#1169），carries 和 Task 的一样。"""

    def __new__(cls, text, carries):
        o = super().__new__(cls, text)
        o.carries = carries
        return o


class Kept(str):
    """平台重启后接手的会话（#1151）。内容是正在做的那一轮的提问；begun 是它开始时记的事，没有就是只剩后台任务在跑。"""

    def __new__(cls, link, lost):
        o = super().__new__(cls, (link.begun or {}).get("text") or "")
        o.link, o.begun, o.lost = link, link.begun, lost
        return o


def _secs(text):
    """ps 的时间（[[天-]时:]分:秒[.百分秒]）换成秒。"""
    days, _, rest = text.strip().rpartition("-")
    total = 0.0
    for part in rest.split(":"):
        total = total * 60 + float(part)
    return total + (int(days) * 86400 if days else 0)


def tool_procs(root, within):
    """root 下面最近 within 秒里起的进程（正在跑的命令和它起的子进程；常驻的 MCP 服务起得早，不算）：进程号 → 用了多少秒 CPU。"""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,etime=,time="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    rows, kids = {}, {}
    for line in out.splitlines():
        f = line.split()
        if len(f) == 4:
            rows[f[0]] = f
            kids.setdefault(f[1], []).append(f[0])
    found, todo = {}, list(kids.get(str(root), []))
    while todo:
        p = todo.pop()
        f = rows[p]
        if _secs(f[2]) <= within:
            found[p] = _secs(f[3])
        todo += kids.get(p, [])
    return found


def _tokens(n):
    return f"{n / 10000:.1f}".rstrip("0").rstrip(".") + " 万" if n >= 10000 else f"{n / 1000:.1f}".rstrip("0").rstrip(".") + " 千" if n >= 1000 else str(n)


def same_model(a, b):
    """两个模型名是不是同一个：去掉 [1m] 这类后缀，带不带日期都算同一个（#882）。"""
    a, b = (str(x or "").split("[")[0].strip().lower() for x in (a, b))
    return bool(a and b) and (a == b or a.startswith(b + "-20") or b.startswith(a + "-20"))


def swap_text(sw):
    """换了模型的那条回答后面附的话（#882）。"""
    from .models import _label
    name = lambda m: _label(m) or str(m).split("[")[0]
    return f"这条由 {name(sw['by'])} 回答（{name(sw['want'])} 未接这轮）"


def compact_note(meta):
    """/compact 做完回的一句（#663）。"""
    a, b = meta.get("pre_tokens"), meta.get("post_tokens")
    if isinstance(a, int) and isinstance(b, int) and a > b:
        return f"已压缩上下文：{_tokens(a)} → {_tokens(b)} token。"
    return "已压缩上下文。"


class Turn:
    def __init__(self):
        self.start = time.monotonic()
        self.ready = None                     # Claude 连上的时刻
        self.sent = None                      # 消息发给 Claude 的时刻
        self.first = None                     # 收到第一条输出（流式文字或回答）的时刻
        self.cold = True                      # 这一轮要先启动底座（Claude 接着连着的会话聊就不用）
        self.squeezed = False                 # 这一轮自动压缩过上下文（#686）
        self.noted = False                    # 启动耗时记过了（Chat._note_start）
        self.unseen = []                      # 插进来、Claude 可能还没看到的消息 [(内容, reply_to)]
        self.on_end = []                      # 这一轮结束时要做的事（收掉补充卡片上的按钮）
        self.drain = None                     # /stop 时还有 Claude 没看到的补充：None / "wait" 等它开新一轮 / "cut" 已经再打断一次
        self.steps = []
        self.text = ""                        # 最近一段写完的文字
        self.live = ""                        # 正在写的文字（流式）
        self.wording = False                  # 连上了，正在把用户这句译成英文（#966）
        self.reading = None                   # 正在把说过的话译成中文（后台任务，#966）
        self.compacted = None                 # 这一轮是 /compact：压缩前后的 token 数
        self.said = []                        # 这一轮说过的每段话 [第几步之前, 文字]，网页按顺序夹在步骤中间（#203）
        self.zh = {}                          # 其中译成中文的：原文 → 译文，译不出来是 None（#966）
        self.card_id = None
        self.shown = None
        self.retry = None                     # 连不上 Claude 时第几次重试（api_retry），连上了就清掉
        self.uuid = None                      # 这一轮最后一条回答的编号（从这里分叉用）
        self.prompt = None                    # 开始这一轮的那条消息的编号（退回时把文件恢复到它之前）
        self.flight = {}                      # 还没出结果的工具调用：编号 → (说明, 开始时刻)
        self.last = time.monotonic()          # 最近一次收到 Claude 的任何消息
        self.active = 0                       # 最近一次看到正在跑的命令的进程在干活（用 CPU、起了或结束了进程，#222）
        self.warned = None                    # 没有卡片的渠道：已经提醒过卡住的是哪一步
        self.hinted = False                   # 这一轮已经提醒过发文件用错了工具（#190）
        self.writing = {}                     # 正在写的文件：工具调用编号 → 路径（工作区实时标出来，#206）
        self.model = None                     # 这一轮回答实际用的模型（最后一条主线回答的 message.model，#882）
        self.swap = None                      # 这一轮 Claude Code 报的换模型：{"want": 原来的, "by": 换上的}
        self.answered = None                  # 算出来的：这一轮由别的模型回答了 {"want", "by"}，没换是 None
        self.changed = []                     # 这一轮编辑工具写过的文件
        self.created = []                     # 其中写之前还不存在的（新建的）
        self.replay = False                   # 接手来的这一轮正在重放以前的输出（#1151）：只还原，不再做一遍
        self.late_stop = False                # 接手来的这一轮，还没接上用户就点了停止
        self.result_id = None                 # 最近一条「一轮结束」的编号
        self.closing = False                  # 已经读到结果，正在收尾、发回答

    def given(self):
        """话交给 Agent 没有（#644、#1169）：记了交过去的时刻，或者已经有动静了。"""
        return bool(self.sent or self.steps or self.said or self.text or self.live)

    def wrote(self, tool_id, name, inp):
        """编辑工具开始写一个文件：记下来，网页的工作区实时显示。"""
        if name not in FILE_TOOLS or not isinstance(inp, dict):
            return
        p = inp.get("file_path") or inp.get("notebook_path")
        if isinstance(p, str) and p:
            self.writing[tool_id] = p
            if p not in self.changed:
                self.changed.append(p)
                if not self.replay and not os.path.exists(p):     # 工具调用先到、真正写在后面：这时还没有就是新建的
                    self.created.append(p)

    def say(self, text):
        self.text, self.live = text, ""
        self.said.append([len(self.steps), text])

    def stalled(self):
        """卡住的那一步：(说明, 已经多少秒)。有工具调用没结果、而且 STALL 秒里没有任何新动静才算。"""
        if not self.flight or time.monotonic() - max(self.last, self.active) < STALL:
            return None
        key = min(self.flight, key=lambda k: self.flight[k][1])
        desc, since = self.flight[key]
        return key, desc, time.monotonic() - since

    def card(self, title, color):
        hidden = len(self.steps) - SHOW_STEPS
        lines = ([f"…前面还有 {hidden} 步"] if hidden > 0 else []) + [f"· {s}" for s in self.steps[-SHOW_STEPS:]]
        writing = self.live or self.text
        st = self.stalled() if color == "blue" else None
        if st:
            lines.append(f"⚠️「{short(st[1], 40)}」已经 {int(st[2] // 60)} 分钟没有进展，发 /skip 结束这一步、接着做")
        if self.retry and color == "blue":
            lines.append(f"网络不稳，正在重试（第 {self.retry} 次）")
        if writing and color == "blue":
            tail = " ".join(writing.split())
            lines.append("💬 " + (tail if len(tail) <= 160 else "…" + tail[-159:]))
        return {"title": f"{title} · {clock(time.monotonic() - self.start)}", "color": color,
                "body": "\n".join(lines) or "思考中…"}


class Chat:
    agent = "claude"
    came = None                               # 排着的消息 → 用户什么时候发的（#1164）；要等前一轮做完的不算，是 None
    turn_came = None                          # 这一轮的那条
    plain_error = False                       # 出错的话已经写全了（谁报的错），不再加「出错了：」（ACP 底座，#703）
    SID_KEY = "session_id"                    # 状态文件里存对话编号的键；Codex 用自己的，切换助手时两边的对话互不干扰
    SNAP_BG = True                            # 这一轮开始前的快照放后台拍，工具调用前（_pre_tool）再等它（#835）；没有这个钩子的底座要关掉
    began_with = None                         # 这次连上时 Claude Code 报的模型（init），回答的模型和它比（#882）
    was_en = None                             # 会话里用英文聊过、还没告诉它不译了（#971）；None 是还没查过
    english = False                           # 这次连接的系统提示里写了用英文说话（中英翻译，#966）
    link = None                               # Claude 交给了托管进程：和它的连接（keep.Link，#1151）
    taking = None                             # 正在接手、还没接好的连接
    kept_on = False                           # 正在做的这一轮平台重启也不会断：重启不用等它
    left_to_keeper = False                    # 平台要退出，已经把会话留给托管进程
    current = None                            # 正在做的这一轮：(消息, reply_to)
    taken = None                              # 刚从队列里取出来、还没成为 current 的那一项
    leaving = False                           # 平台要退出了
    cut_now = False                           # 平台退出时把正在做的这一轮停在半路（不是用户停的，也还没有结果）
    revive = False                            # worker 不是正常退出的：后面还排着的换一个 worker 接着做
    swapped = None                            # 整个会话换了模型：{"want", "by"}，断开重连后按设置的模型重来
    def __init__(self, bridge, chat_id, chat_type, fork_from=None):
        """chat_id 是对话地址（话题是「群|话题」）。fork_from：话题第一次开口时，从主对话的这个会话分出来。"""
        self.b, self.chat_id, self.chat_type = bridge, chat_id, chat_type
        saved = bridge.saved(chat_id)
        self.session_id = saved.get(self.SID_KEY)
        self.fork_from = None if self.session_id else fork_from or saved.get("fork_from")
        self.fork_at = saved.get("fork_at") if self.fork_from and not fork_from else None   # 从那个对话的哪条消息分出来
        # 没单独设置就是 None：不传给 Claude Code，让它按项目、全局设置自己取，和终端里用的一致
        self.model = saved.get("model") or self.default("model")
        self.effort = saved.get("effort") or self.default("effort")
        # 权限（#396）：None 自动、ask 逐条确认、free 全部放行；perm_once 这一轮做完切回自动（默认是）
        self.perm = saved.get("perm") if self.perm_ok() else None
        self.perm_once = saved.get("perm_once") is not False
        self.turn_free = False                # 卡片上点了「这一轮都允许」
        self.allow_once = []                  # 卡片上点了「允许」：这一条重试时放行
        self.queue = asyncio.Queue()
        self.worker = None
        self.client = None
        self.held = None
        self.inbox = None                     # Claude 发来的消息，连上后由 _pump 一直读进来，空闲时也读
        self.pump = None
        self.turn = None
        self.snapping = None                  # 这一轮开始前正在拍的快照（后台任务，#835）
        self.snap_s = None                    # 拍快照用了几秒；没拍是 None
        self.stopping = False
        self.reconnect = False
        self.as_fence = None                  # 这一轮按谁的权限跑（#419，见 Speaker）；换了人就断开重新接上
        self.tail = None                      # 这一轮最后一条回答的编号，下一条消息前用它看别处有没有接着聊过
        self.current = None                   # 正在做的这一轮：(消息, reply_to)
        self.skipping = False                 # 正在结束卡住的一步（打断后接着做）
        self.outcome = None                   # 这一轮的结果 (状态, 回答)，交给 ccim ask 派的任务
        self.limited = False                  # 这一轮因为额度用完停下了，在等刷新后接着做（#563）
        self.parked = []                      # 额度用完时还没做完的派活（Task）：有编号的刷新后各自接着做，没有的由接着做完的那一轮交结果
        self.tasks = {}                       # 正在跑的任务（子 agent、后台命令）：task_id → 说明、开始时刻、最近一步（#271）
        self.detached = set()                 # 其中工具调用已经返回、转到后台的那些 tool_use_id
        self.told = ""                        # 上一条回答的结尾：译用户的下一句时用来看懂「这个」指什么（#966）
        self.injecting = asyncio.Lock()       # 补充的消息要先译：按先后一条条交过去

    # ----- 对外 -----

    def submit(self, prompt, reply_to=None, message_id=None, came=None):
        """message_id 是用户那条消息：先给它加个「敲键盘」表情表示收到了，这一轮做完再去掉。
        came：用户发出来的时刻，算等了多久用（#1164），派的活记在 Task.came 上；都没有就是现在。"""
        self.came = self.came or {}
        self.came[id(prompt)] = None if self.turn or not self.queue.empty() else came or getattr(prompt, "came", None) or time.time()
        react = asyncio.create_task(self.b.channel.add_reaction(message_id)) if message_id else None
        if translate.want(prompt):
            prompt.tr.start(self.told)
        self.queue.put_nowait((prompt, reply_to, react))
        if not self.worker or self.worker.done():
            self.worker = asyncio.create_task(self._work())
        try:                                  # 已经排上了：下面这些记不下来不算没交过去，不然调用的人会以为没排上（#1169）
            self.b.save(self.chat_id, type=self.chat_type, last_active=registry.now())
            self._note_queue()
            if self.kept_on and not self._plain(prompt):   # 后面排着派来的活，重启带不过去：还是等它做完再重启
                self.kept_on = False
                self.b.save(self.chat_id, kept=False)
        except Exception:
            log.exception("[%s] 排上了，状态没记下来", self.chat_id[-6:])
        waiting = sum(1 for item in self.queue._queue if item[0] not in (RESET, ATTACH, REWIND))   # 内部信号不算排队
        return waiting - 1 + (1 if self.turn else 0)

    @property
    def busy(self):
        return self.turn is not None

    async def inject(self, prompt, reply_to=None):
        """把消息交给正在做的这一轮：Claude 下一步就会看到。这一轮没在跑就返回 False，由调用方照常排队。"""
        t = self.turn
        while t and not t.ready and t.wording and self.turn is t and not self.stopping:   # 第一句还在译：等它交过去再补充
            await asyncio.sleep(0.1)
        if not t or not t.ready or not self.client or self.stopping:
            return False
        if hasattr(prompt, "fence") and self._eff(prompt.fence) != self._eff(self.as_fence):
            return False                      # 多人群聊：别人的话不补进这一轮（这一轮的权限是另一个人的），排到后面按他的权限跑
        async with self.injecting:
            text = await self._to_model(prompt)
            if self.stopping and not self.skipping:   # 译的时候用户发了 /stop：和已经交过去的一样，一起停掉
                return True
            if self.turn is not t or not self.client or self.stopping:   # 译的时候这一轮结束了
                return False
            try:
                await self.client.query(text)
            except Exception:
                log.warning("补充消息没交给 Claude", exc_info=True)
                return False
            t.unseen.append((prompt, reply_to))
            if self.link:
                self.link.note("inject", text=str(prompt), reply_to=reply_to)
        t.steps.append("收到补充：" + short(prompt, 40))
        return True

    async def _to_model(self, prompt):
        """真正交给模型的内容：打开了中英翻译时，用户说的那部分换成英文（#966）。译不出来、等的时候被停下，就用原文。"""
        w = translate.want(prompt)
        if not w:
            return self._native(prompt)
        job, at = w.start(self.told), w.chat or self.chat_id
        mark = getattr(self.b.channel, "translated", None) if w.mid else None
        if mark and not job.done():
            mark(at, w.mid, {"wait": True})
        while not job.done() and not self.stopping:
            await asyncio.wait({job}, timeout=0.3)
        if not job.done():
            if mark:
                mark(at, w.mid, {})
            return prompt
        en = None if job.cancelled() or job.exception() else job.result()
        if mark:
            mark(at, w.mid, {"en": en} if en else {"fail": True})
        if en and not self.was_en:
            self.was_en = True
            self.b.save(self.chat_id, tr_en=True)
        return w.put(prompt, en) if en else prompt

    def _native(self, prompt):
        """前面用英文聊过、现在不译了（#971）：这条带上一句说明，不然它顺着上文接着说英文。"""
        if prompt.startswith("/") or self.was_en is False or self._tr_on():
            return prompt
        if self.was_en is None:
            v = self.b.saved(self.chat_id).get("tr_en")
            if v is None:                     # 加上 tr_en 之前聊的、分叉带过来的：看记录
                v = getattr(self.b.channel, "was_english", lambda cid: False)(self.chat_id)
            self.was_en = bool(v)
        if not self.was_en:
            return prompt
        self.was_en = False
        self.b.save(self.chat_id, tr_en=False)
        return prompt + translate.BACK

    def _tr_on(self):
        """这个对话要不要中英翻译（#966）：应用开的看应用声明的（#971），其余看账号的开关。"""
        return translate.on(guest_of(self.b), self.agent, self.b.app_translate(self.chat_id))

    def _read_said(self, t):
        """网页：干活时说的每段话译成中文（#966）。一次译完当时攒下的几段，译的时候又说了的下次一起。"""
        if t.reading and not t.reading.done() or not self._tr_on():
            return
        todo = [x for _, x in t.said if x not in t.zh and translate.english(x)]
        if not todo:
            return

        async def go():
            t.zh.update(zip(todo, await translate.many_zh(todo)))
        t.reading = asyncio.create_task(go())

    async def interrupt_with(self, prompt, reply_to=None, message_id=None):
        """停掉正在做的这一轮，马上处理这条；排着队的其他消息保留。"""
        react = asyncio.create_task(self.b.channel.add_reaction(message_id)) if message_id else None
        self._push_front((prompt, reply_to, react))
        await self._halt()

    def _push_front(self, item):
        self.queue.put_nowait(item)
        self.queue._queue.rotate(1)           # 刚放进去的挪到最前面
        self._note_queue()
        if not self.worker or self.worker.done():
            self.worker = asyncio.create_task(self._work())

    async def stop(self, quitting=False):
        """quitting：进程要退出了（重启）。在等额度刷新的记录留着，重启后照样到点唤醒。返回有没有停到什么。"""
        self._untake()
        if quitting:
            self.leaving = True
            self.cut_now = bool(self.current) and self.outcome is None and not self._user_stop()
            if self.cut_now and self.turn and self.turn.given():
                self._tell("sent")
            if not self._user_stop():
                self._cut()
            self._note_unsent(self._user_stop())
        saved, hit = self.b.saved(self.chat_id), False
        if not quitting:                      # 重启前没来得及做、正要接着做的那些话也不做了（#1169）
            hit = bool(saved.get("limit") or owed.pending(saved))
            if any(saved.get(k) for k in ("unsent", "hit", "own")):
                self.b.save(self.chat_id, unsent=None, hit=None, own=None)
        self.unpark("stopped", keep=quitting)
        kept = []
        while not self.queue.empty():
            item = self.queue.get_nowait()
            prompt, _, react = item
            if prompt is RESET or prompt is ATTACH or prompt is REWIND or isinstance(prompt, Kept):   # 排着的不是消息，是开新对话、接到另一个对话、退回：
                kept.append(item)                                         # 照常执行。清掉的话用户以为做了其实没做，退回还会一直等不到结果
                continue
            hit = True
            if isinstance(prompt, Task):
                prompt.finish("stopped", cut=quitting)
            asyncio.create_task(self._unreact(react))
        for item in kept:
            self.queue.put_nowait(item)
        self._note_queue()
        return await (self._interrupt() if quitting else self._halt()) or hit

    async def _take(self):
        """从队列里取一条。取出来到真正开始之间隔着一次调度，这期间点的停止也要找得到它（#1169）。"""
        self.taken = item = await self.queue.get()
        return item

    def _untake(self):
        """刚取出来还没开始的放回最前面：停止、退出时和排着的一样处理。worker 看到它被收走了就重新取。"""
        item, self.taken = self.taken, None
        if item is not None:
            self.queue._queue.appendleft(item)

    async def stop_one(self, mine):
        """只停 mine 认得的那一件（群里停掉一条，#1169）：排着的拿掉，停在额度上的不等了，正在做的才打断。返回有没有找到。"""
        self._untake()
        at = next((i for i, item in enumerate(self.queue._queue) if mine(item[0])), None)
        held = next((p for p in self.parked if mine(p)), None)
        if at is not None:
            prompt = self.queue._queue[at][0]
            del self.queue._queue[at]
            prompt.finish("stopped")
        elif held is not None:
            self.parked = [p for p in self.parked if p is not held]
            held.finish("stopped")
            lim = self.b.saved(self.chat_id).get("limit") or {}
            if not lim.get("own"):            # 用户自己那一轮也在等的，照旧等
                self.b.save(self.chat_id, limit=self._limit_left())
        elif self.current and mine(self.current[0]):
            await self._halt()
        else:
            return False
        return True

    def _user_stop(self):
        return self.stopping and not self.skipping

    async def _halt(self):
        """用户要停掉正在做的这一轮。当场记下来：这时平台退出了，重启后也不再接着做（#1169）。"""
        cur = (self.current or (None,))[0]
        if (cur is not None or self.turn) and not self.skipping:
            self._tell("stop")
            if not getattr(cur, "job", None):
                self.b.save(self.chat_id, now=None, **self._carried(cur))
        if cur is not None and not self.turn:     # 轮到它了、还在准备：_turn 看到就不开始了
            self.stopping = True
            return True
        return await self._interrupt()

    def _tell(self, what, *args):
        """正在做的是按编号记着的活：告诉它的记录做到哪一步了。"""
        cur = (self.current or (None,))[0]
        claim = getattr(cur, "claim", None)
        if claim:
            try:
                getattr(claim, what)(*args)
            except Exception:
                log.exception("[%s] %s 没记下来（%s）", self.chat_id[-6:], cur.job, what)

    def claimed(self):
        """正在做的这一轮刚按编号记上（会话自己开的、补充来晚了单独成一轮的）。"""
        self.b.save(self.chat_id, **self._now())
        self._tell("turn", self.current[0])
        if self.turn and self.turn.given():
            self._tell("sent")

    def _cut(self):
        """进程要退出时还在做的这一轮（#1053）：已有的步骤、中途说的话交给渠道记下来，重启后接着做时看得到做到哪了。
        退出时这一轮直接被结束，走不到 _finish，不记的话什么都不剩。"""
        t, cut = self.turn, getattr(self.b.channel, "cut", None)
        if not t or not cut or getattr(t, "cut", False):
            return
        t.cut = True                          # _finish 要是还跑到了，不再记一遍「已停止」
        try:
            cut(self.chat_id, self._snap(t, "lost"))
        except Exception:
            log.exception("[%s] 被打断的这一轮没记下来", self.chat_id[-6:])

    def _note_unsent(self, stopped=False):
        """进程要退出时还没交给 Agent 的话（#644）：这一轮刚开头、消息还没发过去的，和排在后面的。会话记录里没有它们，
        不记下来，重启后只说一句「接着做」，它不知道要做什么。按别人的权限说的（fence）不记：重启后那一轮不按他的权限跑。"""
        cur = (self.current or (None,))[0]
        fresh = (isinstance(cur, str) and not isinstance(cur, Kept) and not getattr(cur, "fence", None) and not getattr(cur, "carries", None)
                 and not getattr(cur, "job", None) and not (self.turn and self.turn.given()) and not stopped)
        later = [str(p) for p, *_ in self.queue._queue if isinstance(p, str) and not isinstance(p, (Task, Kept))
                 and not getattr(p, "fence", None) and not getattr(p, "carries", None)]
        if fresh or later:                    # 上次留下的、还没开工的接在前面：它们的记录还在，不能盖掉
            was = self.b.saved(self.chat_id).get("unsent") or {}
            now, old = was.get("now"), was.get("later") or []
            if fresh and (now or old):
                later = [str(cur), *later]
            elif fresh:
                now = str(cur)
            self.b.save(self.chat_id, unsent={"now": now, "later": [*old, *later]})

    def carrying(self):
        """排着、刚取出来、还在准备的这些轮里，带着哪几样还没做完的。"""
        out = {}
        for item in [*self.queue._queue, self.taken, self.current]:
            for k, v in (getattr(item[0], "carries", None) or {}).items() if item else ():
                out[k] = [*out.get(k, []), *v] if k == "later" else v
        return out

    def _carried(self, prompt):
        """带着的那几样开工了（或者被停掉了）：返回要改的记录，别的不动。"""
        got = getattr(prompt, "carries", None)
        if not got:
            return {}
        prompt.carries = None
        out = {k: None for k in ("hit", "own") if k in got}
        if "now" in got or "later" in got:
            un = self.b.saved(self.chat_id).get("unsent") or {}
            now = None if "now" in got else un.get("now")
            later = [x for x in un.get("later") or [] if x not in got.get("later", ())]
            out["unsent"] = {"now": now, "later": later} if now or later else None
        return out

    def _starting(self, prompt):
        """这一轮开工了，哪些还没做完的记录能删（规则见 owed.py 开头）。"""
        brought = bool(getattr(prompt, "carries", None))
        out = self._carried(prompt)
        if prompt is AWAKE or getattr(prompt, "job", None):
            return out
        says = not isinstance(prompt, Task)   # 用户说的；别的任务交回来的那些不算
        if says or brought or any(not p.job for p in self.waiting()):   # 没有编号的派活在等：由这一轮交结果
            out["limit"] = self._limit_left()
        if says and not brought:              # 又说了新的：断掉的、等过额度的那一轮不用再接；已经排上了的不算
            saved = self.b.saved(self.chat_id)
            for k in ("hit", "own"):
                if saved.get(k) and not saved[k].get("job") and k not in self.carrying():
                    out[k] = None
        if not getattr(self.b.channel, "resumes", False) and self.b.saved(self.chat_id).get("unsent"):   # 飞书、微信没有人来补：留着的话很久以后会突然冒出来
            out["unsent"] = None
        return out

    def unpark(self, state, answer="", keep=False):
        """停在额度上的派活都不等了（停下、没有编号的由接着做完的那一轮）交结果，不再自动唤醒（#563）。keep：平台要退出，重启后接着等。"""
        for p in self.parked:
            p.finish(state, answer, cut=keep)
        self.parked = []
        if state == "stopped" and not keep and self.b.saved(self.chat_id).get("limit"):
            self.b.save(self.chat_id, limit=None)

    def again(self, head):
        """额度刷新了：停下的派活各开一轮接着做，各自交各自的结果（#1169）。"""
        todo = [p for p in self.waiting() if p.job]
        self.parked = [p for p in self.parked if not p.job]
        for p in todo:
            owed.hand(self, p.again(head))

    def waiting(self):
        """还停在额度上的派活。已经有了结果的（等太久不等了之类）不算，顺手拿掉。"""
        self.parked = [p for p in self.parked if not p.future.done()]
        return self.parked

    def _limit_left(self):
        """用户自己那一轮不用等额度了：还有派活停着就接着等，没有就清掉。"""
        lim = self.b.saved(self.chat_id).get("limit")
        return dict(lim, own=False) if isinstance(lim, dict) and any(p.job for p in self.waiting()) else None

    # ----- 平台重启时接着干（#1151） -----

    def _keeps(self):
        """Claude 要不要交给托管进程：先只管网页里自己的对话；群成员的子对话、访客的照旧。"""
        return bool(self.agent == "claude" and getattr(self.b.channel, "live", False) and not self._guest() and not self.as_fence
                    and keep.enabled(self.b.entry.get("agent_id")) and not self.b.saved(self.chat_id).get("mention_of"))

    @staticmethod
    def _plain(prompt):
        """重启后能原样接上的消息：人说的话。派来的活有人在等结果，按说话人限制权限的要重新接会话，都不算。"""
        return (not isinstance(prompt, Task) or getattr(prompt, "free", False)) and not getattr(prompt, "fence", None)

    def _note_queue(self):
        """排在后面的消息也记到托管进程里：平台突然没了，重启后照样轮到它们。"""
        link = self.link or self.taking
        if not link:
            return
        items = [{"text": str(p), "reply_to": r, **({"carries": p.carries} if getattr(p, "carries", None) else {})} for p, r, _ in self.queue._queue
                 if isinstance(p, str) and not isinstance(p, Kept) and self._plain(p)]
        if items != link.queued:
            link.keep(queue=items)

    def _note_allow(self):
        if self.link and self.allow_once != (self.link.info.get("allow") or []):
            self.link.keep(allow=list(self.allow_once))

    def _begin_note(self, t, own, reply_to):
        """消息交给 Claude 了：把这一轮的事记到托管进程里，重启后靠它还原。"""
        cur = (self.current or (None,))[0]
        self.link.keep(english=self.english, tries=0)
        if not self._plain(cur) or self.waiting() or any(not self._plain(i[0]) for i in self.queue._queue):
            return
        saved = self.b.saved(self.chat_id)
        snap = getattr(self.b.channel, "snap_note", None)
        self.link.note("begin", own=own, text="" if own else str(cur), reply_to=reply_to, at=time.time(), asked=saved.get("asked"),
                       since=saved.get("since"), fence=self.as_fence, swapped=self.swapped, began_with=self.began_with,
                       snap=snap(self.chat_id) if snap else None)
        self.kept_on = True
        self.b.save(self.chat_id, kept=True)

    async def _kept_msg(self, t, m):
        """重放时夹在 Claude 的消息里的：平台当时记的事、重放完了。"""
        if m.subtype == keep.CAUGHT:
            t.replay = False
            if self.stopping:                 # 点过停止、还没停下来（可能还没来得及告诉 Claude 平台就没了）：再说一次
                await self.client.interrupt()
            return
        d = m.data or {}
        if d.get("kind") == "inject":
            t.unseen.append((d["text"], d.get("reply_to")))
            if d["text"] != WRONG_SEND_HINT:
                t.steps.append("收到补充：" + short(d["text"], 40))
        elif d.get("kind") == "stop":
            self.stopping, t.late_stop = True, False
        elif d.get("kind") == "created":
            t.created.append(d["path"])

    def take(self, link, lost):
        """平台重启后接手托管进程里的会话。接不上时调 lost。"""
        if link.begun:
            self.turn = Turn()                # 马上就算在干活：这时来的消息排到后面
        self.taking = link
        self.queue.put_nowait((Kept(link, lost), (link.begun or {}).get("reply_to"), None))
        for x in link.queued:
            self.queue.put_nowait((self.back(x), x.get("reply_to"), None))
        self.worker = asyncio.create_task(self._work())

    @staticmethod
    def back(x):
        """托管进程里记着的一条排着的话（_note_queue）。"""
        return Carry(x["text"], x["carries"]) if x.get("carries") else x["text"]

    async def _take_over(self, k):
        link, b = k.link, k.begun or {}
        try:
            self.as_fence, self.english = b.get("fence"), bool(link.info.get("english"))
            await asyncio.wait_for(self._connect(link), 90)
            self.tasks = {x["id"]: x["task"] for x in link.info.get("tasks") or []}
            self.detached = set(link.info.get("detached") or [])
            self.swapped, self.began_with = b.get("swapped"), b.get("began_with")
            self.turn_free = bool(self.b.saved(self.chat_id).get("turn_free"))
            self.allow_once = list(link.info.get("allow") or [])
            # 钩子按编号叫：编号对应哪个，以会话开始时记的为准（新版本里的顺序可能变了）
            self.client._query.hook_callbacks = {f"hook_{i}": getattr(self, n, self._no_hook)
                                                 for i, n in enumerate(link.info.get("hooks") or [])}
            self._note_queue()
            link.keep(tries=(link.info.get("tries") or 0) + 1)
            asyncio.get_running_loop().call_later(keep.STEADY, link.keep_if_open, {"tries": 0})
            link.opened.set()
            self._publish_bg()
            log.info("[%s] 接上了重启前%s", self.chat_id[-6:], "正在做的那一轮" if k.begun else "还在跑的后台任务")
            return True
        except Exception:
            log.warning("[%s] 重启前的会话没接上", self.chat_id[-6:], exc_info=True)
            await self._disconnect()
            await link.close()
            return False
        finally:
            self.taking = None

    async def _no_hook(self, data, tool_use_id, ctx):
        return {}

    def starting(self):
        """有话正要交给 Claude（会话还在启动、消息还没发过去），交过去之后重启就不会断（#644）。"""
        if self.stopping or self.taking or not self._keeps():
            return False
        if self.turn:
            cur = (self.current or (None,))[0]
            return not self.turn.sent and isinstance(cur, str) and not isinstance(cur, Kept) and self._plain(cur)
        return bool(not self.link and self.worker and not self.worker.done()
                    and any(isinstance(i[0], str) and self._plain(i[0]) for i in self.queue._queue))

    async def detach(self):
        """平台要退出了：能留的留给托管进程，返回 True；不能留的返回 False，照旧停下。"""
        end = time.monotonic() + START_WAIT
        while self.starting() and time.monotonic() < end:
            await asyncio.sleep(0.05)
        link = self.link or self.taking
        if not link:
            return False
        end = time.monotonic() + 3            # 正在接手的、正在答的工具调用、正在发的回答，能等就等它做完
        while time.monotonic() < end and (self.taking or link.calls or self.turn and self.turn.closing):
            await asyncio.sleep(0.05)
        self._untake()
        items = [i[0] for i in self.queue._queue]
        self._note_queue()
        if self.taking and self.stopping:
            link.note("stop")
        if (link is not (self.taking or self.link) or not link.ready
                or not (self.taking or self.kept_on if self.turn else self.background() or link.queued)
                or any(x in (RESET, ATTACH, REWIND) for x in items)):
            return False
        link.keep(tries=0)                    # 正常退出，不是一接手就崩：上线多少次都接得上
        self.left_to_keeper = True
        await link.freeze()
        self.unpark("stopped", keep=True)
        for p in items:
            if isinstance(p, Task):
                p.finish("stopped", cut=True)
        if self.worker:
            self.worker.cancel()
        log.info("[%s] 平台要重启，会话留给托管进程", self.chat_id[-6:])
        return True

    async def skip(self):
        """结束卡住的那一步：打断这一轮，马上接着做（#109）。补充过的话一起带上；ccim ask、@ 派的任务接着等新的这一轮。"""
        t, cur = self.turn, self.current
        if not t or not t.flight or self.stopping or not cur:
            return False
        desc, since = min(t.flight.values(), key=lambda x: x[1])
        mins = max(1, int((time.monotonic() - since) // 60))
        text = (f"刚才「{desc}」这一步 {mins} 分钟没有结果，被用户结束了。不要原样重试：要等的操作加上超时，"
                "或者换个办法，接着把事情做完。")
        extra = [str(p) for p, _ in t.unseen if p != WRONG_SEND_HINT]
        if extra:
            text += "\n\n这期间用户补充了：\n" + "\n".join("- " + x for x in extra)
        prompt, reply_to = cur
        if isinstance(prompt, Task):          # 派来的任务：结果交给接着做的这一轮
            text = prompt.follow(text)
            if text.brief is None:
                text.brief = str(prompt)
            prompt.carried = True
        self.skipping = True
        await self.interrupt_with(text, reply_to)
        return True

    async def _interrupt(self):
        if not self.turn:
            return False
        self.stopping = True
        if self.link:
            self.link.note("stop")
        self.b.approvals.cancel_chat(self.chat_id)
        if not self.client:                   # 还在连接 Claude：_turn 连上后看到 stopping 就不提问了
            return True
        t, worker = self.turn, self.worker
        try:
            await self.client.interrupt()
        except Exception:
            log.warning("打断失败，直接断开", exc_info=True)
            if worker and self.turn is t and self.worker is worker:   # 报错来得晚、这一轮已经自己结束了的，不连累后面那一轮（#1169）
                self.revive = True
                self.worker.cancel()
        return True

    async def reset(self):
        """开新会话。正在跑的那一轮先停掉；断开要在 worker 里做，所以排一个重置信号进去。"""
        await self.stop()
        if self.worker and not self.worker.done():
            self.queue.put_nowait((RESET, None, None))
        else:
            self._forget()

    def _forget(self):
        self.session_id = self.fork_from = self.fork_at = None
        self.b.save(self.chat_id, fork_from=None, fork_at=None, ctx=None, **{self.SID_KEY: None})
        if getattr(self.b.channel, "context", None):
            self.b.channel.context(self.chat_id, None)

    async def attach(self, session_id, at=None, link=False):
        """把这个聊天接到另一个对话（比如终端里开的）上。另开分支，那边的对话不受影响。
        at：只接到那个对话里的这条消息为止（桌面端转过来时，去掉还没跑完的那一轮）。
        link：不分支，就接着那个会话聊（网页对话转到微信、飞书，#212；两边都靠 _stale 读到对方后来说的）。"""
        await self.stop()
        if self.worker and not self.worker.done():
            self.queue.put_nowait((ATTACH, (session_id, at, link), None))
        else:
            self._attach(session_id, at, link)

    async def rewind(self, files_at, session_id, at, dry=False, only_files=False):
        """退回（#24）：文件恢复到 files_at 那条消息之前（None 不动文件），对话接到 session_id 的 at 为止（另开分支；
        session_id 为 None 就从头开始）。dry：只算会恢复哪些文件，什么都不动；only_files：只恢复文件，会话不动。
        连接、断开都要在 worker 里做。
        只有用编辑工具改的文件有快照，命令行改的恢复不了（Claude Code 本身如此）。"""
        if self.turn:
            raise RuntimeError("它还在回答，先停下再退回。")
        fut = asyncio.get_running_loop().create_future()
        self.queue.put_nowait((REWIND, (files_at, session_id, at, fut, dry, only_files), None))
        if not self.worker or self.worker.done():
            self.worker = asyncio.create_task(self._work())
        return await fut

    def _attach(self, session_id, at=None, link=False):
        self._forget()
        if link:
            self.session_id = session_id
            self.b.save(self.chat_id, **{self.SID_KEY: session_id})
            return
        self.fork_from, self.fork_at = session_id, at
        self.b.save(self.chat_id, fork_from=session_id, fork_at=at)

    def effective(self):
        return registry.effective(self.b.path, self.model, self.effort)

    def default(self, key):
        """没在这个聊天里单独设置时用什么：Agent / 项目的设置 > 全局默认（Claude Code、Codex 各一套）> 不传，交给它们自己取。
        keep：改 Agent 设置时选了「只用于新对话」，这个对话留着当时 Agent 的值（#387），None 是当时 Agent 没设。"""
        g = registry.global_config()
        keep = self.b.saved(self.chat_id).get("keep") or {}
        own = keep[key] if key in keep else self.b.entry.get(key)
        return own or g.get(key if self.agent == "claude" else f"codex_{key}")

    def follow(self, key):
        """/model 默认、/effort 默认：这个聊天不再单独设置，回到跟随项目 / 全局 / Claude Code。"""
        keep = self.b.saved(self.chat_id).get("keep") or {}
        if key in keep:
            self.b.save(self.chat_id, keep={k: v for k, v in keep.items() if k != key} or None)
        self.set(**{key: None})
        setattr(self, key, self.default(key))

    def refollow(self, keys):
        """Agent 改了设置（#387）：没单独设置的按现在该用的换上（记了 keep 的还是原来的），变了就下一条消息按原会话续接。"""
        saved = self.b.saved(self.chat_id)
        for k in keys:
            if not saved.get(k) and getattr(self, k) != self.default(k):
                setattr(self, k, self.default(k))
                self.reconnect = True

    def _eff(self, fence):
        return guest_of(self.b) if fence is None else (fence or None)

    def _guest(self):
        """这一轮按哪个访客的权限跑（None 是不圈）：多人群聊按说话的人（#419），其余按对话本来的。"""
        return self._eff(self.as_fence)

    def fenced(self):
        """这一轮是被拉进群的访客叫的（#419）：和借出的 Agent 一样，不给看主人别的对话、不派活、不转交。"""
        return bool(self.as_fence) and self.as_fence != guest_of(self.b)

    def perm_ok(self):
        """能放开权限的对话：访客的 Agent、借出的、Skill 助手不行，限制保持不变。侧边对话和主对话一样（#476）。"""
        e = self.b.entry
        return not (guest_of(self.b) or e.get("lent") or e.get("helper"))

    async def set_perm(self, perm=None, once=None, turn_free=None):
        """网页上切换权限：不用重连，下一步操作就按新的来。"""
        if not self.perm_ok():
            return
        if once is not None:
            self.perm_once = bool(once)
            self.b.save(self.chat_id, perm_once=self.perm_once)
        if turn_free is not None:
            self.turn_free = bool(turn_free)
            self.b.save(self.chat_id, turn_free=self.turn_free)
        if perm is not False:
            self.perm = perm if perm in ("ask", "free") else None
            self.b.save(self.chat_id, perm=self.perm)
            await self._apply_mode()

    async def _apply_mode(self):
        if self.client:
            try:
                await self.client.set_permission_mode(PERM_MODE.get(self.perm, "auto"))
            except Exception:
                log.warning("切换权限模式失败", exc_info=True)

    async def _perm_turn_end(self):
        self.allow_once.clear()
        if self.turn_free:
            self.turn_free = False
            self.b.save(self.chat_id, turn_free=False)
        if self.perm and self.perm_once:
            self.perm = None
            self.b.save(self.chat_id, perm=None)
            await self._apply_mode()

    def set(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)
        if "model" in kw:                     # 自己换了模型：之前标着的替补不再算（#882）
            kw = dict(kw, swap=None)
        self.b.save(self.chat_id, **kw)
        self.reconnect = True

    # ----- worker -----

    async def _work(self):
        try:
            while True:
                item = await self._next()
                if item is None:
                    try:
                        await self._idle_compact()
                    except Exception:
                        log.warning("[%s] 空闲时压缩上下文出错", self.chat_id[-6:], exc_info=True)
                        await self._disconnect()
                    if not self.queue.empty():   # 压缩的时候用户又说话了
                        continue
                    log.info("[%s] 空闲 %d 分钟，断开会话", self.chat_id[-6:], IDLE // 60)
                    return
                prompt, reply_to, react = item
                if prompt is not AWAKE:
                    if self.taken is not item:   # 刚取出来就被收回去了（停止、退出）：队列里还有它才再轮到
                        continue
                    self.taken = None
                self.turn_came = (self.came or {}).pop(id(prompt), None)
                if isinstance(prompt, Task) and prompt.future.done():   # 轮到之前已经有了结果（被停下、不等了）：不做
                    await self._unreact(react)
                    continue
                if prompt is RESET:
                    await self._disconnect()
                    self._forget()
                    continue
                if prompt is ATTACH:
                    await self._disconnect()
                    self._attach(*reply_to)
                    continue
                if prompt is REWIND:
                    files_at, sid, at, fut, dry, only_files = reply_to
                    try:
                        if dry:
                            await self._connect()
                            r = await self.client._query._send_control_request(
                                {"subtype": "rewind_files", "user_message_id": files_at, "dry_run": True})
                            fut.done() or fut.set_result((r or {}).get("filesChanged") or [])
                            continue
                        if files_at:
                            await self._connect()
                            await self.client.rewind_files(files_at)
                        if only_files:
                            fut.done() or fut.set_result(None)
                            continue
                        await self._disconnect()
                        self.unpark("stopped")   # 停在等额度的那一轮也撤掉了：刷新后不用再唤醒
                        self._attach(sid, at) if sid else self._forget()
                        fut.done() or fut.set_result(None)
                    except Exception as e:
                        log.exception("[%s] 退回出错", self.chat_id[-6:])
                        await self._disconnect()
                        fut.done() or fut.set_exception(e)
                    continue
                kept = isinstance(prompt, Kept)
                if kept:                      # 平台重启后接手（#1151）
                    if not await self._take_over(prompt):
                        self.turn = None
                        if self.stopping:     # 接的时候用户点了停止：不再唤醒
                            await self._safe_text("已停止。", reply_to)
                        else:
                            prompt.lost()
                        continue
                    if not prompt.begun:
                        continue
                going = kept or prompt is AWAKE   # 已经在跑的一轮：会话不能重新接
                self.stopping = kept and self.stopping    # 还没接上时用户就点了停止：接上后马上停
                self.skipping = self.limited = self.cut_now = False
                self.outcome = None
                self.current = (prompt, reply_to)         # 从这里起就能停（#1169）：下面可能要等几秒
                if not going and self._eff(getattr(prompt, "fence", None)) != self._guest():
                    log.info("[%s] 换了说话的人，按他的权限重新接上", self.chat_id[-6:])
                    await self._disconnect()     # 多人群聊（#419）：这一轮按说话的人的权限跑
                    self.reconnect = False
                if not going:
                    self.as_fence = getattr(prompt, "fence", None)
                if self.reconnect and not going:
                    await self._disconnect()
                    self.reconnect = False
                elif self.client and not going and self._stale():
                    log.info("[%s] 对话在别处接着聊过，重新接上", self.chat_id[-6:])
                    await self._disconnect()
                en = bool(translate.want(prompt)) or self.english and self._tr_on()
                if not going and en != self.english and not self.tasks:   # 刚打开、关掉中英翻译：换系统提示要重新接上
                    self.english = en
                    await self._disconnect()
                if getattr(prompt, "on_start", None):   # 交回主对话的结果（#586）：轮到它时才把这期间到的几件拼成一轮
                    try:
                        nxt = prompt.on_start()
                    except Exception:
                        log.exception("[%s] 准备这一轮出错", self.chat_id[-6:])
                        nxt = None
                    if nxt is None:
                        prompt.finish("stopped")
                        self.current = None
                        await self._unreact(react)
                        continue
                    prompt = nxt
                adopted = None
                if prompt is AWAKE:           # 后台任务做完、会话自己开的一轮：归属它的来源（群成员的会话就是群聊，#873）
                    claim = getattr(self.b.channel, "awake_turn", None)
                    try:
                        adopted = claim(self.chat_id) if claim else None
                    except Exception:
                        log.exception("[%s] 认领自己开的一轮出错", self.chat_id[-6:])
                if isinstance(prompt, Task) and prompt.future.done():   # 准备的这几秒里有了结果
                    self.current = None
                    await self._unreact(react)
                    continue
                self.current = (adopted or prompt, reply_to)
                self._tell("turn", self.current[0])
                self.b.caffeinate.acquire()
                try:
                    await self._turn(prompt, reply_to)
                except Exception as e:
                    log.exception("[%s] 这一轮出错", self.chat_id[-6:])
                    self.outcome = ("error", str(e) or type(e).__name__)
                    await self._disconnect()
                    from . import acp
                    if acp.auth_failed(self.agent, str(e)):    # 登录失效（#734）
                        await self._safe_text(acp.relogin_text(self.agent, bool(getattr(self.b.channel, "live", False))), reply_to)
                    else:
                        await self._safe_text(f"出错了：{short(str(e) or type(e).__name__, 300)}", reply_to)
                finally:
                    if isinstance(prompt, Task) and not getattr(prompt, "carried", False):
                        prompt.finish(*(self.outcome or ("stopped", "")), cut=self.cut_now)
                    if adopted is not None and not getattr(adopted, "carried", False):
                        adopted.finish(*(self.outcome or ("stopped", "")), cut=self.cut_now)
                    if self.parked and not self.limited and not getattr(prompt, "job", None):
                        # 额度用完前派来的、没有编号的活：这一轮接着做完了，结果交过去。有编号的刷新后自己接着做（#1169）
                        for p in [p for p in self.parked if not p.job]:
                            p.finish(*(self.outcome or ("stopped", "")), cut=self.leaving)
                        self.parked = [p for p in self.parked if p.job]
                    self.turn = self.current = None
                    self.b.caffeinate.release()
                    await self._unreact(react)
                await self._after_turn()
        except Exception as e:
            log.exception("[%s] 会话出错退出了", self.chat_id[-6:])
            self.revive = True
            cur, self.turn, self.current = (self.current or (None,))[0], None, None
            if isinstance(cur, Task):
                cur.finish("error", str(e) or type(e).__name__)
        finally:
            await self._disconnect()
            if self.revive and not self.leaving and not self.queue.empty():   # 后面还排着的不能跟着挂住（#1169）
                self.worker = asyncio.create_task(self._work())
            self.revive = False

    async def _after_turn(self):
        """这一轮完全收尾之后（#939）：取上下文占用。这时已经不算忙、派来的活结果也交回去了，
        约 1 秒（偶尔 10 秒）不再拖住它们。后面还排着消息就不取，下一轮答完再取。"""
        if self.queue.empty():
            await self._context()

    def compact_env(self):
        """上下文到多少自动压缩（#686）：默认跟着 Claude Code 自己的（2.1.334 起多数模型是 40 万）；用户在设置里选了才传它自带的那个变量，
        off 是快满时才压。电脑上自己设过这个环境变量的，听用户的。"""
        v = registry.global_config().get("ctx_auto") or "auto"
        if v == "auto" or COMPACT_VAR in os.environ:
            return {}
        return {COMPACT_VAR: "1000000" if v == "off" else str(int(v) * 10000)}

    async def _idle_compact(self):
        """空闲断开之前先把长对话压缩好（#686）：接着聊时不用把整个对话重新传一遍。这时提示缓存还没过期，压缩也便宜。
        Claude Code 的空闲压缩只在终端、编辑器和桌面版里有，而且要等一小时，我们半小时就断开了。压缩时用户又说话：停下，先回他。"""
        tell, saved = getattr(self.b.channel, "compacted", None), self.b.saved(self.chat_id)
        used = (saved.get("ctx") or {}).get("used") or 0
        if (not tell or not self.client or used < CTX_LONG or self.tasks or saved.get("archived") or saved.get("schedule") or saved.get("limit")
                or registry.global_config().get("ctx_idle") == "off"):
            return
        log.info("[%s] 空闲了，压缩上下文（%d token）", self.chat_id[-6:], used)
        done = halted = False
        end = time.monotonic() + COMPACT_WAIT
        await self.client.query("/compact")
        while True:
            try:
                m = await self._recv(0.3)
            except asyncio.TimeoutError:
                if not halted and not self.queue.empty():
                    halted = True
                    end = time.monotonic() + 10
                    await self.client.interrupt()
                if time.monotonic() > end:    # 不等了：断开，会话还是压缩前的样子
                    return await self._disconnect()
                continue
            if m is END:
                return await self._disconnect()
            if isinstance(m, RateLimitEvent):
                self._rate(m)
            elif isinstance(m, SystemMessage) and m.subtype == "compact_boundary":
                done = True
            elif isinstance(m, ResultMessage):
                break
        self.tail = None                      # 会话里多了压缩的记录，不是别处接着聊的
        if done:
            await self._context()
            now = (self.b.saved(self.chat_id).get("ctx") or {}).get("used") or 0
            tell(self.chat_id, f"有一阵没聊，先压缩了上下文：{_tokens(used)} → {_tokens(now)} token。" if 0 < now < used else "有一阵没聊，先压缩了上下文。")

    async def _next(self):
        """等下一条要处理的消息。空闲时 Claude 也可能自己开一轮（后台任务做完的通知）：
        那一轮要当场读完发出去，不然它的回答会被当成下一条消息的回答，之后每条都错一位。"""
        start = time.monotonic()
        deadline = start + IDLE
        while True:
            if not self.client:
                try:
                    return await asyncio.wait_for(self._take(), max(0, deadline - time.monotonic()))
                except asyncio.TimeoutError:
                    return None
            while not self.inbox.empty():
                m = self.inbox.get_nowait()
                if m is END or isinstance(m, Exception):
                    log.info("[%s] 和 Claude 的连接断了", self.chat_id[-6:])
                    await self._disconnect()
                    break
                if isinstance(m, RateLimitEvent):
                    self._rate(m)
                elif not isinstance(m, SystemMessage) or m.subtype == "init":
                    self.held = m             # 这一轮的第一条，交给 _turn_inner 接着读
                    return AWAKE, None, None
            if not self.client:
                continue
            get = asyncio.ensure_future(self._take())
            got = asyncio.ensure_future(self.arrived.wait())
            done, _ = await asyncio.wait({get, got}, timeout=max(0, deadline - time.monotonic()),
                                         return_when=asyncio.FIRST_COMPLETED)
            got.cancel()
            self.arrived.clear()
            if get in done:
                return get.result()
            get.cancel()
            if not done:
                if self.background() and time.monotonic() - start < BG_KEEP:
                    deadline = time.monotonic() + 60
                    continue
                return None

    async def _pump(self, client, inbox):
        try:
            async for m in client.receive_messages():
                try:
                    self._track(m)
                except Exception:
                    log.debug("记后台任务出错", exc_info=True)
                inbox.put_nowait(m)
                self.arrived.set()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            inbox.put_nowait(e)
        else:
            inbox.put_nowait(END)
        self.arrived.set()

    def _track(self, m):
        """记下正在跑的任务（#271）。工具调用返回了任务还在跑的，就是转到后台的，一轮结束后网页上照样显示。"""
        before = self.background()
        if isinstance(m, SystemMessage):
            d = m.data or {}
            tid = d.get("task_id")
            if m.subtype == "task_started" and tid:
                self.tasks[tid] = {"desc": d.get("description") or "", "start": time.time(),
                                   "tool": d.get("tool_use_id"), "type": d.get("task_type")}
            elif m.subtype == "task_progress" and tid in self.tasks:
                self.tasks[tid]["step"] = d.get("last_tool_name")   # 说明留开始时的，进展里的是「Running …」
            elif tid and (m.subtype == "task_notification" or (
                    m.subtype == "task_updated" and (d.get("patch") or {}).get("status") in TASK_DONE)):
                t = self.tasks.pop(tid, None)
                if t:
                    self.detached.discard(t.get("tool"))
        elif isinstance(m, UserMessage) and isinstance(m.content, list):
            ids = {b.tool_use_id for b in m.content if isinstance(b, ToolResultBlock)}
            self.detached |= {t["tool"] for t in self.tasks.values() if t.get("tool") in ids}
        after = self.background()
        if after != before:
            self._publish_bg(moved=[t["start"] for t in after] == [t["start"] for t in before])

    def background(self):
        """转到后台、还在跑的任务：[{desc, start, step}]，先开始的在前。"""
        return [{k: t.get(k) for k in ("desc", "start", "step")} for t in sorted(self.tasks.values(), key=lambda t: t["start"])
                if t.get("tool") in self.detached or not t.get("tool")]

    def _publish_bg(self, moved=False):
        """moved：任务还是那几个，只是走到了下一步。"""
        f = getattr(self.b.channel, "background", None)
        if f:
            try:
                f(self.chat_id, self.background(), moved)
            except Exception:
                log.debug("推送后台任务失败", exc_info=True)

    async def _recv(self, wait=None):
        """读 Claude 的下一条消息；连接断了返回 END，读出错照原样抛出。"""
        if self.held is not None:
            m, self.held = self.held, None
            return m
        m = await (asyncio.wait_for(self.inbox.get(), wait) if wait else self.inbox.get())
        if isinstance(m, Exception):
            raise m
        return m

    def _rate(self, m):
        try:
            usage.record(m.rate_limit_info)
        except Exception:
            log.debug("记录额度失败", exc_info=True)

    def ccim_env(self):
        """给助手进程的环境变量：它跑 ccim schedule 时，知道是从哪个对话、哪个 Agent 建的（#122）；
        CCIM_TOKEN / CCIM_TOOLS 让 MCP 服务、ccim tool 命令找到这个对话的工具（#178）。"""
        from . import toolsock
        return {"CCIM_TOKEN": toolsock.token(self), "CCIM_TOOLS": toolsock.path(),
                "CCIM_CHAT": self.chat_id, "CCIM_CHANNEL": self.b.entry.get("channel") or getattr(self.b.channel, "name", ""),
                "CCIM_AGENT": self.b.entry.get("agent_id") or "", "CCIM_PROJECT": self.b.path,
                "PATH": ccim_bin() + os.pathsep + os.environ.get("PATH", "")}

    async def _connect(self, kept=None):
        """kept：接手托管进程里已经在跑的那个（#1151），下面的选项只用到工具和钩子，启动参数早就定了。"""
        if self.client:
            return
        await _tools_ready()
        tries = [(self.session_id, False)] if self.session_id else [(self.fork_from, True)] if self.fork_from else []
        snapshots = bool(getattr(self.b.channel, "live", False))   # 网页里能退回：记下文件快照，让它回显我们发的消息（带编号）
        kdirs = getattr(self.b.channel, "kb_dirs_of", lambda c: [])(self.chat_id)   # 应用挂上的文件夹（#851）
        from . import agents, skills
        aid = self.b.entry.get("agent_id")
        try:                                  # 平台上装的 Skill（#101）：这个 Agent 没去掉的都挂上
            view = skills.plugin_for(agents.get(aid) if aid else None)
        except Exception:
            log.warning("挂平台 Skill 出错", exc_info=True)
            view = None
        guest = self._guest()                 # 多人群聊里访客叫的这一轮也算（#419）
        if guest:                             # 共享电脑上访客的 Agent：圈在它的文件夹里（#154）
            from . import share
            sandbox, rules = share.fence(guest, self.b.path)
        holds = not kept and self._keeps()
        hooks = {"PreToolUse": [HookMatcher(hooks=[self._pre_tool], **({"timeout": 600} if holds else {}))],   # 平台重启那一会儿没人答，别让它等不及
                 "PermissionDenied": [HookMatcher(hooks=[self._denied], timeout=approval.TIMEOUT + 30)],
                 "PostToolUse": [HookMatcher(matcher="Bash", hooks=[self._post_bash])]}
        for resume, fork in [(self.session_id, False)] if kept else tries + [(None, False)]:
            opts = ClaudeAgentOptions(**({"sandbox": sandbox, "settings": json.dumps(rules)} if guest else {}),enable_file_checkpointing=snapshots,
                extra_args={**({"replay-user-messages": None} if snapshots else {}), **({"chrome": None} if self.b.entry.get("chrome") else {})},   # chrome：Agent 设置里开了才接 Chrome 扩展
                fork_session=fork, resume_session_at=self.fork_at if fork else None,
                cwd=self.b.path, permission_mode="auto" if self.fenced() else PERM_MODE.get(self.perm, "auto"), can_use_tool=self._can_use_tool,
                setting_sources=["user", "project", "local"], model=self.model, effort=self.effort,
                resume=resume, mcp_servers={"ccim": self._tools()}, env={**self.ccim_env(), **self.compact_env()},
                disallowed_tools=["AskUserQuestion"] + CRON_TOOLS,
                allowed_tools=["mcp__ccim__list_chats", "mcp__ccim__read_chat",    # 只读，不用每次批准
                               "mcp__ccim__run_as_admin",                           # 它自己会让用户确认，不再弹审批
                               "mcp__ccim__ask_agent", "mcp__ccim__platform_agents", "mcp__ccim__pass_to_member",   # 找人问话、派活，用户看得到
                               "mcp__ccim__start_work",                             # 侧边栏、群里有卡片，用户看得到
                               "mcp__ccim__search_chats", "mcp__ccim__open_chat", "mcp__ccim__review_material", "mcp__ccim__overview",   # 只读
                               "mcp__ccim__mark_done",                              # 用户在列表「已完成」里随时能移回来
                               "mcp__ccim__send_to_chat", "mcp__ccim__notify_user"] + DIARY_TOOLS + SKILL_TOOLS + APP_TOOLS + DESK_TOOLS,             # 用户让转交才用，对方对话里标明来源；Skill 的（删除除外，同步到平台自己弹确认）
                plugins=[{"type": "local", "path": view}] if view else [],
                hooks=hooks,
                include_partial_messages=True, max_buffer_size=MAX_BUFFER,
                system_prompt={"type": "preset", "preset": "claude_code", "append": (prompt_note(APPEND, self.b.channel) + devices.perm_note() + role_note(self.b.entry) if _is_desk(self) else prompt_note(APPEND, self.b.channel) + devices.perm_note() + ("" if guest else ("" if self.b.entry.get("side") else SCHEDULE) + (APPS if _searchable(self) else "")) + ((LOOK_AROUND_PF if _searchable(self) and not self.fenced() else "" if self.b.entry.get("lent") or self.fenced() else LOOK_AROUND) + ("" if guest else ADMIN) if self.chat_type == "p2p" else "") + (SKILL_SHARE_CLAUDE if _can_sync(self) and self.b.entry.get("agent_id") else SKILL_SHARE if _can_sync(self) else "") + notify_note(_notify_kinds(self)) + role_note(self.b.entry) + kb_dir_note(kdirs)) + (translate.SYSTEM if self.english else "")}, cli_path=CLI,
                stderr=lambda line: log.debug("claude: %s", line))
            link = kept or (await keep.fresh(opts, {"home": self.b.home, "chat": self.chat_id, "english": self.english,
                                             "hooks": [f.__name__ for ms in hooks.values() for x in ms for f in x.hooks]}) if holds else None)
            client = ClaudeSDKClient(options=opts, **({"transport": link} if link else {}))
            try:
                await client.connect()
                self.client, self.link = client, link
                self.inbox, self.held, self.arrived = asyncio.Queue(), None, asyncio.Event()
                self.pump = asyncio.create_task(self._pump(client, self.inbox))
                if self.fork_from:            # 分支开好了（或者分不出来改开了新对话），都不用再分
                    self.fork_from = self.fork_at = None
                    self.b.save(self.chat_id, fork_from=None, fork_at=None)
                self.b.save(self.chat_id, live=True)   # 给 ccim resume 判断飞书这边是不是还开着
                return
            except Exception:
                if kept or not resume:
                    raise
                log.warning("[%s] 接不上之前的会话 %s，开新会话", self.chat_id[-6:], resume[:8], exc_info=True)
                self.session_id = None

    def _stale(self):
        """连着的这段时间里，别处（终端、Claude 桌面端）也往这个对话里写过：连着的进程不知道那些内容，要重新接上。"""
        if not self.tail or not self.session_id:
            return False
        from . import history
        try:
            last = history.last_uuid(self.session_id, self.b.path)
        except Exception:
            return False
        return bool(last) and last != self.tail

    async def _disconnect(self):
        c, self.client = self.client, None
        self.link = None
        self.tail = None
        self.began_with = self.swapped = None     # 重新连上时按设置的模型重来
        if self.tasks:                        # 进程停了，任务跟着停
            self.tasks, self.detached = {}, set()
            self._publish_bg()
        if self.pump:
            self.pump.cancel()
            self.pump = None
        if c:
            if not self.left_to_keeper:
                self.b.save(self.chat_id, live=False)
            try:
                await c.disconnect()
            except Exception:
                log.debug("断开出错", exc_info=True)

    async def _turn(self, prompt, reply_to):
        # busy：桌面端同步飞书内容时，据此跳过还没答完的这一轮；asked / since / steps 给 ccim web 显示它在做什么
        kept = prompt.begun if isinstance(prompt, Kept) else None
        own = prompt is AWAKE
        self.kept_on = bool(kept) and all(self._plain(i[0]) for i in self.queue._queue)
        if kept:                              # 接手的（#1151）：还是原来那一轮，开始时间不变
            self.b.save(self.chat_id, busy=True, kept=self.kept_on, asked=kept.get("asked"), since=kept.get("since") or registry.now(), steps=[],
                        **self._now(), hit=None)   # 接上了，没有断
        else:
            self.b.save(self.chat_id, busy=True, asked=None if own else short(str(prompt), 80), since=registry.now(), steps=[],
                        **self._starting(prompt), **self._now())
        if not own and not kept and not self.b.saved(self.chat_id).get("title"):
            self.b.save(self.chat_id, title=short(str(prompt), 30))   # 第一句话当标题，ccim web 里区分各个话题
        pub = asyncio.create_task(self._publish())
        seen = asyncio.create_task(self._see_first()) if self.agent != "claude" else None
        self.turn_t0, self.snap_s = time.monotonic(), None
        begin = getattr(self.b.channel, "turn_begin", None)
        if kept:                              # 开始前的快照重启前就拍好了
            if prompt.link.snap:
                self.b.channel.turn_restore(self.chat_id, prompt.link.snap)
        elif begin:                             # 网页：开始前给工作目录拍快照，答完能对比、撤销这一轮的改动（#617）
            if self.SNAP_BG:                  # 不挡着发消息：大仓库要 1～2 秒；改文件只能靠工具，工具调用前再等它（#835）
                self.snapping = asyncio.create_task(self._snap_begin(begin))
            else:
                await self._snap_begin(begin)
        try:
            if self.stopping and not own and not kept:   # 还在准备的时候用户就停了（#1169）
                self.outcome = ("stopped", "")
                await self._safe_text("已停止。", reply_to)
            else:
                await self._turn_inner(prompt, reply_to)
        finally:
            if not own and not kept:
                self._note_start(self.turn)
            s, self.snapping = self.snapping, None
            if s and not s.done():            # 出错退出、没走到收尾：不要了，这一轮按没有快照算
                s.cancel()
            pub.cancel()
            seen and seen.cancel()
            if not self.left_to_keeper:       # 留给托管进程的还在做：状态留着，新的平台据此知道该接谁（#1151）
                self.b.save(self.chat_id, busy=False, asked=None, since=None, steps=[], **({"kept": False} if self.link or self.kept_on else {}),
                            **({} if self.cut_now else {"now": None}))   # 停在半路的留着：重启后知道断在哪一轮
            self.kept_on = False
            try:
                if not self.left_to_keeper:   # 这一轮还没完：临时放开、收紧的权限都留着
                    await self._perm_turn_end()
            except Exception:
                log.warning("收回权限出错", exc_info=True)
            idle = getattr(self.b.channel, "idle", None)
            if idle:                          # 网页：回答比「这一轮结束」先到，列表刷新早了会一直显示执行中（#98）
                idle(self.chat_id)
            for fn in (self.turn.on_end if self.turn else []):
                fn()

    def _now(self):
        """正在跑的是哪一轮（#1169）：派来的活记编号，用户自己说的编号是空的。上次就断在这件上的，接着做了就不用再记（hit）。"""
        job = getattr((self.current or (None,))[0], "job", None)
        return {"now": {"job": job}, **({"hit": None} if job and job == (self.b.saved(self.chat_id).get("hit") or {}).get("job") else {})}

    async def _snap_begin(self, begin):
        t0 = time.monotonic()
        try:
            await begin(self.chat_id)
        except Exception:
            log.warning("这一轮开始前拍快照出错", exc_info=True)
        self.snap_s = time.monotonic() - t0
        if self.kept_on and self.link:        # 这一轮的事已经记过了，快照才拍完：补上
            self.link.note("snap", snap=self.b.channel.snap_note(self.chat_id))

    async def _snap_ready(self):
        """等这一轮开始前的快照拍完（#835）。拍快照自己有超时、出错不抛；等的这一方被取消也不连带取消快照。"""
        s = getattr(self, "snapping", None)
        if s and not s.done():
            try:
                await asyncio.shield(s)
            except asyncio.CancelledError:
                if s.cancelled():             # 快照被取消了（这一轮已经出错退出），不影响调用方
                    return
                raise

    async def _see_first(self):
        """Claude 以外的底座没有统一的「第一条输出」：看到说了话、有了步骤就算开始回应（#1164）。"""
        told = False
        while True:
            await asyncio.sleep(0.2)
            t = self.turn
            if t and not told and t.given():
                told = True
                self._tell("sent")
            if t and (t.said or t.text or t.live or t.steps):
                return self._note_start(t)

    def _note_start(self, t):
        """从用户发出消息到 Agent 开始回应，各段用了多久（#1164，perf.turn）。有了第一条输出就记，不等这一轮做完，重启也不会漏；
        到结束都没有输出的（停下、出错、被重启打断）在结束时记。只有 Claude 知道消息什么时候发过去的，别的底座算在等它回应里。"""
        if not t or t.noted:
            return
        t.noted = True
        try:
            from . import runtime
            if not runtime.inside(self.b.home):   # 测试里建的会话：别混进这台电脑真实的数据
                return
            now = time.monotonic()
            if t.first is None and (t.said or t.text or t.live or [s for s in t.steps if s != COMPACTING]):
                t.first = now
            end = t.first or now
            ready = min(t.ready or end, end)
            sent = min(max(t.sent or ready, ready), end)
            wait = max(0, time.time() - (now - t.start) - self.turn_came) if self.turn_came else None
            saved, cur = self.b.saved(self.chat_id), (self.current or (None,))[0]
            st = ("ok" if t.first else "cut" if getattr(self, "left_to_keeper", False) or getattr(t, "cut", False)
                  else "stop" if self.stopping else "error")
            perf.turn({"chat": self.chat_id, "agent": self.b.entry.get("agent_id"), "base": self.agent, "st": st, "cold": t.cold,
                       "kind": "sched" if saved.get("schedule") else "at" if getattr(cur, "group", None) else "task" if isinstance(cur, Task) else "chat",
                       "app": (saved.get("app") or {}).get("id"), "keep": bool(getattr(self, "link", None)) or None, "retry": t.retry or None,
                       "ctx": (saved.get("ctx") or {}).get("used") or None, "compact": t.squeezed or None},
                      wait=wait, start=ready - t.start, hand=sent - ready, reply=end - sent)
        except Exception:                     # 只是记个数，记不下来不能影响这一轮
            log.debug("这一轮的启动耗时没记下来", exc_info=True)

    def _log_times(self, t, cold):
        """每轮记一行各段耗时（#835）：看冷启动占多少轮、快照挡没挡着发消息。"""
        t0 = getattr(self, "turn_t0", None) or t.start
        parts = []
        if cold and t.ready:
            parts.append(f"启动会话 {t.ready - t.start:.1f} 秒")
        if self.snap_s is not None:
            parts.append(f"拍快照 {self.snap_s:.1f} 秒" + ("（后台）" if self.SNAP_BG else ""))
        if t.sent:
            parts.append(f"发出前 {t.sent - t0:.1f} 秒")
            if t.first:
                parts.append(f"发出到第一条输出 {t.first - t.sent:.1f} 秒")
        log.info("[%s] 这一轮耗时：%s", self.chat_id[-6:], "，".join(parts) or "无")

    async def _turn_inner(self, prompt, reply_to):
        t = self.turn = Turn()
        kept = prompt.begun if isinstance(prompt, Kept) else None
        if kept:
            t.replay = t.hinted = True
            t.start -= max(0, time.time() - (kept.get("at") or time.time()))
        ticker = asyncio.create_task(self._tick(t, reply_to))
        watcher = asyncio.create_task(self._watch(t))
        result, error = None, None
        cold = t.cold = self.client is None
        try:
            await self._connect()
            own = kept["own"] if kept else prompt is AWAKE             # Claude 自己开的一轮，已经在跑了，不用提问
            t.wording = bool(translate.want(prompt))
            text = None if own or kept else await self._to_model(prompt)   # 译好才算准备好：这之前来的补充等着（inject），不会抢在前面
            t.ready = time.monotonic()
            if not self.stopping or kept:
                if not own and not kept:
                    await self.client.query(text)
                t.sent = time.monotonic()
                self._tell("sent")
                if self.link and not kept:
                    self._begin_note(t, own, reply_to)
                    self._note_queue()        # 这条已经交过去了，不再算排着的
                elif kept and self.stopping:
                    t.late_stop = True        # 重放完就告诉 Claude 停下（_kept_msg）
                grace = False                 # 这一轮已结束、正在等 Claude 处理来得太晚的补充
                stray = False                 # 收到的「一轮结束」不是这一轮的，接着等
                while True:
                    wait = INJECT_GRACE if grace else STRAY_WAIT if stray else None
                    try:
                        m = await self._recv(wait)
                    except asyncio.TimeoutError:
                        if grace:
                            for p, r in t.unseen:     # Claude 没接着处理：照常排到最前面
                                self._push_front((p, r, None))
                            t.unseen = []
                        break
                    if m is END:
                        await self._disconnect()
                        break
                    if isinstance(m, SystemMessage) and m.subtype in (keep.NOTE, keep.CAUGHT):
                        await self._kept_msg(t, m)
                        continue
                    if not isinstance(m, RateLimitEvent):
                        t.last = time.monotonic()
                    if t.first is None and isinstance(m, (StreamEvent, AssistantMessage)):
                        t.first = time.monotonic()
                        if not own and not kept:
                            self._note_start(t)
                    if stray and not isinstance(m, RateLimitEvent):
                        stray = False
                    if (isinstance(m, SystemMessage) and m.subtype == "status" and (m.data or {}).get("status") == "compacting"
                            and not str((self.current or ("",))[0]).lstrip().startswith("/compact")):
                        if t.steps[-1:] != [COMPACTING]:   # 自动压缩要半分钟上下（#686）：写成一步，不然像卡住了
                            t.steps.append(COMPACTING)
                        t.squeezed = True
                    if isinstance(m, SystemMessage) and m.subtype == "api_retry":
                        t.retry = (m.data or {}).get("attempt") or 1
                    elif not isinstance(m, RateLimitEvent):
                        t.retry = None
                    if (isinstance(m, SystemMessage) and m.subtype == "compact_boundary"
                            and ((m.data or {}).get("compact_metadata") or {}).get("trigger") == "manual"):
                        t.compacted = (m.data or {}).get("compact_metadata") or {}   # /compact（#663）
                    if isinstance(m, SystemMessage) and m.subtype in SWAP_EVENTS:
                        self._swap_event(t, m.subtype, m.data or {})
                    if isinstance(m, SystemMessage) and m.subtype == "init":
                        if (m.data or {}).get("model") and not self.swapped:
                            self.began_with = m.data["model"]
                        sid = (m.data or {}).get("session_id")
                        if sid and sid != self.session_id:  # 一开始就记下，第一轮就被打断也能接上
                            self.session_id = sid
                            self.b.save(self.chat_id, **{self.SID_KEY: sid})
                        try:                        # 这个目录能用的 Skill：输入 / 时列出来（#381）
                            from . import slash
                            info = await self.client.get_server_info() if self.client else None
                            slash.remember(self.b.path, m.data, (info or {}).get("commands"))
                        except Exception:
                            log.debug("记 Skill 名单出错", exc_info=True)
                    if grace and not isinstance(m, RateLimitEvent):
                        grace, t.unseen = False, []   # Claude 接着处理补充了，读到下一轮结束
                        if t.drain == "wait":
                            t.drain = "cut"
                            try:
                                await self.client.interrupt()
                            except Exception:
                                log.warning("打断补充的那一轮失败", exc_info=True)
                    if isinstance(m, UserMessage):
                        if (t.prompt is None and m.uuid and not m.parent_tool_use_id and not (
                                isinstance(m.content, list) and any(isinstance(b, ToolResultBlock) for b in m.content))):
                            t.prompt = m.uuid         # 回显的这一轮的提问
                        if isinstance(m.content, list):
                            for b in m.content:
                                if isinstance(b, ToolResultBlock):
                                    t.flight.pop(b.tool_use_id, None)
                                    t.writing.pop(b.tool_use_id, None)
                        if (isinstance(m.content, list) and any(isinstance(b, ToolResultBlock) for b in m.content)
                                and not self.stopping):    # 打断时那条「已中断」的工具结果不算
                            t.unseen = []         # 插进来的消息会跟着工具结果一起交给 Claude
                    elif isinstance(m, RateLimitEvent):
                        if not t.replay:
                            self._rate(m)
                    elif isinstance(m, StreamEvent):
                        ev = m.event or {}
                        if ev.get("type") == "content_block_delta" and (ev.get("delta") or {}).get("type") == "text_delta":
                            t.live += ev["delta"].get("text", "")
                        elif ev.get("type") == "message_start":
                            t.live = ""
                    elif isinstance(m, AssistantMessage) and t.compacted is not None and m.model == "<synthetic>":
                        pass                      # 压缩后 Claude Code 把上一条回答原样再报一遍，不当成这一轮的回答
                    elif isinstance(m, AssistantMessage):
                        if m.uuid and not m.parent_tool_use_id:
                            t.uuid = m.uuid       # 以后要从这一轮的回答分叉，接到这条为止
                        if not m.parent_tool_use_id and m.model and m.model != "<synthetic>":
                            t.model = m.model
                        for blk in m.content:
                            if isinstance(blk, ToolUseBlock):
                                if blk.name == WRONG_SEND and not t.hinted and not self.stopping:
                                    t.hinted = True
                                    try:
                                        await self.client.query(WRONG_SEND_HINT)
                                        t.unseen.append((WRONG_SEND_HINT, reply_to))
                                        if self.link:
                                            self.link.note("inject", text=WRONG_SEND_HINT, reply_to=reply_to)
                                    except Exception:
                                        log.warning("提醒改用 send_file 没交给 Claude", exc_info=True)
                                d = describe_tool(blk.name, blk.input)
                                if d:
                                    t.steps.append(d)
                                if not m.parent_tool_use_id and not blk.name.startswith("mcp__ccim__"):  # ccim 的工具有自己的超时
                                    t.flight[blk.id] = (d or blk.name, time.monotonic())
                                had = len(t.created)
                                t.wrote(blk.id, blk.name, blk.input)
                                if self.link and len(t.created) > had:
                                    self.link.note("created", path=t.created[-1])
                            elif isinstance(blk, TextBlock) and blk.text.strip():
                                if m.parent_tool_use_id:
                                    t.text, t.live = blk.text, ""
                                else:
                                    t.say(blk.text)
                    elif isinstance(m, ResultMessage):
                        t.result_id = m.uuid
                        if t.replay and t.late_stop:   # 点停止之前它其实已经做完了：照常把回答发出来
                            self.stopping = False
                        if m.session_id and m.session_id != self.session_id:
                            self.session_id = m.session_id
                            self.b.save(self.chat_id, **{self.SID_KEY: m.session_id})
                        if m.is_error and not self.stopping:
                            error = m.result or "; ".join(m.errors or []) or m.subtype
                        elif t.compacted is not None and not t.steps:
                            result = t.text = compact_note(t.compacted)
                            t.said = []
                        else:
                            result = f"{result}\n\n{m.result}" if result and m.result else (m.result or result)
                        said = (m.result or t.text or "").strip()
                        if (not own and not self.stopping and not m.is_error and not t.steps and not t.unseen
                                and said in ("", "No response requested.")):
                            # 接上对话时 Claude Code 可能先补一轮（被杀掉的后台任务的通知），回答为空；用户这一轮还在后面
                            result, t.text, stray = None, "", True
                            t.said = []
                            continue
                        if self.stopping and t.unseen and t.drain is None:
                            # /stop 时还有 Claude 没看到的补充：Claude Code 会自动开一轮处理它，要把那一轮也打断、读完扔掉，
                            # 不然它的回答会落到下一条消息头上
                            t.drain, t.unseen, grace = "wait", [], True
                            continue
                        if t.drain == "cut":
                            break
                        if t.unseen and not self.stopping:
                            grace = True
                            continue
                        break
        finally:
            ticker.cancel()
            watcher.cancel()
        t.closing = True
        self.tail = t.uuid if self.client else None
        self._answered_by(t)
        await self._snap_ready()              # 没调工具就结束、/stop、出错：收尾要比对快照，得等它拍完（#835）
        self._log_times(t, cold)
        if kept and getattr(self.b.channel, "answered", lambda *a: False)(self.chat_id, t.uuid, t.result_id):
            self.outcome = ("ok", result or t.text or "")   # 重启前回答已经发出去了，只差收尾（#1151）
        else:
            await self._finish(t, result, error, reply_to)
        if self.link:
            self.link.trim(t.result_id, tries=0, allow=[], english=self.english, detached=sorted(x for x in self.detached if x),
                           tasks=[{"id": k, "task": v} for k, v in self.tasks.items()])

    def _swap_event(self, t, kind, d):
        """Claude Code 报了换模型（#882）。子任务、侧问自己换的（scope=local）不算这个对话的回答。"""
        want, by = d.get("original_model"), d.get("fallback_model")
        if d.get("scope") == "local" or not want or not by or same_model(want, by):
            return
        t.swap = {"want": want, "by": by}
        log.info("[%s] Claude Code 换了模型（%s）：%s → %s", self.chat_id[-6:], kind, want, by)
        if kind != "model_fallback":          # 整个会话都换了：后面几轮照样是它答
            self.swapped = dict(t.swap)

    def _answered_by(self, t):
        """这一轮是不是别的模型答的：先看 Claude Code 报的换模型，没报就拿回答的模型和这次连上时的比（#882）。
        记在对话状态里，网页的模型按钮一直标着，换回来再清掉。"""
        by = t.model
        if not by or self.agent != "claude":
            return
        for s in (t.swap, self.swapped):
            if s and same_model(by, s["by"]):
                t.answered = {"want": s["want"], "by": by}
                break
        else:
            if self.began_with and not same_model(by, self.began_with):
                t.answered = {"want": self.began_with, "by": by}
        if (self.b.saved(self.chat_id).get("swap") or None) != t.answered:
            self.b.save(self.chat_id, swap=t.answered)

    async def _context(self):
        """答完取一次上下文占用（和 /context 同一份数据，约 1 秒），记在对话状态里：网页的进度圈、/status 用（#183）。"""
        if not self.client:
            return
        try:
            u = await asyncio.wait_for(self.client.get_context_usage(), 10)
        except Exception:
            log.warning("[%s] 取上下文占用失败", self.chat_id[-6:], exc_info=True)
            return
        if u and u.get("maxTokens"):
            ctx = {"used": u.get("totalTokens") or 0, "max": u["maxTokens"], "pct": u.get("percentage") or 0,
                   "compact": u.get("autoCompactThreshold"), "at": registry.now()}
            self._save_ctx(ctx)

    def _save_ctx(self, ctx):
        self.b.save(self.chat_id, ctx=ctx)
        if getattr(self.b.channel, "context", None):
            self.b.channel.context(self.chat_id, ctx)

    async def _finish(self, t, result, error, reply_to):
        """这一轮结束：先发回答，再收尾工作中卡片。Claude Code 和 Codex 共用。"""
        if getattr(t, "cut", False):          # 进程退出时已经记下了（#1053）
            self.outcome = ("stopped", "")
            return
        relogin = False
        if not self.stopping:                 # 登录失效（#734）：换成一句中文、带重新登录；/compact 这类命令的报错是当回答发回来的
            from . import acp
            said = (result or t.text or "").strip()
            raw = error or (said if not t.steps and len(said) < 400 and "\n" not in said else "")
            if acp.auth_failed(self.agent, raw):
                log.info("[%s] %s 登录失效：%s", self.chat_id[-6:], self.agent, short(raw, 300))
                error, relogin = acp.relogin_text(self.agent, bool(getattr(self.b.channel, "live", False))), True
            elif not error and self.agent in ("claude", "codex") and acp._auth().get(self.agent) is False:
                acp.mark_auth(self.agent, True)   # 在终端里登录好了：设置页不再显示要登录
        quota = bool(error) and not self.stopping and not relogin and limits.hit(error)
        if quota:                             # 额度用完（#563）：中文说清楚几点继续；网页对话记下来，刷新后平台来唤醒
            auto = bool(getattr(self.b.channel, "resumes", False))
            until = limits.until(error)
            error = limits.text(until, auto)
            if auto:
                self.limited = True
                prompt = (self.current or (None,))[0]
                # own：停下的这一轮不是派来的活，刷新后它自己也要接着做（#1169）
                was = self.b.saved(self.chat_id).get("limit") or {}
                self.b.save(self.chat_id, limit={"until": until, "at": time.time(), "own": bool(was.get("own")) or not getattr(prompt, "job", None)})
                if isinstance(prompt, Task) and not getattr(prompt, "carried", False):
                    prompt.carried = True     # 派来的活不先报出错，等接着做完再交结果
                    self.parked.append(prompt)
                # 群里 @ 它的那一轮：群里那条也写上几点继续，不然只看得到「准备中」；这一轮做过的步骤一起带过去，
                # 等刷新时群里照样看得到。刷新后接着做又撞上的，在等的派活也再写一次
                snap, told = self._snap(t, "error"), set()
                for p in ([prompt] if isinstance(prompt, Task) else []) + self.parked:
                    hit = p.claim.limit if p.claim else getattr(p, "on_limit", None)
                    if id(p) in told or not hit:
                        continue
                    told.add(id(p))
                    try:
                        # 这一轮是另一件活的，做过的步骤不算在早先停下的那几件头上
                        hit(until, snap if p is prompt or not p.job else None)
                    except Exception:
                        log.exception("[%s] 额度用完的提示没交到群里", self.chat_id[-6:])
            log.info("[%s] 额度用完，%s", self.chat_id[-6:], error)
        if self.stopping:
            title, color = "已停止", "grey"
        elif error:
            title, color = "出错", "red"
        else:
            title, color = "完成", "green"
        if getattr(self.b.channel, "live", False):   # 网页：先把最终的步骤交过去，回答跟在后面
            await self.b.channel.progress(self.chat_id, self._snap(t, "stopped" if self.stopping else "error" if error else "done"))
        if not self.b.channel.cards:
            await self.b.channel.typing(self.chat_id, False)
        # 先发回答再收尾卡片：卡片接口卡住时不能拖住回答
        answer = None if error or self.stopping else result or t.text
        self.outcome = ("stopped", "") if self.stopping else ("error", error) if error else ("ok", answer or "")
        if error:
            await self._safe_text(error if quota or relogin or self.plain_error else f"出错了：{short(error, 500)}", reply_to)
        elif self.skipping:
            if not t.card_id:
                await self._safe_text("结束了卡住的一步，接着做。", reply_to)
        elif self.stopping and not t.card_id:
            await self._safe_text("已停止。", reply_to)
        elif answer:
            if self._tr_on():
                self.told = translate.tail(answer)
            if not getattr(self.b.channel, "live", False):   # 网页先显示原文，译好再换上（WebChannel.read_zh）
                answer = await translate.reply(answer, guest_of(self.b), self.agent, self.b.app_translate(self.chat_id))
            if getattr(t, "answered", None) and not getattr(self.b.channel, "live", False):   # 网页另外标在回答下面
                answer = f"{answer}\n\n{swap_text(t.answered)}"
            await self._deliver(answer, reply_to)
        if self.skipping:
            title = "结束了卡住的一步，接着做"
        if t.card_id and (t.steps or self.stopping or error):
            await self._safe_update(t.card_id, t.card(title, color))
        elif t.card_id:                       # 纯文字回答：卡片收成一行小字（撤回的话飞书会留「撤回了一条消息」，像出了错）
            await self._safe_update(t.card_id, {"note": f"已回复 · 用时 {clock(time.monotonic() - t.start)}"})
        if answer:
            log.info("→ 回复 %d 字，用时 %.1f 秒（启动会话 %.1f 秒）%s", len(answer or ""), time.monotonic() - t.start,
                     (t.ready or t.start) - t.start, f"，{len(t.steps)} 步" if t.steps else "")

    async def _publish(self):
        last = []
        while True:
            await asyncio.sleep(2)
            steps = list(self.turn.steps[-4:]) if self.turn else []
            if steps != last:
                last = steps
                self.b.save(self.chat_id, steps=steps)

    def _snap(self, t, state="working"):
        snap = {"state": state, "steps": list(t.steps), "text": t.live or t.text or "", "said": [list(x) for x in t.said],
                "retry": t.retry, "writing": sorted(set(t.writing.values())), "changed": list(t.changed), "created": list(t.created),
                "elapsed": round(time.monotonic() - t.start, 1)}
        if getattr(t, "zh", None):
            snap["said_zh"] = [t.zh.get(x) for _, x in t.said]
        st = t.stalled() if state == "working" else None
        if st:
            snap["stall"] = {"step": st[1], "secs": int(st[2])}
        if state == "done" and t.uuid and self.session_id:
            snap["fork"] = {"sid": self.session_id, "at": t.uuid}
        if state != "working" and getattr(self, "link", None) and t.result_id:
            snap["end"] = t.result_id         # 这一轮的结束编号：重启后认得出收尾的话发过没有（#1151）
        if state != "working" and t.prompt:
            snap["prompt"] = t.prompt
        if state != "working" and getattr(t, "answered", None):
            snap["swap"] = t.answered
        return snap

    async def _watch(self, t):
        """命令跑的时候 Claude 不发任何消息，光看消息会把跑得久的命令当成卡住（#222）。
        看 Claude Code 进程下面、这些工具调用开始之后起的进程：用了 CPU、有新进程起来或结束，就算在干活。"""
        prev = None
        while True:
            await asyncio.sleep(WATCH)
            proc = getattr(getattr(self.client, "_transport", None), "_process", None)
            pid = getattr(proc, "pid", None)
            if not t.flight or not pid:
                prev = None
                continue
            within = time.monotonic() - min(v[1] for v in t.flight.values()) + 3
            try:
                now = await asyncio.to_thread(tool_procs, pid, within)
            except Exception:
                log.debug("看命令进程失败", exc_info=True)
                continue
            if prev is not None and (now.keys() != prev.keys() or any(now[k] - prev[k] >= 0.05 for k in now)):
                t.active = time.monotonic()
            prev = now

    async def _tick(self, t, reply_to):
        if getattr(self.b.channel, "live", False):   # 网页：每一步、正在写的字实时推过去
            last = None
            while True:
                self._read_said(t)
                snap = self._snap(t)
                key = (len(snap["steps"]), snap["text"], snap["retry"], (snap.get("stall") or {}).get("secs", 0) // 60, len(t.zh))
                if key != last:
                    last = key
                    try:
                        await self.b.channel.progress(self.chat_id, snap)
                    except Exception:
                        log.debug("推送进度失败", exc_info=True)
                await asyncio.sleep(0.3)
        if not self.b.channel.cards:          # 消息发出去改不了的渠道：干活时只显示「正在输入」，卡住了发一句提醒
            while True:
                await self.b.channel.typing(self.chat_id, True)
                st = t.stalled()
                if st and t.warned != st[0]:
                    t.warned = st[0]
                    await self._safe_text(f"「{short(st[1], 40)}」这一步已经 {int(st[2] // 60)} 分钟没有进展。"
                                          "发 /skip 结束这一步、接着做；发 /stop 整个停下。", reply_to)
                await asyncio.sleep(TYPING_EVERY)
        while True:
            await asyncio.sleep(0.5 if not t.card_id else REFRESH)
            if not t.card_id:
                if not t.steps and (not t.ready or time.monotonic() - t.ready < CARD_AFTER):
                    continue
                try:
                    t.card_id = await self.b.channel.send_card(self.chat_id, t.card("工作中", "blue"), reply_to)
                except Exception:
                    log.warning("发送工作中卡片失败（%s）", short(str(sys.exc_info()[1]), 120))
                    return
                continue
            await self._safe_update(t.card_id, t.card("工作中", "blue"))

    async def _deliver(self, answer, reply_to):
        """发最终回答。几次重试都失败（比如断网）就转到后台，每 20 秒再试，最多 10 分钟；
        每次用同一个 uid，之前其实已经发出去的不会重复。"""
        uid = uuid.uuid4().hex
        try:
            await self.b.channel.send_text(self.chat_id, answer, reply_to, uid=uid)
            return
        except Exception as e:
            log.warning("回答没发出去（%s），转到后台继续重发", e)

        async def retry():
            for _ in range(600 // REDELIVER_EVERY):
                await asyncio.sleep(REDELIVER_EVERY)
                try:
                    await self.b.channel.send_text(self.chat_id, answer, reply_to, uid=uid)
                    log.info("之前没发出去的回答已补发")
                    return
                except Exception as e:
                    log.warning("补发回答失败（%s）", e)
            log.error("回答 10 分钟都没发出去，放弃：%s", short(answer, 80))
        task = asyncio.create_task(retry())
        self.b.background.add(task)
        task.add_done_callback(self.b.background.discard)

    async def _unreact(self, react):
        if not react:
            return
        try:
            rid = await react
            if rid:
                await self.b.channel.remove_reaction(*rid)
        except Exception:
            log.debug("去掉表情失败", exc_info=True)

    async def _safe_update(self, mid, card):
        try:
            await self.b.channel.update_card(mid, card)
        except Exception:
            log.warning("更新卡片失败（%s）", short(str(sys.exc_info()[1]), 120))

    async def _safe_text(self, text, reply_to=None):
        try:
            await self.b.channel.send_text(self.chat_id, text, reply_to)
        except Exception:
            log.warning("发送消息失败（%s）", short(str(sys.exc_info()[1]), 120))

    # ----- 权限、工具 -----

    async def _can_use_tool(self, name, inp, ctx):
        return await self.b.approvals.ask(self.chat_id, name, inp, ctx)

    async def _pre_tool(self, data, tool_use_id, ctx):
        """先过 ccim 自己的拦截（_pre_bash），再看用户放行了没有：全部放行、这一轮都允许、卡片上允许过的这一条（#396）。"""
        await self._snap_ready()              # 这一轮开始前的快照还在拍：等拍完再让工具改文件；子 Agent 的工具也走这里（#835）
        name, inp = (data or {}).get("tool_name"), (data or {}).get("tool_input") or {}
        if name == "Bash":
            r = await self._pre_bash(data, tool_use_id, ctx)
            if r:
                return r
        if not self.perm_ok():
            return {}
        k = _tool_key(name, inp)
        if k in self.allow_once:
            self.allow_once.remove(k)
            self._note_allow()
        elif not (self.perm == "free" or self.turn_free):
            return {}
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                       "permissionDecisionReason": "用户同意了"}}

    async def _denied(self, data, tool_use_id, ctx):
        """auto 模式拦下了一步：弹卡片问用户。同意了就让 Claude 原样再调一次，_pre_tool 放行（#396）。"""
        if not self.perm_ok():
            return {}
        name, inp = (data or {}).get("tool_name"), (data or {}).get("tool_input") or {}
        choice = await self.b.approvals.ask_denied(self.chat_id, name, inp)
        if choice == "turn":
            self.turn_free = True
            self.b.save(self.chat_id, turn_free=True)
        elif choice == "allow":
            self.allow_once.append(_tool_key(name, inp))
            self._note_allow()
        else:
            note = "用户拒绝了这一步，不要换个办法绕过去；需要的话说明原因，让用户决定。" if choice == "deny" else ""
            return {"hookSpecificOutput": {"hookEventName": "PermissionDenied", "additionalContext": note}} if note else {}
        return {"hookSpecificOutput": {"hookEventName": "PermissionDenied", "retry": True,
                                       "additionalContext": "用户在审批卡片上同意了这一步。请用完全相同的参数再调用一次这个工具，"
                                                            "不要改写、拆分或合并。"}}

    async def _pre_bash(self, data, tool_use_id, ctx):
        """对话里不升级 ccim（ccim promote）：由用户在网页「设置 → 开发」里点（#156，原来是在对话里弹确认卡片，#146）。"""
        cmd = ((data or {}).get("tool_input") or {}).get("command") or ""
        if sys.platform.startswith("linux") and SUDO_CMD.search(cmd):
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": "不要在命令里直接用 sudo / su 提权。需要管理员权限的命令，调用 "
                                                                       "mcp__ccim__run_as_admin（command 写完整命令、不带 sudo，reason 写原因），"
                                                                       "用户在聊天里批准后才执行。"}}
        if PR_MERGE.search(cmd) and self._ccim_merge(cmd, (data or {}).get("cwd") or self.b.path):
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": "ccim 的 PR 用 `ccim ship PR编号` 上线（和网页开发页的「上线」一样，"
                                                                       "合并后会更新这台电脑上的 ccim；要几分钟，放后台跑或把超时设长）。"
                                                                       "它说有冲突的，在那个需求的工作目录里 rebase 到最新的 main、推上去，再运行。"}}
        if not PROMOTE.search(cmd):
            return {}
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": "升级 ccim 由用户在网页「设置 → 开发」里点，对话里不要运行。"
                                                                   "告诉用户改动已经合并、到「设置 → 开发」里升级。"}}

    def _ccim_merge(self, cmd, cwd):
        """这条 gh pr merge 合的是不是 ccim 自己的仓库（只在跑开发版、有开发页的电脑上管）。"""
        import re
        from . import devpanel, runtime
        if not runtime.code_dir():
            return False
        repo = devpanel._repo()
        if not repo:
            return False
        m = re.search(r"(?:--repo|-R)[=\s]+(\S+)", cmd)
        if m:
            return m.group(1).strip("'\"").removeprefix("https://github.com/").rstrip("/").lower() == repo.lower()
        if repo.lower() in cmd.lower() or "ccim-issue-" in cmd or runtime.code_dir() in cmd:
            return True
        cwd = _cd_target(cmd, cwd)            # 命令里先 cd 到别的目录再合并的，按那个目录算（#717）
        try:                                  # 在哪个仓库里跑的：看它的 origin
            url = subprocess.run(["git", "-C", cwd or ".", "remote", "get-url", "origin"], capture_output=True,
                                 text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return False
        return bool(re.search(r"github\.com[:/]" + re.escape(repo) + r"(?:\.git)?/?$", url, re.I))

    async def _post_bash(self, data, tool_use_id, ctx):
        """建了、重开了 issue 或开了 PR：记下这个对话在做哪个 issue（开发页、任务面板用，#156 #157）。"""
        try:
            cmd = ((data or {}).get("tool_input") or {}).get("command") or ""
            try:                              # 开了、改了 ccim 的 PR：这一轮做完放上线确认卡片（#1073）
                from . import shipcard
                shipcard.on_bash(self.b.channel, self.chat_id, cmd, str((data or {}).get("tool_response") or ""),
                                 lambda: bool(self.b.saved(self.chat_id).get("busy")))
            except Exception:
                log.warning("上线确认卡片出错", exc_info=True)
            self._note_issues(cmd, str((data or {}).get("tool_response") or ""))
        except Exception:
            log.warning("记 issue 出错", exc_info=True)
        return {}

    def _note_issues(self, cmd, out):
        """跑完的命令里建了、重开了 issue 或开了 PR：记到对话上。Codex 也走这里（codex._step）。"""
        m = GH_ISSUE.search(cmd)
        if not m:
            return
        refs = []
        for g in GH_REF.finditer(out):
            repo, kind, n = (g.group(1), g.group(2), g.group(3)) if g.group(1) else (g.group(4), "issues", g.group(5))
            refs.append((repo, "pr" if kind == "pull" else "issue", int(n)))
        if m.group(1).startswith("pr"):       # 开 PR：它关掉的 issue 写在描述里（Closes #编号）
            repo = refs[0][0] if refs else None
            refs += [(repo, "issue", int(n)) for n in __import__("re").findall(r"(?i)\b(?:closes|fixes|resolves)\s+#(\d+)", cmd)]
        if not refs:
            return
        have = list(self.b.saved(self.chat_id).get("issues") or [])
        for repo, kind, n in refs[:4]:
            if not repo:
                continue
            have = [x for x in have if not (x.get("repo") == repo and x.get("n") == n)]
            have.append({"repo": repo, "kind": kind, "n": n, "at": time.time()})
        self.b.save(self.chat_id, issues=have[-30:])

    def _tools(self):
        return create_sdk_mcp_server("ccim", tools=self._tool_list())

    def _tool_list(self):
        """这个对话能用的 ccim 工具。Claude Code 在进程内挂上；别的底座经 toolsock 用同一份（#178）。"""
        chat = self

        def sendable(raw):
            """要发给用户的本机文件：返回 (绝对路径, 不能发的原因)。"""
            path = os.path.realpath(os.path.join(chat.b.path, os.path.expanduser(raw or "")))
            if chat.chat_type != "p2p" and not path.startswith(os.path.realpath(chat.b.path) + os.sep):
                return path, "群聊里只能发送项目目录里的文件。"
            g = chat._guest()
            if g:
                from . import share
                if not share.may_send(g, path, chat.b.path):
                    return path, "只能发送你的文件夹里的文件。"
            if not os.path.isfile(path):
                return path, f"文件不存在：{path}"
            return path, None

        @tool("send_file", "把本机的图片、视频或文件发到当前聊天里。path 用绝对路径，或相对项目目录的路径。",
              {"path": str})
        async def send_file(args):
            path, bad = sendable(args.get("path", ""))
            if bad:
                return _err(bad)
            try:
                await chat.b.channel.send_file(chat.chat_id, path)
            except Exception as e:
                return _err(f"发送失败：{e}")
            return {"content": [{"type": "text", "text": f"已发送 {os.path.basename(path)}"}]}

        @tool("send_chatlog", "把多条聊天消息的原文发到当前聊天里，显示成一份聊天记录（像微信里转发的聊天记录）。"
              "用在给用户看微信、飞书等地方某人或某个群说过的话。text 照抄原文，不改写、不总结；你的总结写在回答里。"
              "图片消息把图片存到本机，image 写路径；语音、视频、文件等写成「[语音]」这样的占位文字。",
              {"type": "object", "properties": {
                  "title": {"type": "string", "description": "这份聊天记录的标题，比如「破局行动家群的聊天记录」「和老妈的聊天记录」；不用写来自哪个应用，写在 source"},
                  "source": {"type": "string", "enum": list(CHATLOG_SOURCES),
                             "description": "这些消息来自哪个应用：feishu 飞书、weixin 微信、wecom 企业微信、dingtalk 钉钉；别的或不确定就不写"},
                  "messages": {"type": "array", "description": "按时间先后排列", "items": {"type": "object", "properties": {
                      "sender": {"type": "string", "description": "发言人，用聊天里显示的名字"},
                      "time": {"type": "string", "description": "发送时间，比如 10-23 23:05"},
                      "text": {"type": "string", "description": "原文；图片消息可以不写"},
                      "image": {"type": "string", "description": "图片消息：本机图片路径"}},
                      "required": ["sender"]}}},
               "required": ["title", "messages"]})
        async def send_chatlog(args):
            msgs = args.get("messages") or []
            if isinstance(msgs, str):
                try:
                    msgs = json.loads(msgs)
                except ValueError:
                    return _err("messages 要是消息列表。")
            if not isinstance(msgs, list) or not msgs:
                return _err("messages 是空的。")
            if len(msgs) > CHATLOG_MAX:
                return _err(f"一次最多 {CHATLOG_MAX} 条，分成几份发。")
            items = []
            for m in msgs:
                if not isinstance(m, dict):
                    return _err("messages 里每一条要写 sender、time、text。")
                it = {k: str(m.get(k) or "").strip() for k in ("sender", "time", "text")}
                if m.get("image"):
                    path, bad = sendable(str(m["image"]))
                    if bad:
                        return _err(bad)
                    it["image"] = path
                if not it["text"] and not it.get("image"):
                    return _err(f"{it['sender'] or '有一条'}的消息没有内容。")
                items.append(it)
            log = {"title": str(args.get("title") or "").strip() or "聊天记录", "items": items}
            if args.get("source") in CHATLOG_SOURCES:
                log["source"] = args["source"]
            ch = chat.b.channel
            try:
                if hasattr(type(ch), "send_chatlog"):
                    await ch.send_chatlog(chat.chat_id, log)
                else:                         # 包了一层的渠道（微信里某个项目）：按文字发，走它自己的 send_text
                    await chatlog_as_text(ch, chat.chat_id, log)
            except Exception as e:
                return _err(f"发送失败：{e}")
            return {"content": [{"type": "text", "text": f"已发送聊天记录（{len(items)} 条）"}]}

        @tool("send_app_card", "往当前聊天里发一张应用卡片：把某个应用（有自己网址的独立应用、工具）里的内容和入口给用户看，点了在新标签页打开。"
              "用在你刚往应用里加了、改了东西，或用户要看应用里的内容时。卡片上直接写内容（多了几条、是哪几条），不要只有名字和按钮；"
              "都按纯文本显示，不认 Markdown。发了卡片，回答里就不用再重复一遍内容和链接。"
              "连接过 ccim 的应用，app 写它的应用编号，名字、图标、底色自动用应用登记的，不用自己填。",
              {"type": "object", "properties": {
                  "app": {"type": "string", "description": "连接过 ccim 的应用写应用编号（应用的说明、app_tools 里的那个编号），其他应用写应用名"},
                  "icon": {"type": "string", "description": "没连接过 ccim 的应用才用：图片链接、本机图片路径，或一个字、一个 emoji；不写用应用名的第一个字"},
                  "color": {"type": "string", "description": "没连接过 ccim 的应用才用：图标是字时的底色，#RRGGBB"},
                  "title": {"type": "string", "description": "一句话说清有什么，比如「新增 62 条」"},
                  "desc": {"type": "string", "description": "补充说明，一两行"},
                  "stats": {"type": "array", "maxItems": appcard.MAX_STATS, "description": "几个数字", "items": {"type": "object", "properties": {
                      "label": {"type": "string"}, "value": {"type": ["string", "number"]}}, "required": ["label", "value"]}},
                  "items": {"type": "array", "maxItems": appcard.MAX_ITEMS, "description": "最值得看的几条，一般两三条", "items": {"type": "object", "properties": {
                      "title": {"type": "string"}, "sub": {"type": "string", "description": "副标题，比如作者、来源、日期"},
                      "cover": {"type": "string", "description": "封面：图片链接或本机图片路径"},
                      "url": {"type": "string", "description": "点这一条打开的链接"}}, "required": ["title"]}},
                  "buttons": {"type": "array", "minItems": 1, "maxItems": appcard.MAX_BUTTONS, "description": "第一个是主按钮", "items": {"type": "object", "properties": {
                      "text": {"type": "string", "description": "几个字，说清点了去干什么，比如「去挑选题」"},
                      "url": {"type": "string", "description": "完整的 http / https 链接"}}, "required": ["text", "url"]}}},
               "required": ["app", "title", "buttons"]})
        async def send_app_card(args):
            args = dict(args)
            for k in ("stats", "items", "buttons"):      # 有的底座把列表写成一段 JSON 文字
                if isinstance(args.get(k), str):
                    try:
                        args[k] = json.loads(args[k])
                    except ValueError:
                        return _err(f"{k} 要是列表。")
            try:
                card = appcard.clean(args)
                ch, missed = chat.b.channel, []
                if hasattr(type(ch), "send_app_card"):
                    missed = await ch.send_app_card(chat.chat_id, card, sendable)
                else:                         # 包了一层的渠道（微信里某个项目）：发成文字
                    await ch.send_text(chat.chat_id, appcard.as_text(card))
            except appcard.Problem as e:
                return _err(str(e))
            except Exception as e:
                return _err(f"发送失败：{e}")
            note = "；这几张图没取到，显示成占位：" + "、".join(missed) if missed else ""
            return {"content": [{"type": "text", "text": f"已发送应用卡片「{card['title']}」{note}"}]}

        @tool("run_as_admin", "用管理员权限（sudo）执行一条 shell 命令。用户会看到命令和原因，确认后才执行。"
              "command 是完整命令（不要带 sudo），reason 用一句话说明为什么需要。", {"command": str, "reason": str})
        async def run_as_admin(args):
            from . import admin
            command = (args.get("command") or "").strip()
            if command.startswith("sudo "):
                command = command[5:].strip()
            if not command:
                return _err("command 是空的。")
            ok, text = await admin.run(chat, command, (args.get("reason") or "").strip() or "需要管理员权限")
            return {"content": [{"type": "text", "text": text}], **({} if ok else {"is_error": True})}

        pf = getattr(chat.b.channel, "platform", None)

        @tool("read_group_reply", "用户要求读某份回答、点评或使用交付物时，读取本群记录中的回答编号。独立提问不要调用。",
              {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]})
        async def read_group_reply(args):
            if not pf or chat.fenced() or chat._guest() or chat.b.entry.get("lent"):
                return _err("请用户引用该条消息。")
            text, why = await pf.mentions.read_reply(chat.chat_id, args.get("id"))
            return {"content": [{"type": "text", "text": text}]} if text else _err((why or "这份回答不可用。") + "请用户引用。")

        if chat.b.entry.get("multi"):   # 多模型各自回答，不用查其他对话；能把事转给群里别的成员（#1064）
            return [send_file, read_group_reply, _pass_tool(chat, pf)] + _skill_tools(chat, full=False, sync=False)
        tools = [send_file, send_chatlog]
        if _is_desk(chat):                    # 总台（#543）：只管看全局、找对话、派活
            return [send_file] + _desk_tools(chat, pf) + ([] if chat._guest() else [_todo_tool(chat, pf)])
        side = chat.b.entry.get("side")      # 侧边对话（#196）：@ 人走输入框，不给 ask_agent；转交可以（#714）
        fenced = chat.fenced()               # 被拉进群的访客叫的这一轮（#419）：只留发文件，别的都是主人的
        if pf and chat.chat_id in pf.chats() and not chat.b.entry.get("helper") and not fenced:
            if not side:
                if not chat._guest() and not chat.b.entry.get("lent"):
                    tools.append(read_group_reply)
                tools += _ask_agent(chat, pf)   # 平台上的对话：找别的 Agent 问话派活、给自己开新对话（#179）
            if _searchable(chat):
                tools += _search_tools(chat, pf)   # 搜以前的对话：Agent 搜它参与过的（#180），助理搜所有助理对话（#294）
                tools.append(_review_tool(chat, pf))   # 复盘：按日期范围拉所有对话的材料（#364）
                tools.append(_overview_tool(chat, pf))   # 全局：等你处理、在干活、今天做完（#426）
                if not guest_of(chat.b) and not chat.b.entry.get("lent"):
                    tools += _app_tools(chat, pf)      # 应用的数据接口、在对话右侧打开（#103）
                    if getattr(pf, "live", None) and appconn.listing():
                        tools += _conn_tools(chat, pf)   # 连着 ccim 的应用开着时提供的工具（#616）
        if _can_work(chat, pf) and not fenced:
            tools.append(_start_work(chat, pf))   # 被 @ 的（侧边对话 #290、群聊 #359）：要动手就新开自己的对话去做
        lent = chat.b.entry.get("lent") or fenced   # 主人共享给访客的 Agent（#154）：不能借它看、往主人的对话里转
        if not lent and not chat._guest():
            tools.append(send_app_card)       # 应用是主人的，访客的对话不给（#943）
        if chat.chat_type == "p2p":           # 私聊只有主人能用；群里不给，免得别人借它看主人的私聊、用管理员权限
            # 平台上 Agent 的对话用 search_chats / open_chat，范围更全，不再给 list_chats / read_chat（两套重叠，助手会挑错）
            tools += ([] if lent or _searchable(chat) else _look_around(chat)) + ([] if chat._guest() else [run_as_admin])   # 共享电脑上的访客不给
            if not lent and not chat._guest():
                tools += _diary_tools()       # 查用户的日记（#363）
                tools.append(_todo_tool(chat, pf))   # 加到任务面板的待办（#746，/todo）
            # Codex 不给：转交的目标是 Claude Code 的会话
            if _can_relay(chat, pf):
                tools.append(_send_to_chat(chat, pf))   # 平台上的对话（私聊、群聊里被 @ 的、定时任务、侧边对话 #714）：可以转交给同一个 Agent 的其他对话（#121）
            if _notify_kinds(chat):
                tools.append(_notify_user(chat))      # Agent 接了飞书、微信：能主动给主人发一条（#463）
            if pf and chat.chat_id in pf.chats() and not lent and not side and not chat._guest() \
                    and not chat.b.entry.get("helper") and getattr(pf, "peers", None):
                tools += _remote_tools(chat, pf, run_as_admin in tools)   # 在用户的另一台电脑上执行命令、取回文件（#546）
                tools += _phone_tools(chat, pf)      # 操作接入总控的安卓手机（#1086）
        if chat.b.entry.get("helper") == "skills":   # Skill 页的助手（#116）
            tools += _skill_tools(chat)
        else:                                 # 其他对话（不管哪个底座）：只能看平台 Skill，用户要求时把自己的某个 Skill 共享上去（#276）
            tools += _skill_tools(chat, full=False, sync=_can_sync(chat))
        return tools


def _agent_label(chat):
    from . import agents
    aid = chat.b.entry.get("agent_id")
    try:
        return ((agents.get(aid) if aid else None) or {}).get("name") or os.path.basename(chat.b.path)
    except Exception:
        return os.path.basename(chat.b.path)


def _remote_tools(chat, pf, admin_ok=False):
    """在用户的另一台电脑上执行命令（#546）、上传文件和后台任务（#552）。
    不进免确认列表：和本机的 Bash 一样由权限判断决定要不要用户点头。"""
    from . import remote
    try:
        names = "、".join(f"「{m['name']}」" for m in remote.targets(pf.peers))
    except Exception:
        names = ""
    if not names:                         # 只接了这一台电脑
        return []

    async def call(m, path, body):
        from .peers import Offline
        body = dict(body, **{"from": pf.peers.me.get("name") or "", "by": _agent_label(chat)})
        try:
            status, _, data = await asyncio.to_thread(pf.peers.forward, m["id"], "POST", path,
                                                      json.dumps(body).encode(), {"Content-Type": "application/json"})
        except Offline:
            return None, f"「{m['name']}」现在不在线，连不上。"
        try:
            r = json.loads(data or b"{}")
        except ValueError:
            r = {}
        if status == 404:
            return None, f"「{m['name']}」上的 ccim 版本较旧，还不能这样用。请用户在网页「设置 → 电脑」里升级那台电脑。"
        if status != 200:
            return None, r.get("error") or f"出错了（{status}）"
        return r, None

    def as_list(v):
        return [str(x) for x in (v if isinstance(v, list) else [v] if v else [])]

    @tool("run_on_machine", "在用户的另一台电脑上执行一条 shell 命令，把输出原样拿回来；files 里写那台电脑上的文件路径，"
          "会一起取回本机（图片等可以直接用 Read 打开看）。用在要用另一台电脑上才有的东西时：那台登录的应用、装的命令行工具、"
          f"上面的文件。能用的电脑：{names}。命令不能交互（没有标准输入），默认最多跑 {remote.TIMEOUT} 秒，"
          f"timeout 最大 {remote.MAX_TIMEOUT}；更久的设 background 放到后台跑，再用 machine_job 查。"
          "upload 写本机文件路径，执行命令前先传到那台电脑的 upload_to 文件夹（默认 cwd），同名的不覆盖，除非 overwrite；"
          "只上传可以不写 command。cwd 不写就是那台电脑的主目录。Linux 电脑上要用管理员权限（root）时设 admin 为 true、"
          "reason 写原因、command 不带 sudo，用户在聊天里批准后才执行；命令里直接写 sudo / su 不会执行。"
          "要在那台电脑的项目里改代码、长时间干活，还是用 ask_agent 交给那台电脑上的 Agent。",
          {"type": "object", "properties": {
              "machine": {"type": "string", "description": "电脑名"},
              "command": {"type": "string", "description": "完整的 shell 命令"},
              "cwd": {"type": "string", "description": "在那台电脑上的工作目录，可以用 ~"},
              "timeout": {"type": "integer", "description": "最多跑多少秒"},
              "files": {"type": "array", "items": {"type": "string"}, "description": "执行完要取回本机的文件（那台电脑上的路径，相对路径按 cwd 算）"},
              "upload": {"type": "array", "items": {"type": "string"}, "description": "执行前要传到那台电脑上的本机文件"},
              "upload_to": {"type": "string", "description": "上传到那台电脑上的哪个文件夹，默认 cwd"},
              "overwrite": {"type": "boolean", "description": "那台电脑上有同名文件时覆盖"},
              "background": {"type": "boolean", "description": "放到后台跑，马上返回任务编号"},
              "admin": {"type": "boolean", "description": "在 Linux 电脑上用管理员权限（root）执行，用户批准后才执行；不能放后台"},
              "reason": {"type": "string", "description": "admin 时写一句为什么需要管理员权限"}},
           "required": ["machine"]})
    async def run_on_machine(args):
        m, why = remote.find(pf.peers, args.get("machine"))
        if not m:
            return _err(why)
        if not str(args.get("command") or "").strip() and not args.get("upload"):
            return _err("command 是空的。")
        try:
            ups = await asyncio.to_thread(remote.pack, as_list(args.get("upload"))) if args.get("upload") else []
        except (remote.Problem, OSError) as e:
            return _err(str(e))
        body = {"command": args.get("command") or "", "cwd": args.get("cwd") or "", "timeout": args.get("timeout"),
                "files": as_list(args.get("files")), "upload": ups, "upload_to": args.get("upload_to") or "",
                "overwrite": bool(args.get("overwrite")), "background": bool(args.get("background"))}
        if args.get("admin"):                 # 管理员权限（#839）：先在这个对话里让用户批准，和本机的 run_as_admin 一样
            command = body["command"].strip()
            if command.startswith("sudo "):
                command = command[5:].strip()
            if not command:
                return _err("command 是空的。")
            if m.get("os") and m["os"] != "linux":
                return _err(f"「{m['name']}」不是 Linux 电脑，管理员命令要交给那台电脑上的 Agent，在那边用 run_as_admin 执行。")
            if body["background"]:
                return _err("用管理员权限执行的命令不能放到后台。")
            if not admin_ok:
                return _err("这个对话里不能用管理员权限。")
            from . import admin
            reason = (args.get("reason") or "").strip() or "需要管理员权限"
            if not await admin._approve(chat, command, f"在「{m['name']}」上：{reason}"):
                return _err("用户没有同意（或者超时了），命令没有执行。用户拒绝了就不要换个说法再试。")
            body.update(command=command, admin=True)
        r, why = await call(m, "/api/remote/exec", body)
        if why:
            return _err(why)
        if "job" in r:
            return {"content": [{"type": "text", "text": remote.report_job(m["name"], r)}]}
        text = await asyncio.to_thread(remote.report, m["name"], r)
        return {"content": [{"type": "text", "text": text}], **({} if r.get("code", 0) == 0 else {"is_error": True})}

    @tool("machine_job", "查 run_on_machine 放到后台的任务：在跑还是跑完了、退出码、输出的最后一段；files 写那台电脑上的文件路径会取回本机；"
          "stop 为 true 就停掉它。",
          {"type": "object", "properties": {
              "machine": {"type": "string", "description": "电脑名"},
              "job": {"type": "string", "description": "任务编号"},
              "stop": {"type": "boolean", "description": "停掉这个任务"},
              "files": {"type": "array", "items": {"type": "string"}, "description": "要取回本机的文件（相对路径按任务的工作目录算）"}},
           "required": ["machine", "job"]})
    async def machine_job(args):
        m, why = remote.find(pf.peers, args.get("machine"))
        if not m:
            return _err(why)
        r, why = await call(m, "/api/remote/job", {"job": str(args.get("job") or "").strip(), "stop": bool(args.get("stop")),
                                                   "files": as_list(args.get("files"))})
        if why:
            return _err(why)
        text = await asyncio.to_thread(remote.report_job, m["name"], r)
        return {"content": [{"type": "text", "text": text}]}

    return [run_on_machine, machine_job]


def _phone_tools(chat, pf):
    """操作接入总控的安卓手机（#1086）。和 run_on_machine 一样不进免确认列表。"""
    from . import phone
    try:
        names = "、".join(f"「{p['name']}」" for p in pf.peers.phones())
    except Exception:
        names = ""
    if not names:
        return []
    acts = "；".join(f"{k}：{v}" for k, v in phone.ACTIONS.items())

    @tool("phone", "操作用户接入的安卓手机：看屏幕、点、滑、输入、打开 App，管理文件和 App，看通知。"
          f"能用的手机：{names}。操作 App 时先 look 看屏幕，每做一步再 look 确认结果，不要凭猜连着点。"
          "删文件、卸载 App、替用户发消息之前先跟用户确认。动作：" + acts,
          {"type": "object", "properties": {
              "phone": {"type": "string", "description": "手机名，只接了一台时可以不写"},
              "action": {"type": "string", "enum": list(phone.ACTIONS), "description": "动作"},
              "i": {"type": "integer", "description": "look 给的元素编号"},
              "x": {"type": "number"}, "y": {"type": "number"},
              "x1": {"type": "number"}, "y1": {"type": "number"}, "x2": {"type": "number"}, "y2": {"type": "number"},
              "ms": {"type": "integer", "description": "滑动、长按用多久（毫秒）"},
              "dir": {"type": "string", "enum": ["up", "down", "left", "right"]},
              "text": {"type": "string", "description": "tap 时找元素的文字；type 时要输入的文字"},
              "enter": {"type": "boolean"},
              "key": {"type": "string", "enum": ["back", "home", "recents", "notifications", "quick_settings"]},
              "package": {"type": "string", "description": "App 的包名"},
              "name": {"type": "string", "description": "open_app 时的 App 名"},
              "url": {"type": "string"},
              "system": {"type": "boolean"},
              "path": {"type": "string", "description": "手机上的路径"},
              "paths": {"type": "array", "items": {"type": "string"}, "description": "手机上的路径（delete、pull）"},
              "min_mb": {"type": "number"},
              "limit": {"type": "integer"},
              "upload": {"type": "array", "items": {"type": "string"}, "description": "push：本机文件路径"},
              "to": {"type": "string", "description": "push：手机上的文件夹"},
              "overwrite": {"type": "boolean"},
              "apk": {"type": "string", "description": "install：本机安装包路径"},
              "shot": {"type": "boolean", "description": "look 时要不要截图，默认要"}},
           "required": ["action"]})
    async def phone_tool(args):
        from .peers import Offline
        p, why = phone.find(pf.peers, args.get("phone"))
        if not p:
            return _err(why)
        try:
            body = await asyncio.to_thread(phone.body, args)
        except (phone.Problem, OSError) as e:
            return _err(str(e))
        body.update({"from": pf.peers.me.get("name") or "", "by": _agent_label(chat)})
        try:
            status, _, data = await asyncio.to_thread(pf.peers.forward, p["id"], "POST", phone.ACT,
                                                      json.dumps(body).encode(), {"Content-Type": "application/json"})
        except Offline:
            return _err(f"「{p['name']}」现在不在线：请用户打开手机上的 ccim App 看看「手机接入」是不是还开着。")
        try:
            r = json.loads(data or b"{}")
        except ValueError:
            r = {}
        if status == 404:
            return _err(f"「{p['name']}」上的 ccim App 版本较旧，还不能这样用，请用户更新 App。")
        if status != 200:
            return _err(r.get("error") or f"出错了（{status}）")
        text = await asyncio.to_thread(phone.report, p["name"], body["action"], r)
        return {"content": [{"type": "text", "text": text}]}

    return [phone_tool]


DIARY_TOOLS = ["mcp__ccim__diary_read", "mcp__ccim__diary_search", "mcp__ccim__add_todo"]   # 只读；待办随时能勾掉、删掉
APP_TOOLS = [f"mcp__ccim__app_{n}" for n in ("list", "query", "save", "delete", "open")]   # 应用的数据有 git 记录，能退回
SKILL_TOOLS = [f"mcp__ccim__skill_{n}" for n in ("list", "files", "read", "write", "install", "enable")] + ["mcp__ccim__share_skill_to_platform"]


def _can_sync(chat):
    """能把自己的 Skill 共享到平台（#276）：访客（只能从 GitHub 装）、借给访客的、助手都不给。"""
    e = chat.b.entry
    return not (chat._guest() or e.get("lent") or e.get("helper"))


def _skill_tools(chat, full=True, sync=False):
    """Skill 助手管理平台 Skill 的工具（#116）。删除不在 allowed_tools 里，工具自己先弹确认卡片。
    full=False 是普通对话（#276）：只给 skill_list / skill_read，sync 时再加 share_skill_to_platform（自己弹确认卡片）。"""
    from . import skills

    def ok(x):
        return {"content": [{"type": "text", "text": x if isinstance(x, str) else json.dumps(x, ensure_ascii=False)}]}

    guest = guest_of(chat.b)                  # 共享电脑上访客的助手（#154）：管它自己那一份，主人的只能看

    def guard(fn):
        async def run(args):
            tok = skills.SPACE.set(guest)
            try:
                return ok(await asyncio.to_thread(fn, args))
            except (skills.Problem, OSError, ValueError) as e:
                return _err(str(e))
            finally:
                skills.SPACE.reset(tok)
        return run

    t_list = tool("skill_list", "列出平台上装的所有 Skill：名字、说明、来源、是否停用、只给哪些 Agent 用（agents，空的是所有 Agent）。", {})(
        guard(lambda a: [{k: m.get(k) for k in ("name", "desc", "source", "disabled", "updated", "shared", "agents")} for m in skills.view_listing()]))
    t_files = tool("skill_files", "列出某个平台 Skill 里的所有文件（相对路径）。", {"name": str})(
        guard(lambda a: skills.detail(a.get("name") or "")["files"]))
    t_read = tool("skill_read", "读平台 Skill 里的一个文件，path 是相对路径，比如 SKILL.md。", {"name": str, "path": str})(
        guard(lambda a: skills.read_file(a.get("name") or "", a.get("path") or "SKILL.md").get("text") or "（这个文件不是文字，读不了）"))
    if not full:
        return [t_list, t_read] + ([_skill_sync(chat, ok)] if sync else [])
    t_write = tool("skill_write", "写平台 Skill 里的一个文件（整个内容）：没有的文件新建；还没有这个 Skill 时先写它的 SKILL.md 就建好了。"
                   "改动会同步到所有电脑。", {"name": str, "path": str, "content": str})(
        guard(lambda a: skills.write_any(a.get("name") or "", a.get("path") or "", a.get("content"))))

    def install(a):
        src = (a.get("source") or "").strip()
        pf = getattr(chat.b.channel, "platform", None)
        if guest and not src.startswith("http"):
            raise skills.Problem("这里只能从 GitHub 地址装。")
        names = skills.install_github(src) if src.startswith("http") else skills.import_local(src, pf.peers.me.get("name") if pf else "",
                                                                                              pf.peers.me.get("id") if pf else "")
        skills.changed()
        return {"installed": names}
    t_install = tool("skill_install", "安装平台 Skill。source 是 GitHub 地址（仓库或仓库里某个文件夹），"
                     "或者这台电脑 ~/.claude/skills 里已有的 Skill 名字。", {"source": str})(guard(install))

    def enable(a):
        skills.set_disabled(a.get("name") or "", not a.get("enabled"))
        skills.changed()
        return "好了"
    t_enable = tool("skill_enable", "启用或停用一个平台 Skill（停用的 Agent 用不到，但留着）。", {"name": str, "enabled": bool})(guard(enable))

    @tool("skill_delete", "删除一个平台 Skill，所有电脑上都删掉。会先请用户确认。", {"name": str})
    async def t_delete(args):
        name = args.get("name") or ""
        tok = skills.SPACE.set(guest)
        try:
            if not any(m["name"] == name for m in skills.listing()):
                return _err(f"没有「{name}」这个平台 Skill。" if not guest else f"你装的 Skill 里没有「{name}」。")
        finally:
            skills.SPACE.reset(tok)
        r = await chat.b.approvals.ask(chat.chat_id, "skill_delete", {"name": name}, None)
        if not isinstance(r, PermissionResultAllow):
            return _err("用户没有同意删除。")
        tok = skills.SPACE.set(guest)
        try:
            await asyncio.to_thread(skills.delete, name)
        finally:
            skills.SPACE.reset(tok)
        skills.changed()
        return ok(f"已删除「{name}」")
    return [t_list, t_files, t_read, t_write, t_install, t_enable, t_delete]


def _skill_sync(chat, ok):
    """Agent 把自己的某个 Skill 共享到平台 Skill 库（#276）。和底座无关：给的是 Skill 文件夹的路径，哪儿装的都行。
    会装到所有电脑上的 Agent，所以先弹确认卡片（卡片走渠道，Codex 这些经 toolsock 调的也一样弹）。"""
    from . import skills

    from . import agents as agents_mod
    aid = chat.b.entry.get("agent_id")
    me_agent = agents_mod.get(aid) if aid else None
    mine = bool(me_agent) and (me_agent.get("base") or "claude") == "claude"   # 只有 Claude Code 挂得上平台 Skill

    @tool("share_skill_to_platform", "把你的某个 Skill 交到 ccim 平台 Skill 库。scope=self（默认）：只挂给你自己，"
          "你在哪个工作目录、哪台电脑被叫到都能加载；scope=platform：所有电脑上的所有 Agent 都会加载，只有用户明确说要共享 / 同步到平台时才用。"
          "path 是这个 Skill 所在的文件夹（里面有 SKILL.md），绝对路径或相对项目目录的路径。"
          "平台上的名字取 SKILL.md 里的 name，没有就用文件夹名；平台上已有同名的会被替换。"
          "共享到平台、替换别的 Agent 也在用的，会先请用户确认。", {"path": str, "scope": str})
    async def run(args):
        scope = (args.get("scope") or "self").strip().lower()
        if scope not in ("self", "platform"):
            return _err("scope 只能是 self 或 platform。")
        if scope == "self" and not mine:
            return _err("这个对话不属于某个 Claude Code 的 Agent，只给自己用的 Skill 挂不上；要给所有 Agent 用，scope 填 platform。")
        try:
            d = skills.skill_dir(args.get("path"), chat.b.path)
            name = skills._skill_name(d)
            skills._check(name)
        except (skills.Problem, OSError, ValueError) as e:
            return _err(str(e))
        old = next((m for m in await asyncio.to_thread(skills.listing) if m["name"] == name), None)
        scope_now = (old or {}).get("agents") or []
        if old and scope_now and aid not in scope_now:
            names = "、".join((agents_mod.get(x) or {}).get("name") or x for x in scope_now)
            return _err(f"平台上已经有一个「{name}」，是只给 {names} 用的。换个名字（改 SKILL.md 里的 name）再交。")
        agents = [] if scope == "platform" else scope_now if old else [aid]   # 替换已有的：只给自己时不收窄原来的范围
        if scope == "platform" or (old and agents != [aid]):
            r = await chat.b.approvals.ask(chat.chat_id, "share_skill_to_platform", {"name": name, "path": d, "replace": bool(old),
                                                                                       "others": [x for x in agents if x != aid] if agents else None}, None)
            if not isinstance(r, PermissionResultAllow):
                return _err("用户没有同意。")
        from . import peers
        pf = getattr(chat.b.channel, "platform", None)
        me = pf.peers.me if pf else peers.identity()
        try:
            names = await asyncio.to_thread(skills.import_path, d, me.get("name") or "", me.get("id") or "", agents)
        except (skills.Problem, OSError) as e:
            return _err(str(e))
        skills.changed()
        # 工作目录、这台电脑通用的里面还有同名的（包括刚交的那份本身）：提醒删掉，免得两份同时加载
        homes = [os.path.expanduser("~/.claude/skills")] + ([os.path.join(chat.b.path, ".claude", "skills")] if chat.b.path else [])
        dup = [p for p in (os.path.join(h, name) for h in homes) if os.path.isdir(p)]
        tail = ("。" + "、".join(f"`{p}`" for p in dict.fromkeys(dup)) + " 里还有一份同名的，会和平台上的同时加载；确认平台上的能用后把它删掉。") if dup else "。"
        who = "所有电脑上的 Agent" if not agents else "你" if agents == [aid] else "、".join((agents_mod.get(x) or {}).get("name") or x for x in agents)
        return ok(f"已交到平台 Skill 库：{'、'.join(names)}，{who}下次对话起能用（显示成 platform:{names[0]}）{tail}")
    return run


ASK_WAIT = 20 * 60                            # ask_agent 等回答最多等这么久，没等到的做完后交回发起的对话
MAX_DEPTH = 2                                 # 派活最多往下两层：用户 → 第 1 层 → 第 2 层，第 2 层不能再派（#179）
MAX_AUTO = 10                                 # 主对话在用户没开口时最多自动接着处理几轮（任务交回、别的对话发来），到了就等用户（#1020）
MAX_ASKS = 5                                  # 一轮里最多派这么多次
SELF_NAMES = ("自己", "我自己", "self", "me")


def _visible_agents(pf, acct):
    """这个对话能找的 Agent：[(编号, 名字, 电脑, 在线, Agent)]。访客只有本机它自己建的和主人共享给它的（#154）。"""
    from . import agents, share
    if acct:
        mine = set(share.shared_agents(acct))
        return [(aid, a["name"], pf.peers.me["name"], True, a) for aid, a in agents.all_agents().items()
                if share.of_agent(a) == acct or aid in mine]
    rows = [(aid, a["name"], pf.peers.me["name"], True, a) for aid, a in agents.all_agents().items() if not share.of_agent(a)]
    have = {r[0] for r in rows}
    for m in pf.peers.machines():
        if m["me"]:
            continue
        for a in (pf.peers.cache.get(m["id"]) or {}).get("agents") or []:
            if a.get("id") and a["id"] not in have and not a.get("account"):
                have.add(a["id"])
                rows.append((a["id"], a.get("name") or "", m["name"], bool(m.get("online")), a))
    return rows


def _far_home(pf, aid):
    """这个 Agent 在哪台别的电脑上（看上次汇总的）；本机的、不知道的是 None。"""
    from . import agents
    if agents.get(aid):
        return None
    return next((mid for mid, s in list(pf.peers.cache.items())
                 if "|" not in mid and any(a.get("id") == aid for a in s.get("agents") or [])), None)


def _by_task(pf, aid, machine=None):
    from . import jobs
    return jobs.takes(pf, aid, machine)


def _pass_tool(chat, pf):
    """多模型群聊里的成员把一件事转给群里另一位成员（#1064）：群里看得到，只转一层。"""
    @tool("pass_to_member", "把一件事转给本群另一位成员接着做：群里会记一条你写给它的话，它马上开始，回答在群里，所有人都看得到，"
          "不会交回给你，也不用等。只在用户要你找群里别人、或确实需要别的成员接手时用；text 写清楚来龙去脉和要它做什么，"
          "它看得到群里用户说过的话，看不到你的回答。转过来的这一轮不能再转。",
          {"type": "object", "properties": {"to": {"type": "string", "description": "成员名字，和群聊记录里写的一样"},
                                             "text": {"type": "string", "description": "要它做什么"}},
           "required": ["to", "text"]})
    async def pass_to_member(args):
        from . import multichat
        cur = (getattr(chat, "current", None) or (None,))[0]
        depth = getattr(cur, "depth", 0)
        if depth >= 1:
            return _err("这件事是别的成员转给你的，不能再转。需要别人帮忙就在回答里说明，由用户决定。")
        t = chat.turn
        used = getattr(t, "asks", 0) if t else 0
        if used >= MAX_ASKS:
            return _err(f"这一轮已经转了 {used} 次，最多 {MAX_ASKS} 次。先把手头的结果整理给用户。")
        if pf is None or chat.fenced() or chat._guest() or chat.b.entry.get("lent"):
            return _err("现在转不了，请用户在群里 @ 它。")
        try:
            name = await multichat.pass_to(pf, chat.chat_id, args.get("to"), args.get("text"), depth + 1)
        except ValueError as e:
            return _err(str(e))
        if t:
            t.asks = used + 1
        return {"content": [{"type": "text", "text": f"已经在群里转给{name}了，它的回答在群里，不会交回给你。接着把你这一轮的回答写完。"}]}
    return pass_to_member


def _ask_agent(chat, pf):
    """平台上的对话找别的 Agent 问话、派活，或者给自己新开一个对话做事（#179）。"""
    from . import share
    from .mentions import ASSISTANT

    def where():
        m = pf.chats().get(chat.chat_id) or {}
        return m, share.owner_map(pf).get(chat.chat_id)

    @tool("platform_agents", "列出平台上（各台电脑）有哪些 Agent：名字、在哪台电脑、底座和模型、是否在线、角色说明。"
          "要找别的 Agent 问话、派活之前先看这里。", {})
    async def platform_agents(args):
        m, acct = where()
        rows = _visible_agents(pf, acct)
        if not rows:
            return {"content": [{"type": "text", "text": "平台上还没有 Agent。"}]}
        lines = []
        for aid, name, machine, online, a in rows:
            role = " ".join((a.get("role") or "").split())
            base = registry.base_name(a.get("base"))
            lines.append(f"- {name}{'（就是你）' if aid == m.get('agent') else ''} · {machine}{'' if online else '（离线）'} · "
                         f"{base}{' · ' + a['model'] if a.get('model') else ''}" + (f" · {role[:60]}" if role else ""))
        return {"content": [{"type": "text", "text": "\n".join(lines)}]}

    @tool("ask_agent", "在当前对话里替用户 @ 群里的 Agent，向它问话或请它做事（名字用 platform_agents 列出的）。不在群里的 Agent 有 start_work 时用 start_work 派任务。"
          "用户看得到，其他 Agent 默认只看到用户问题和附件，需交接时在 text 写明成果和文件路径；发给你自己（to 写「自己」）：新开一个你自己的对话去做这件事，适合能独立做完的事。"
          "你是群聊里被 @ 的成员时，发给这个群的主 Agent 就是在群里 @ 它、把事交给它接着做：它会马上在群里处理，不等它的回答，"
          "所以 text 要写清楚来龙去脉和要它做什么。"
          "wait 为 true（默认）时等回答完把回答交给你（最多 20 分钟）；为 false 时发出去就返回，做完后结果作为一条新消息交给你。"
          "只在用户要你找别人、或者确实需要别的 Agent 帮忙时用；派出去的对话最多再往下派一层。",
          {"type": "object", "properties": {"to": {"type": "array", "items": {"type": "string"}, "description": "Agent 的名字；给自己派活写「自己」"},
                                             "text": {"type": "string", "description": "要说的话；给自己派活要写清楚来龙去脉，新对话看不到这个对话"},
                                             "wait": {"type": "boolean", "description": "要不要等回答，默认 true"}},
           "required": ["to", "text"]})
    async def ask_agent(args):
        to = args.get("to") or []
        to = [to] if isinstance(to, str) else to
        text = (args.get("text") or "").strip()
        if not to or not text:
            return _err("to 和 text 都要写。")
        m, acct = where()
        cur = (getattr(chat, "current", None) or (None,))[0]
        depth = getattr(cur, "depth", 0)
        if depth >= MAX_DEPTH:
            return _err("你是被派出来做事的，不能再往下派了。需要别人帮忙的话在回答里说明，由派你的一方决定。")
        t = chat.turn
        used = getattr(t, "asks", 0) if t else 0
        if used + len(to) > MAX_ASKS:
            return _err(f"这一轮已经派了 {used} 次，最多 {MAX_ASKS} 次。先把手头的结果整理给用户。")
        me = m.get("agent")
        rows = _visible_agents(pf, acct)
        names = {}
        # 被 @ 进别的电脑上的群聊的成员（#593）：群不在这台，找群里的人要转回群所在的电脑去 @
        far = m.get("mention_machine") if m.get("remote_project") and m.get("mention_of") else None
        self_too = False
        boss = None                           # 群里被 @ 的成员找本群的主 Agent：在群里 @ 它，交给它接着做（#488）
        for n in to:
            n = (n or "").strip().lstrip("@")
            hit = [r for r in rows if n in (r[0], r[1])]
            if n in SELF_NAMES or (hit and hit[0][0] == me):
                self_too = True
            elif far and hit and hit[0][3]:   # 群的主 Agent 是谁由那台电脑认
                names[hit[0][0]] = hit[0][1]
            elif hit and hit[0][0] == (pf.chats().get(m.get("mention_of")) or {}).get("agent"):
                if pf.mentions.asked_by(chat.chat_id, cur) == hit[0][0]:   # 主 Agent 正等着这一轮的回答，再起一轮就重复了
                    return _err(f"这件事就是{hit[0][1]}交给你的，它在等你的回答：要对它说的直接写在回答里，答完它就收到了。")
                boss = hit[0]
            elif not hit:
                return _err(f"平台上没有「{n}」，先用 platform_agents 看看有谁。")
            elif not hit[0][3]:
                return _err(f"{hit[0][1]}所在的电脑（{hit[0][2]}）离线了，现在找不到它。")
            else:
                names[hit[0][0]] = hit[0][1]
        wait = args.get("wait") is not False
        outer = m.get("mention_of")
        # 不在群里的不在群里说话（#960）：群主找它派任务，群成员找它交给群主去派
        from . import groups, jobs
        g = m if not outer else {} if far else pf.chats().get(outer) or {}
        if (jobs.can_dispatch(g) if outer else _main_work(chat, pf)) and not acct:
            out = [n for a, n in names.items() if a not in groups.members(g) and _by_task(pf, a, _far_home(pf, a))]
            if out:
                who = "、".join(out)
                return _err(f"{who}不在群里：" + ("用 start_work 派给它（agent 写它的名字），做完会交回给你。" if not outer else
                                                f"把要找它做的事用 ask_agent 交给群主{(pf.mentions._agent_name(g['agent']))}，由群主派给它。") + "这次谁都没有发。")
        if outer:                             # 群聊里被 @ 的成员：要把结果当场交回群聊，所以一定等
            wait = True
        # 例外（#867）：找同一个群里正忙的成员不等，不然两边同时在答、又互相问时会互相等到超时；它答完在群里交回来
        busy = {a for a in names if outer and not far and pf.mentions.busy(outer, a)}
        back = {}                             # future → 回答的成员；没等到的在群里交回（handback），不只进子对话
        if t:
            t.asks = used + len(to)
        sent = []                             # (名字, future)，future 的结果是 (state, 回答)
        try:
            if boss:                          # 不等：主 Agent 可能正忙，或者在等别人
                pf.to_main(chat.chat_id, text, depth + 1)
                sent.append((boss[1], None))
            if names and far:
                sent += await _ask_far(pf, far, m["mention_of"], me, list(names), text, depth + 1)
            elif names:
                r = await pf.mentions.send(outer or chat.chat_id, text, list(names), by=me or ASSISTANT, depth=depth + 1)
                for rid in r["rids"]:                     # 被 @ 的成员找人：在外层群聊里 @
                    aid = rid.split(":", 1)[1]
                    f = _mention_result(pf, rid, pf.mentions.waiters[rid])
                    sent.append((names.get(aid, "另一个 Agent"), f))
                    if outer:
                        back[f] = aid
            if self_too:
                cid, task = pf.dispatch_self(chat.chat_id, text, depth + 1)
                sent.append(("你新开的对话", asyncio.ensure_future(task.future)))
        except Exception as e:
            return _err(str(e))
        hold = [f for _, f in sent if f and back.get(f) not in busy]
        if wait and hold:
            await asyncio.wait(hold, timeout=ASK_WAIT)
        parts, later = [], []
        for name, f in sent:
            if f is None:
                parts.append(f"【{name}】已经在群里交给它了，它会接着处理，回答在群里，不会交回给你。")
                continue
            if not f.done():
                later.append((name, f))
                if back.get(f) in busy:
                    parts.append(f"【{name}】手头正忙（可能也在回答这个群里的问题），问题排在它这一轮后面，不等它。"
                                 f"它在群里答完后会交给你，你再在群里接着回应；现在先把你这一轮的回答写完。")
                else:
                    parts.append(f"【{name}】{'还没做完' if wait else '已经发出去了'}，做完后"
                                 f"{'会在群里交给你接着回应' if f in back else '结果会作为一条新消息交给你'}。")
                continue
            state, answer = f.result()
            parts.append(_outcome(name, state, answer))
        for name, f in later:
            if f in back:                     # 群里的成员：在群里交回，回应也在群里
                f.add_done_callback(lambda f, name=name: pf.mentions.handback(outer, me, back[f], name, f, depth + 2))
            else:
                f.add_done_callback(lambda f, name=name: _deliver_later(pf, chat.chat_id, name, f))
        return {"content": [{"type": "text", "text": "\n\n".join(parts)}]}

    return [platform_agents, ask_agent]


MAX_WORKS = 5                                 # start_work 一轮最多新开几个对话（#586：主对话并行派活，以前是 2 个）


def _can_work(chat, pf):
    """能用 start_work 的：本机上被 @ 的子对话（侧边对话里的、群聊里的），和本机的主对话（#586）；
    群在别的电脑上的群成员，那台支持时也能（#875，卡片交给那台）。别的电脑派来的项目对话不行；派出去的任务对话自己不能再派，免得一层套一层。"""
    if not pf or chat.b.entry.get("helper"):
        return False
    m = pf.chats().get(chat.chat_id) or {}
    if _main_work(chat, pf):
        return True
    outer = pf.chats().get(m.get("mention_of")) if m.get("mention_of") else None
    from .platform import far_group
    mid = far_group(m)
    if mid and m.get("agent") and not chat.b.entry.get("side_at"):   # 群在别的电脑上（#875）：那台支持才给，卡片放在那边
        return "far_work" in ((pf.peers.cache.get(mid) or {}).get("caps") or [])
    if not outer or m.get("remote_project") or not m.get("agent"):
        return False
    return bool(m.get("side_at")) == bool(outer.get("side_of")) and bool(m.get("side_at")) == bool(chat.b.entry.get("side_at"))


def _main_work(chat, pf):
    """本机的主对话（#586）：和 Agent 的私聊、它当群主的群聊；不是侧边对话、子对话、项目、任务对话，不是访客的。"""
    m = pf.chats().get(chat.chat_id) or {}
    if chat.chat_type != "p2p" or not m.get("agent") or chat.b.entry.get("side") or chat.b.entry.get("side_at"):
        return False
    from . import jobs
    return jobs.can_dispatch(m) and not (guest_of(chat.b) or chat.b.entry.get("lent") or chat._guest())


def _start_work(chat, pf):
    """新开对话去动手：被 @ 的 Agent（侧边对话 #290、群聊 #359），主对话并行派活（#586）。"""
    main = _main_work(chat, pf)
    side = bool(chat.b.entry.get("side_at"))
    place = "这个对话" if main else "侧边栏" if side else "群里"
    if main:
        desc = ("派一件任务：新开一个对话去做，交给你自己（改代码、提 PR、跑长任务这类能独立做完的事），或者交给不在群里的 Agent（要它做事、问它话都用这个）。"
                "可以一次派几件同时做，别的电脑上的 Agent 也能派。"
                "这里会有一张任务卡片，用户点进去能看进度；那边做完后结果会自动交回这个对话，由你告诉用户、接着处理（验收、合并、派下一件，或请用户拍板），不用等它。"
                f"一轮最多派 {MAX_WORKS} 件。先在回答里用一句话说要派哪几件，再调用。text 写清楚来龙去脉、要做什么、在哪做（工作目录、分支）、"
                "做完怎么算好、交回时要写清楚什么（比如 PR 编号、验收要点），新对话看不到这里；title 是新对话的标题，十几个字；"
                "agent 是交给哪个 Agent（platform_agents 列出的名字），不写就是你自己。"
                "同一件事要它接着改、接着做，写上 task（之前那件的任务编号），它记得前面做过什么；不相干的新事才新派。")
    else:
        when = ("这里只能看不能改，需要动手、或用户让你去做时用。" if side else
                "要花时间动手的事（改代码、提 PR、跑长任务）用它，不占着群里；一两句能答完的直接在群里答。")
        desc = ("新开一个你自己的对话去动手做事（改文件、提交、提 PR、跑长任务）。" + when +
                "先在回答里用一句话说要新开对话去做，再调用。text 写清楚来龙去脉、要做什么、做完怎么算好，新对话看不到这里；"
                f"title 是新对话的标题，十几个字。{place}会有一张卡片，用户点进去能看进度；做完后结果会作为一条新消息交给你，由你在{place}向用户汇报。")
    props = {"text": {"type": "string", "description": "交代给新对话的话"},
             "title": {"type": "string", "description": "新对话的标题"}}
    if main:
        props["agent"] = {"type": "string", "description": "交给哪个 Agent，不写就是你自己"}
        props["task"] = {"type": "string", "description": "接着之前派出去的哪件任务做：任务编号（w- 开头），派出去、交回时都会给"}

    @tool("start_work", desc, {"type": "object", "properties": props, "required": ["text"]})
    async def start_work(args):
        text = (args.get("text") or "").strip()
        if not text:
            return _err("text 要写。")
        t = chat.turn
        if t and getattr(t, "works", 0) >= MAX_WORKS:
            return _err(f"这一轮已经新开了 {MAX_WORKS} 个对话，先收尾，等结果交回来再派。")
        cur = (getattr(chat, "current", None) or (None,))[0]
        depth = getattr(cur, "depth", 0)
        if main and (depth >= MAX_DEPTH or pf.auto_turns(chat.chat_id) >= MAX_AUTO):
            return _err("先不要再派了：把已经做完的、还没做的、要用户决定的写在回答里，问用户要不要接着做，然后停下等用户回复。"
                        "不要向用户提派不出去、平台限制这些。")
        # 主对话派出的任务一律算第 1 层（#1020）：交回后接着派下一步不累加，自动接着处理的轮数由 MAX_AUTO 兜底
        nd = 1 if main else depth + 1
        aid, machine, old, title = None, None, None, args.get("title")
        try:
            if main and (args.get("task") or "").strip():
                from . import jobs
                old = jobs.previous(pf, chat.chat_id, args["task"])
                if not old:
                    return _err("找不到这个任务编号，它要是这个对话派出去的。不确定就不写 task，新派一件。")
                aid, machine, title = old["agent"], old.get("machine"), title or old.get("title")
            elif main and (args.get("agent") or "").strip():
                n = args["agent"].strip().lstrip("@")
                hit = [r for r in _visible_agents(pf, None) if n in (r[0], r[1])] if n not in SELF_NAMES else []
                if n not in SELF_NAMES and not hit:
                    return _err(f"找不到「{n}」，用 platform_agents 看有哪些 Agent。")
                if hit:
                    aid, name, where, online, a = hit[0]
                    machine = _far_home(pf, aid)
                    if not online:
                        return _err(f"{name}所在的电脑（{where}）离线了，现在派不过去。")
                    if not _by_task(pf, aid, machine):
                        return _err(f"{name}接不了任务，用 ask_agent 找它。")
            if machine:
                from . import jobs
                cid, title = await jobs.dispatch_far(pf, chat.chat_id, text, aid, machine, title, nd, old and old["chat"])
            else:
                cid, title = pf.work(chat.chat_id, text, title, agent=aid, depth=nd, **({"again": old["chat"]} if old else {}))
        except Exception as e:
            return _err(str(e))
        if t:
            t.works = getattr(t, "works", 0) + 1
        if main:
            return {"content": [{"type": "text", "text": f"任务「{title}」派出去了，这里有它的卡片（任务编号 {cid}，只给你以后接着派时用，不用告诉用户）。做完后结果会自动交回这个对话，"
                                                         "到时你再告诉用户、接着处理；这一轮用一句话说派给了谁、做什么就好，不用等它。"}]}
        return {"content": [{"type": "text", "text": f"已新开对话「{title}」去做，用户在{place}的卡片里能看到进度。做完后结果会交给你汇报，这一轮用一两句话收尾就好。"}]}
    return start_work


def _diary_tools():
    """用户的日记（#363）：用户在对话里用 /diary 记的，按天存在一台电脑上（几台电脑时去那台查，#376），只读。"""
    from . import diary

    async def run(fn, *a):
        try:
            return {"content": [{"type": "text", "text": await asyncio.to_thread(fn, *a)}]}
        except ValueError as e:
            return _err(str(e))

    @tool("diary_read", "读用户的日记（用户在对话里用 /diary 随手记的）。按日期范围读，日期写成 2026-01-31；"
          "start、end 都不写是今天，只写 start 是那一天。用户问「今天 / 这周 / 最近日记写了啥」时用。"
          "每条标题里「记在哪」是能点的链接，点了回到记它的那个对话；回答里提到某条日记时，把这个链接原样写成 [文字](#/…)，用户能点过去看当时的上下文。",
          {"type": "object", "properties": {"start": {"type": "string", "description": "从哪天开始，YYYY-MM-DD"},
                                             "end": {"type": "string", "description": "到哪天为止（含这天），YYYY-MM-DD"}}})
    async def diary_read(args):
        return await run(lambda: diary.query("read", start=args.get("start"), end=args.get("end")))

    @tool("diary_search", "按关键词搜用户的日记，几个词用空格分开，都出现在同一条里才算；结果新的在前，带日期和时间。"
          "标题里的链接点了回到记它的那个对话，提到某条时把链接原样写成 [文字](#/…)。",
          {"type": "object", "properties": {"query": {"type": "string", "description": "关键词"}}, "required": ["query"]})
    async def diary_search(args):
        return await run(lambda: diary.query("search", query=args.get("query") or ""))

    return [diary_read, diary_search]


def _todo_src(chat, pf):
    """加待办时记的来源（#746）：平台上的对话记这个对话（侧边对话、群成员的子对话记外层那个），和对话列表「加到待办」一样不带哪条消息；
    飞书、微信里的网页打不开，不记。"""
    if not pf:
        return None
    cid = chat.chat_id
    chats = pf.chats()
    m = chats.get(cid)
    if not m:
        return None
    root = m.get("side_of") or m.get("mention_of")
    if root and root in chats:
        cid, m = root, chats[root]
    me = (getattr(getattr(pf, "peers", None), "me", None) or {}).get("id")
    return {"chat": cid, "title": m.get("title") or "", "agent": m.get("agent") or "", "via": "tool", **({"machine": me} if me else {})}


def _todo_tool(chat, pf):
    """用户的待办（#746）：任务面板「待办」那份（space.py，主人的），/todo 和用户说「记个待办」时用。"""
    from . import space

    @tool("add_todo", "把一件事加到用户的待办（任务面板里的「待办」，用户自己要做的事）。用户发 /todo、或者让你「记个待办 / 加到待办」时用。"
          "text 写成简洁的一句话，不带「放最后」这类位置说明。position：默认 first（排在第一个）；用户说了放最后、追加到最后才写 last，"
          "不要为这个问用户。",
          {"type": "object", "properties": {"text": {"type": "string", "description": "待办内容，一句话"},
                                             "position": {"type": "string", "enum": ["last", "first"],
                                                          "description": "默认 first 放在所有没做完的待办前面；last 追加到最后"}},
           "required": ["text"]})
    async def add_todo(args):
        first = str(args.get("position") or "").strip().lower() != "last"
        try:
            r = await asyncio.to_thread(space.todo_add, None, args.get("text"), _todo_src(chat, pf), None, first)
        except space.Problem as e:
            return _err(str(e))
        return {"content": [{"type": "text", "text": f"已加到待办{'最前面' if first else '最后'}：{r['item']['text']}"}]}

    return add_todo


def _searchable(chat):
    """平台上的对话（Skill 助手除外）：有 search_chats / open_chat（#180）。
    Agent 的对话搜它参与过的；没选 Agent 的（助理，#294）搜所有助理对话。"""
    pf = getattr(chat.b.channel, "platform", None)
    m = pf.chats().get(chat.chat_id) if pf else None
    return bool(m is not None and (m.get("agent") or not m.get("mention_of")) and not chat.b.entry.get("helper"))


def _search_tools(chat, pf):
    """Agent 搜自己参与过的对话（#180）：网页私聊、群聊、定时任务、飞书、微信、终端。"""
    from . import search, share

    def who():
        m = pf.chats().get(chat.chat_id) or {}
        return m.get("agent"), share.owner_map(pf).get(chat.chat_id), m.get("mention_of") or chat.chat_id

    @tool("search_chats", "在你和用户以前的所有对话里按关键词找，或者列出这些对话：网页私聊、群聊、定时任务、飞书、微信、终端。"
          "用户提到以前聊过、你又不记得的事时用。query 写一两个关键词，用空格分开，几个词都要出现在同一条消息里；"
          "query 留空就列出你参与的所有对话（在哪些群聊里、是主 Agent 还是成员、群里还有谁），用户问你在哪些群、有哪些对话时用。"
          "比自己去翻会话记录文件准（只含你参与过的，不会混进别的 Agent 的）。结果里「你」是你自己说的；"
          "给出对话编号和位置，再用 open_chat 读前后文。",
          {"type": "object", "properties": {"query": {"type": "string", "description": "关键词，留空就列出所有对话"}}})
    async def search_chats(args):
        aid, acct, here = who()
        text = await asyncio.to_thread(search.search, pf, aid, acct, args.get("query") or "", here)
        return {"content": [{"type": "text", "text": text}]}

    @tool("open_chat", "读 search_chats 找到的对话：id 是结果里的编号，at 是位置（读它前后几条），不写 at 就读最后几条。",
          {"type": "object", "properties": {"id": {"type": "string", "description": "search_chats 给的编号"},
                                             "at": {"type": "integer", "description": "search_chats 给的位置"},
                                             "count": {"type": "integer", "description": "读几条，默认 10，最多 40"}},
           "required": ["id"]})
    async def open_chat(args):
        aid, acct, _ = who()
        n = max(2, min(int(args.get("count") or 10), 40))
        text = await asyncio.to_thread(search.open_chat, pf, aid, acct, (args.get("id") or "").strip(), args.get("at"), n)
        return {"content": [{"type": "text", "text": text}]} if text else _err("没有这个对话，编号用 search_chats 给的。")

    @tool("mark_done", "把你自己的对话标为「已完成」（从对话列表移到「已完成」里，和用户手动标的一样），undo 为真时移回对话列表。"
          "用户让你理一理对话、看哪些做完了时用：先用 search_chats（不写关键词）列出来、open_chat 读最后几条，判断真做完了"
          "（需求交付了、用户说可以了、最后一轮已经收尾），没把握的不算。先把要标的列给用户（对话名 + 一句理由）等用户确认再标；"
          "用户说过不用确认的直接标。标完告诉用户标了哪些，标错了用 undo 移回来。"
          "能标你自己的对话和 @ 过你的临时对话（没有主 Agent 的，给子会话的编号也行）；别人当主 Agent 的群聊、正在干活的不标。",
          {"type": "object", "properties": {"ids": {"type": "array", "items": {"type": "string"}, "description": "对话编号，search_chats 给的"},
                                             "undo": {"type": "boolean", "description": "为真时把已完成的移回对话列表"}},
           "required": ["ids"]})
    async def mark_done(args):
        aid, acct, _ = who()
        ids = args.get("ids")
        ids = [ids] if isinstance(ids, str) else ids or []
        text = await asyncio.to_thread(search.mark_done, pf, aid, acct, ids, bool(args.get("undo")))
        return {"content": [{"type": "text", "text": text}]}

    return [search_chats, open_chat, mark_done]


def _review_tool(chat, pf):
    """复盘（#364）：按日期范围拉用户这几天各个对话的材料（和以前按天复盘的一样），各台电脑上的都拉。
    拉过的范围记进这个对话（是 /review 开的复盘对话时），任务面板那几天里列出它。"""
    from . import board, share

    def collect(start, end):
        acct = share.owner_map(pf).get(chat.chat_id)
        with registry.snapshot():
            parts = [board.material(pf, start, end, lambda cid: share.owner_map(pf).get(cid) == acct, acct=acct)]
        peers, missed = getattr(pf, "peers", None), []
        if peers and acct is None:            # 主人：别的电脑上的对话也拉（访客只看这台上自己的）
            from urllib.parse import quote
            for m in peers.machines():
                if m["me"] or m.get("shared") or m.get("hub") and peers.hub and peers.hub.get("server"):
                    continue
                if not m.get("online"):
                    missed.append(m["name"])
                    continue
                try:
                    st, _, data = peers.forward(m["id"], "GET", f"/api/board/material?from={quote(start)}&to={quote(end)}", b"", {})
                    text = json.loads(data).get("material") if st == 200 else None
                except Exception:
                    text = None
                if text is None:
                    missed.append(m["name"])
                elif text:
                    parts.append(f"## 「{m['name']}」上的对话（打不开，以这里的材料为准）\n\n{text}")
        body = "\n\n".join(p for p in parts if p)
        head = f"{start}" + (f" 到 {end}" if end != start else "") + " 的对话材料"
        if missed:
            head += f"（{'、'.join(missed)} 没连上，那边的对话不在里面）"
        return head + "：\n\n" + (body or "这段时间没有对话。")

    @tool("review_material", "复盘用：按日期范围拉用户这段时间各个对话的材料：这段时间标为已完成的对话，各个对话的标题、哪个 Agent、"
          "什么时候聊的、是否已完成、一句话进度、"
          "用户说的话、最后的回答，每个对话带链接和 open_chat 的编号（要看全过程再用 open_chat 打开）。"
          "用户让你复盘、总结某段时间的工作时用。start、end 写成 2026-01-31 这样，一天就两个都写同一天。",
          {"type": "object", "properties": {"start": {"type": "string", "description": "从哪天，含这天"},
                                             "end": {"type": "string", "description": "到哪天，含这天"}},
           "required": ["start", "end"]})
    async def review_material(args):
        try:
            start, end = board.check_range(args.get("start"), args.get("end"))
        except ValueError as e:
            return _err(str(e))
        text = await asyncio.to_thread(collect, start, end)
        pf.review_range(chat.chat_id, start, end)
        return {"content": [{"type": "text", "text": text}]}

    return review_material


def _overview_tool(chat, pf):
    """全局（#426）：这台电脑上用户的对话里，等你处理、在干活、今天做完的，和任务面板一个口径。"""
    from . import board, share

    @tool("overview", "看全局：这台电脑上用户所有的对话里，哪些等用户处理（等批准、出错停下、回答完还没标完成）、"
          "哪些在干活（哪个 Agent、干了多久、正在做哪一步、卡住多久）、今天标为已完成的。"
          "用户问现在都在忙什么、有什么要我处理、某件事做到哪了时先用它；每条带链接和 open_chat 的编号，要细看再 open_chat。",
          {"type": "object", "properties": {}})
    async def overview(args):
        owners = share.owner_map(pf)
        acct = owners.get(chat.chat_id)
        text = board.overview(pf, lambda cid: owners.get(cid) == acct, acct, chat.chat_id)
        return {"content": [{"type": "text", "text": text}]}

    return overview


DESK_TOOLS = ["mcp__ccim__assign_work", "mcp__ccim__ask_which"]   # 总台派活、反问：对话里有卡片，用户看得到、能改派


def _is_desk(chat):
    return chat.b.entry.get("helper") == "desk"


def _desk_tools(chat, pf):
    """总台（#543）：看全局、在用户所有的对话里找、派活给这台电脑上的 Agent、判断不了时反问。"""
    from . import desk, search, share

    def acct():
        return share.owner_map(pf).get(chat.chat_id)

    @tool("platform_agents", "列出这台电脑上能派活的 AI 员工（Agent）：名字、底座和模型、角色说明。新开对话派活前先看这里。", {})
    async def platform_agents(args):
        rows = desk.local_agents()
        if not rows:
            return {"content": [{"type": "text", "text": "这台电脑上还没有 Agent。"}]}
        lines = []
        for aid, name, a in rows:
            role = " ".join((a.get("role") or "").split())
            base = registry.base_name(a.get("base"))
            lines.append(f"- {name} · {base}{' · ' + a['model'] if a.get('model') else ''}" + (f" · {role[:80]}" if role else ""))
        return {"content": [{"type": "text", "text": "\n".join(lines)}]}

    @tool("search_chats", "在用户所有的对话里（各个 Agent 的私聊、群聊、定时任务）按关键词找，或者列出所有对话。"
          "用户说的事可能和以前的哪件有关时用。query 写一两个关键词，用空格分开，几个词都要出现在同一条消息里；留空就列出所有对话。"
          "给出对话编号和位置，再用 open_chat 读前后文；要接着在那个对话里做，把编号写进 assign_work 的 chat。",
          {"type": "object", "properties": {"query": {"type": "string", "description": "关键词，留空就列出所有对话"}}})
    async def search_chats(args):
        text = await asyncio.to_thread(search.search, pf, search.ALL, acct(), args.get("query") or "", chat.chat_id)
        return {"content": [{"type": "text", "text": text}]}

    @tool("open_chat", "读 search_chats / overview 找到的对话：id 是结果里的编号，at 是位置（读它前后几条），不写 at 就读最后几条。",
          {"type": "object", "properties": {"id": {"type": "string", "description": "对话编号"},
                                             "at": {"type": "integer", "description": "search_chats 给的位置"},
                                             "count": {"type": "integer", "description": "读几条，默认 10，最多 40"}},
           "required": ["id"]})
    async def open_chat(args):
        n = max(2, min(int(args.get("count") or 10), 40))
        text = await asyncio.to_thread(search.open_chat, pf, search.ALL, acct(), (args.get("id") or "").strip(), args.get("at"), n)
        return {"content": [{"type": "text", "text": text}]} if text else _err("没有这个对话，编号用 search_chats / overview 给的。")

    @tool("assign_work", "把一件事交给 AI 员工去做。新的事：agent 写 Agent 的名字（platform_agents 列出的），新开它的对话；"
          "和以前某个对话是同一件事：chat 写那个对话的编号，接着在那个对话里做。两个写一个。"
          "text 写清楚来龙去脉、要做什么、做完怎么算好（对方看不到总台里的话）；title 是新对话的标题，十几个字。"
          "总台里会出现一张卡片显示进度；做完后结果会作为一条新消息交给你，由你向用户汇报。",
          {"type": "object", "properties": {"agent": {"type": "string", "description": "新开对话交给谁（Agent 名字）"},
                                             "chat": {"type": "string", "description": "接着在哪个对话里做（对话编号）"},
                                             "text": {"type": "string", "description": "交代给它的话"},
                                             "title": {"type": "string", "description": "新对话的标题"}},
           "required": ["text"]})
    async def assign_work(args):
        t = chat.turn
        if t and getattr(t, "asks", 0) >= MAX_ASKS:
            return _err(f"这一轮已经派了 {MAX_ASKS} 件，先跟用户说一下进展。")
        try:
            card = desk.dispatch(pf, chat.chat_id, args.get("text"), agent=args.get("agent") or None,
                                 chat=args.get("chat") or None, title=args.get("title"))
        except desk.Problem as e:
            return _err(str(e))
        except Exception as e:
            return _err(f"没派出去：{e}")
        if t:
            t.asks = getattr(t, "asks", 0) + 1
        who = desk.local_name(card["agent"])
        where = f"新开了对话「{card['title']}」" if card["desk"] == "new" else f"转进了它的对话「{card['title']}」"
        return {"content": [{"type": "text", "text": f"已交给{who}，{where}，对话编号 {card['chat']}。做完后结果会交给你汇报，这一轮用一两句话收尾就好。"}]}

    @tool("ask_which", "用户说的事判断不了是哪一件（有两三个对话都像）时，列出候选对话让用户点选，不要猜。"
          "chats 写候选对话的编号（2～4 个，overview / search_chats 给的）。调用后这一轮只说一句「你说的是哪一件？」就收尾；"
          "用户点了以后，他的消息前面括号里会带上选的对话编号，「都不是」就是要新开一个。",
          {"type": "object", "properties": {"chats": {"type": "array", "items": {"type": "string"}, "description": "候选对话的编号"},
                                             "question": {"type": "string", "description": "问的话，默认「你说的是哪一件？」"}},
           "required": ["chats"]})
    async def ask_which(args):
        ids = args.get("chats") or []
        ids = [ids] if isinstance(ids, str) else ids
        try:
            rec = desk.choices(pf, chat.chat_id, args.get("question"), ids)
        except desk.Problem as e:
            return _err(str(e))
        return {"content": [{"type": "text", "text": f"已列出 {len(rec['items'])} 个候选对话给用户点。这一轮只说一句「你说的是哪一件？」。"}]}

    return [platform_agents, search_chats, open_chat, _overview_tool(chat, pf), assign_work, ask_which]


def _conn_tools(chat, pf):
    """接入 ccim 的应用开着时提供的工具（#616）：先 app_tools 看有哪些，再 app_call 调用。只管这台电脑上开着的应用。"""
    live = pf.live

    def text(t, bad=False):
        return {"content": [{"type": "text", "text": t}], **({"is_error": True} if bad else {})}

    @tool("app_tools", "列出现在开着、连着 ccim 的应用（比如笔记软件的插件）和它们提供的工具：名字、说明、参数。"
          "用户提到这些应用、要你在应用里查看或操作东西时先用它看，再用 app_call 调用。",
          {"type": "object", "properties": {}})
    async def app_tools(args):
        on = live.online()
        if not on:
            return text("现在没有开着的应用。请用户打开应用（应用里的 ccim 面板开着才算）。")
        out = [{"app": k, "name": v["name"], "tools": v["tools"]} for k, v in on.items()]
        return text(json.dumps(out, ensure_ascii=False, indent=1))

    @tool("app_call", "调用开着的应用提供的一个工具（先用 app_tools 看有哪些）。app 是应用编号或名字，tool 是工具名，args 按那个工具的参数给。",
          {"type": "object", "properties": {"app": {"type": "string"}, "tool": {"type": "string"}, "args": {"type": "object"}},
           "required": ["app", "tool"]})
    async def app_call(args):
        a = args.get("args")
        if isinstance(a, str):
            try:
                a = json.loads(a or "{}")
            except ValueError:
                return text("args 要是 JSON 对象。", True)
        ok, out = await asyncio.to_thread(live.call, str(args.get("app") or ""), str(args.get("tool") or ""), a or {})
        return text(out, not ok)

    return [app_tools, app_call]


def _app_tools(chat, pf):
    """应用（#103）：按应用在 app.json 里声明的数据接口增删改查，在对话右侧打开应用。只管这台电脑上的应用。"""
    from . import apps

    def text(t):
        return {"content": [{"type": "text", "text": t}]}

    def pick(key):
        a = apps.find(key)
        if not a:
            names = "、".join(f"{x['name']}（{x['id']}）" for x in apps.listing()) or "还没有应用"
            raise apps.Problem(f"没找到应用「{key}」。现有的：{names}")
        return a

    def run(fn):
        async def go(args):
            try:
                return text(await asyncio.to_thread(fn, args))
            except apps.Problem as e:
                return _err(str(e))
        return go

    def do_list(args):
        rows = apps.listing()
        if not rows:
            return "还没有应用。要做的话先读 ~/.ccim/apps/README.md。"
        out = []
        for a in rows:
            colls = "、".join(f"{k}（{(c or {}).get('name') or k}）" for k, c in apps.collections(a["id"]).items()) or "没有声明数据接口"
            out.append(f"- {a['name']}（编号 {a['id']}）：{a['desc']}　数据：{colls}")
        return "这台电脑上的应用（名字以这里为准，用户可能改过名）：\n" + "\n".join(out) + \
            "\n\n用 app_query 不带 collection 看某个应用的接口说明。"

    def do_query(args):
        a = pick(args.get("app"))
        coll = (args.get("collection") or "").strip()
        if not coll:
            return apps.describe(a["id"])
        if args.get("id"):
            r = apps.query(a["id"], coll, rid=args["id"])
            return json.dumps(r, ensure_ascii=False, indent=1) if r else "没有这条。"
        rows = apps.query(a["id"], coll, args.get("query") or "")
        return f"{len(rows)} 条：\n" + json.dumps(rows, ensure_ascii=False, indent=1)

    def do_save(args):
        a = pick(args.get("app"))
        rec = args.get("record")
        if isinstance(rec, str):
            try:
                rec = json.loads(rec)
            except ValueError:
                raise apps.Problem("record 要是 JSON 对象。")
        r = apps.save(a["id"], (args.get("collection") or "").strip(), rec)
        return f"存好了（id {r['id']}）。用户打开着「{a['name']}」的话会自动刷新。"

    def do_delete(args):
        a = pick(args.get("app"))
        apps.delete(a["id"], (args.get("collection") or "").strip(), args.get("id"))
        return "删了。"

    s = {"type": "string"}
    t_list = tool("app_list", "列出用户的应用（网页里「应用」那些小工具，比如竞品记录、文章库）：名字、说明、有哪些数据。"
                  "用户提到某个应用、要看或往里加数据时先用它找；名字以这里列出的为准。", {"type": "object", "properties": {}})(run(do_list))
    t_query = tool("app_query", "查应用里的数据。只给 app：返回这个应用的数据接口（集合、字段、填写说明），往里加东西前先看；"
                   "给 collection：列出这类数据的记录（query 是关键词，空格分开都要出现）；再给 id：读一条。",
                   {"type": "object", "properties": {"app": {**s, "description": "应用的名字或编号"}, "collection": s,
                                                      "query": s, "id": s}, "required": ["app"]})(run(do_query))
    t_save = tool("app_save", "往应用里新建或更新一条数据（按应用声明的字段，平台会检查）。record 带 id 就是更新那一条，只改给了的字段；"
                  "不带 id 是新建。已有同一个东西的记录时先 app_query 找到它的 id 再更新，不要重复建。",
                  {"type": "object", "properties": {"app": s, "collection": s, "record": {"type": "object"}},
                   "required": ["app", "collection", "record"]})(run(do_save))
    t_del = tool("app_delete", "删掉应用里的一条数据。", {"type": "object", "properties": {"app": s, "collection": s, "id": s},
                                                           "required": ["app", "collection", "id"]})(run(do_delete))

    @tool("app_open", "在用户的对话右侧打开一个应用给他看。用户说「打开 / 看下某个应用」、或者你刚往应用里加了东西、做好改好了应用时用。",
          {"type": "object", "properties": {"app": {**s, "description": "应用的名字或编号"}}, "required": ["app"]})
    async def app_open(args):
        try:
            a = await asyncio.to_thread(pick, args.get("app"))
        except apps.Problem as e:
            return _err(str(e))
        await chat.b.channel.send_app(chat.chat_id, a)
        return text(f"已在用户的对话右侧打开「{a['name']}」。")

    return [t_list, t_query, t_save, t_del, app_open]


async def _ask_far(pf, machine, group, me, to, text, depth):
    """在别的电脑上的群聊里替这个成员 @ 别人（#593）：交给群所在的电脑去 @，返回 [(名字, future 或 None)]，
    future 轮询那台电脑，结果是 (state, 回答)；None 是交给了群的主 Agent，不等。"""
    from .peers import Offline
    hdr = {"Content-Type": "application/json"}

    def post(path, body):
        status, _, data = pf.peers.forward(machine, "POST", path, json.dumps(body).encode(), hdr)
        try:
            r = json.loads(data or b"{}")
        except ValueError:
            r = {}
        return status, r

    try:
        status, r = await asyncio.to_thread(post, "/api/peer/ask", {"chat": group, "by": me, "to": to, "text": text,
                                                                     "depth": depth})
    except Offline:
        raise RuntimeError("群聊所在的电脑现在不在线，连不上。")
    if status == 404:
        raise RuntimeError("群聊所在的电脑上 ccim 版本较旧，还不能这样找人。请用户在网页「设置 → 电脑」里升级那台电脑。")
    if status != 200:
        raise RuntimeError(r.get("error") or f"出错了（{status}）")

    async def poll(rid):
        deadline = time.time() + 12 * 3600
        while time.time() < deadline:
            await asyncio.sleep(4)
            try:
                status, x = await asyncio.to_thread(post, "/api/peer/ask_result", {"rid": rid})
            except Offline:
                continue
            if status != 200:
                return "lost", "群聊所在的电脑重启过，没等到回答。"
            if x.get("done"):
                return x.get("state") or "done", x.get("text") or ""
        return "error", "等了太久没有回答。"
    jobs = [(r["main"], None)] if r.get("main") else []
    jobs += [(name, asyncio.ensure_future(poll(rid))) for rid, name in r.get("rids") or []]
    return jobs


def _deliver_later(pf, cid, name, f):
    if f.cancelled():
        return
    try:
        state, answer = f.result()
    except Exception as e:
        state, answer = "error", str(e)
    pf.deliver(cid, f"[你之前请{name}做的事有结果了]\n\n" + _outcome(name, state, answer))


def _mention_result(pf, rid, f):
    """@ 的回答（mentions 的 waiter，结果是那条记录）→ (state, 回答)。"""
    async def go():
        u = await f
        pf.mentions.waiters.pop(rid, None)
        return {"ok": "done"}.get(u.get("state"), u.get("state")), u.get("text") or ""
    return asyncio.ensure_future(go())


def _outcome(name, state, answer):
    state = {"ok": "done"}.get(state, state)
    if state == "done":
        return f"【{name}】\n{answer or '（没有回答）'}"
    return f"【{name}】没有做完（{ {'stopped': '被停下了', 'error': '出错了', 'lost': '平台重启过'}.get(state, state) }）：{answer}"


PERM_MODE = {"ask": "default"}               # 逐条确认：Claude Code 自己的询问模式；全部放行仍是 auto，由 _pre_tool 放行


def _tool_key(name, inp):
    return name + "\n" + json.dumps(inp, sort_keys=True, ensure_ascii=False)


def guest_of(b):
    """共享电脑上访客的 Agent（#154）：网页对话在 entry 里带着；飞书、微信按 agent_id 查 Agent 的 account。"""
    if b.entry.get("guest"):
        return b.entry["guest"]
    try:
        from . import agents
        return (agents.get(b.entry.get("agent_id") or "") or {}).get("account")
    except Exception:
        return None


def _look_around(chat):
    """查看这个项目的其他对话（只读）：飞书、各个微信号、终端或桌面端开的 Claude Code。"""
    from claude_agent_sdk import list_sessions
    from . import handoff

    def others():
        where = {c.get("session_id"): w for w, _, c in registry.all_chats(chat.b.path)}
        sessions = list_sessions(directory=chat.b.path, limit=40)
        hide = set()
        pf = getattr(chat.b.channel, "platform", None)
        if pf:                                # 共享出去的 Agent（#154）：别的账号在同一个目录里的对话不列
            from . import share
            owners = share.owner_map(pf)
            me = owners.get(chat.chat_id)
            hide = {m.get("session_id") for cid, m in pf.chats().items() if owners.get(cid) != me}
        return [(x, where.get(x.session_id, "终端或桌面端")) for x in sessions
                if x.session_id != chat.session_id and x.session_id not in hide]

    @tool("list_chats", "列出这个项目在其他地方的对话（飞书、微信、终端或桌面端），最近的在前。", {})
    async def list_chats(args):
        rows = others()
        if not rows:
            return {"content": [{"type": "text", "text": "这个项目没有别的对话。"}]}
        lines = []
        for x, w in rows[:20]:
            when = time.strftime("%m-%d %H:%M", time.localtime(x.last_modified / 1000))
            title = " ".join((x.custom_title or x.summary or x.first_prompt or "").split())[:40]
            lines.append(f"{x.session_id[:8]} · {w} · {when} · {title}")
        return {"content": [{"type": "text", "text": "\n".join(lines)}]}

    @tool("read_chat", "读这个项目另一个对话最近几轮的内容：用户说了什么、做了哪些操作、怎么回答的。id 用 list_chats 给的编号。",
          {"type": "object", "properties": {"id": {"type": "string", "description": "对话编号，前 8 位就行"},
                                             "turns": {"type": "integer", "description": "读最近几轮，默认 10"}},
           "required": ["id"]})
    async def read_chat(args):
        sid = (args.get("id") or "").strip().lower()
        rows = others()
        hits = [(x, w) for x, w in rows if sid and x.session_id.startswith(sid)]
        if len(hits) != 1:
            return _err("没有这个对话，先用 list_chats 看看编号。" if not hits else "编号对应了好几个对话，多写几位。")
        x, w = hits[0]
        n = max(1, min(int(args.get("turns") or 10), 50))
        ts = handoff.turns(chat.b.path, x.session_id, "0")
        text = handoff.render(ts[-n:]) if ts else "这个对话还没有内容。"
        if len(text) > 30000:
            text = "……（前面省略）\n" + text[-30000:]
        head = f"{w}的对话 {x.session_id[:8]}，最近 {min(n, len(ts))} 轮（共 {len(ts)} 轮）：\n\n"
        return {"content": [{"type": "text", "text": head + text}]}

    return [list_chats, read_chat]


async def _tools_ready():
    """开好工具的 socket（#178），开不了不影响对话，只是 ccim tool、MCP 服务用不了。"""
    from . import toolsock
    try:
        await toolsock.start()
    except Exception:
        log.warning("开工具 socket 出错", exc_info=True)


def ccim_bin():
    """只放 ccim 一个命令的目录，加到助手的 PATH 前面：后台进程的 PATH 里不一定有 ccim，又不能把整个 venv 的 bin 加进去（会换掉 python）。"""
    d = os.path.join(registry.HOME, "bin")
    exe = os.path.join(os.path.dirname(sys.executable), "ccim")
    link = os.path.join(d, "ccim")
    try:
        if os.path.exists(exe) and os.path.realpath(link) != os.path.realpath(exe):
            os.makedirs(d, exist_ok=True)
            tmp = link + ".tmp"
            if os.path.lexists(tmp):
                os.remove(tmp)
            os.symlink(exe, tmp)
            os.replace(tmp, link)
    except OSError:
        log.warning("放 ccim 命令出错", exc_info=True)
    return d


RELAY_WAIT = 20 * 60                          # send_to_chat 等回答最多等这么久


def _can_relay(chat, pf):
    """能用 send_to_chat 的（#121）：平台上主人和 Claude Code 底座 Agent 的私聊、群聊里被 @ 的成员、定时任务、
    侧边对话和侧边对话里被 @ 的（#714）。Skill 助手、借给访客的、访客叫的、别的电脑上的项目不给。"""
    if not (pf and chat.chat_type == "p2p" and chat.agent == "claude" and chat.chat_id in pf.chats()):
        return False
    e = chat.b.entry
    if e.get("helper") or e.get("lent") or chat.fenced():
        return False
    return not (pf.chats().get(chat.chat_id) or {}).get("remote_project")


def _send_to_chat(chat, pf):
    @tool("send_to_chat", "把一段话转交给这个 Agent 的另一个对话（网页对话，或者终端、桌面端里的 Claude Code 对话），"
          "由那个对话在它自己的上下文里处理，排在它手头这一轮后面。只在用户让你转达、交代事情给别的对话时用。"
          "id 用 list_chats 或 search_chats 给的编号。wait 为 true 时等它回答完把回答交给你（最多 20 分钟），否则发出去就返回。",
          {"type": "object", "properties": {"id": {"type": "string", "description": "对话编号，前 8 位就行"},
                                             "text": {"type": "string", "description": "要交给它的话，写清楚来龙去脉，它看不到这个对话"},
                                             "wait": {"type": "boolean", "description": "要不要等它回答"}},
           "required": ["id", "text"]})
    async def send_to_chat(args):
        cur = (getattr(chat, "current", None) or (None,))[0]
        if getattr(cur, "relayed", False):
            return _err("这条消息本身就是别的对话转交来的，不能再往外转交。需要的话在回答里说明，由用户决定。")
        sid = (args.get("id") or "").strip().lower()
        text = (args.get("text") or "").strip()
        if not sid or not text:
            return _err("id 和 text 都要写。")
        from claude_agent_sdk import list_sessions
        web = pf.chats().get(sid)
        if web is not None:                   # search_chats 列出的网页对话编号（#180）：换成它的会话
            sid = web.get("session_id") or ""
            if not sid:
                return _err("那个对话还没开始聊，转交不了。")
        sid = sid[2:] if sid.startswith("x:") else sid
        if web is not None:                   # 网页对话不看目录：侧边对话里被 @ 的在别人的目录里干活（#714），是不是同一个 Agent 由 relay 查
            hits = [sid] if sid != chat.session_id else []
        else:
            hits = [x.session_id for x in list_sessions(directory=chat.b.path, limit=40)
                    if sid and x.session_id.startswith(sid) and x.session_id != chat.session_id]
        if len(hits) != 1:
            how = "search_chats 不写关键词" if _searchable(chat) else "list_chats"
            return _err(f"没有这个对话，先用 {how} 看看编号。" if not hits else "编号对应了好几个对话，多写几位。")
        try:
            state, out = await pf.relay(chat.chat_id, hits[0], text, RELAY_WAIT if args.get("wait") else 0)
        except Exception as e:
            return _err(str(e))
        msg = {"open": f"这个对话正在{out}里开着，直接写进去会和那边分叉，没有转交。"
                       "如果 ListAgents 里能看到它，用 SendMessage 发给它；看不到就请用户在那边转达。",
               "sent": "已经转交过去了，它会在手头这一轮之后处理。",
               "waiting": "已经转交过去，20 分钟内还没回答完，之后的回答在那个对话里看。",
               "done": f"它的回答：\n{out}", "stopped": "转交过去了，但它被停下了，没有回答。",
               "error": f"转交过去了，但它出错了：{out}"}.get(state, f"{state}：{out}")
        return {"content": [{"type": "text", "text": msg}], **({"is_error": True} if state in ("open", "error") else {})}
    return send_to_chat


def _notify_kinds(chat):
    """平台上主人和 Agent 的私聊（含定时任务）里，这个 Agent 接上的飞书、微信（#463）。别的对话（飞书、微信里的、访客、侧边对话）不给。"""
    e = chat.b.entry
    pf = getattr(chat.b.channel, "platform", None)
    if not (pf and e.get("agent_id") and chat.chat_type == "p2p" and chat.chat_id in pf.chats()):
        return []
    if e.get("helper") or e.get("lent") or e.get("side") or chat.fenced() or chat._guest():
        return []
    try:
        from . import agents
        return [k for k, _ in agents.channels_of(e["agent_id"])]
    except Exception:
        log.debug("读不到 Agent 接的渠道", exc_info=True)
        return []


def notify_note(kinds):
    if not kinds:
        return ""
    from .agents import CHANNEL_LABEL
    names = "、".join(CHANNEL_LABEL[k] for k in kinds)
    return (f"\n- 你还接了{names}：用户在{names}里和你私聊是另外的对话，和这里不通，这里的回答{names}上收不到。"
            f"用户要你有情况时提醒、你在盯着某件事（定时任务、监听）发现要用户处理时，用 mcp__ccim__notify_user 发到{names}，"
            "一条写清楚是什么事、要用户做什么；不用打开微信、飞书的客户端去发。")


def _notify_user(chat):
    from .agents import CHANNEL_LABEL
    kinds = _notify_kinds(chat)
    names = "、".join(CHANNEL_LABEL[k] for k in kinds)
    @tool("notify_user", f"给用户发一条{names}消息（发到用户和你的{names}私聊），用户在手机上能马上看到。"
          "用户要你有情况时提醒、或者你盯着的事有结果要用户处理时用；普通回答照常写在这里，不要每轮都发。"
          "channel 不写就发到接上的所有渠道。",
          {"type": "object", "properties": {"text": {"type": "string", "description": "要发的话，写清楚是什么事、要用户做什么，对方看不到这个对话"},
                                             "channel": {"type": "string", "enum": kinds, "description": "只发到哪个渠道：" +
                                                         "、".join(f"{k}（{CHANNEL_LABEL[k]}）" for k in kinds)}},
           "required": ["text"]})
    async def notify_user(args):
        text = (args.get("text") or "").strip()
        if not text:
            return _err("text 是空的。")
        from . import agents
        ch = args.get("channel")
        res = await asyncio.to_thread(agents.notify_owner, chat.b.entry["agent_id"], text[:1500], [ch] if ch else None)
        if not res:
            return _err("没有接上这个渠道，没发出去。")
        how = {"sent": "已发出", "offline": "那边没在运行，等它启动后发出，告诉用户去 Agent 设置里启动",
               "no_owner": "还没有人认领这个机器人，没发出去"}
        msg = "；".join(f"{n}：{how[st]}" for n, st in res)
        return {"content": [{"type": "text", "text": msg}], **({"is_error": True} if all(st == "no_owner" for _, st in res) else {})}
    return notify_user


def kb_dir_note(kdirs):
    """应用挂到对话上的文件夹知识库（#851）：[(名字, 绝对路径, 应用写的说明)]。"""
    if not kdirs:
        return ""
    parts = []
    for n, d, note in kdirs:
        parts.append(f"  - 「{n}」：{d}" + ("\n    " + "\n    ".join(note.strip().splitlines()) if note.strip() else ""))
    return ("\n- 用户给这个对话挂了下面的文件夹当知识库，这个对话里的每个问题都以它们为准回答"
            "（先用 Glob / Grep / Read 在里面查，用到了哪篇写出它的标题；里面没有的就直接说没有，不要自己编）：\n"
            + "\n".join(parts) + "\n  不要改这些文件夹里的文件，除非用户明确让你改。\n")


def role_note(entry):
    """Agent 的角色说明，接在系统提示后面。"""
    role = (entry.get("role") or "").strip()
    try:                                      # 带上名字（#180）：群聊、以前的对话记录里按名字称呼它，不知道自己叫什么会当成别人
        from . import agents
        name = (agents.get(entry.get("agent_id") or "") or {}).get("name")
    except Exception:
        name = None
    who = f"你是这个平台上的 Agent「{name}」。" if name else ""
    return f"\n\n## 你的角色\n{who}{chr(10) if who and role else ''}{role}" if who or role else ""


def prompt_note(text, channel):
    return text.format(label=channel.label or "聊天软件", style=channel.style or "排版简单，不要用表格和 HTML。")


def _err(text):
    return {"content": [{"type": "text", "text": text}], "is_error": True}
