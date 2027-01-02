"""用 Codex 代替 Claude Code：每个聊天对应一个 Codex 对话（thread）。

旧版本的一轮 = 跑一次 `codex exec --json`（接着聊就是 `codex exec ... resume <thread_id> <消息>`），读它逐行吐出的事件：
thread.started（对话编号）→ turn.started → item.started / item.completed（命令、改文件、回复……）→ turn.completed / turn.failed。
标准输入必须关掉，否则它一直等输入。

和 Claude Code 的不同：
- 新版本（STEER_MIN 起）一轮改用 `codex app-server`（#1057）：任务进行中再来的消息 turn/steer 直接补充进这一轮，
  /stop 用 turn/interrupt。更旧的照旧跑 exec，它不接受中途补充（`codex queue` 放进去它也看不到），消息排到这一轮之后。
- ccim 的工具（发文件、@ 群成员等）经 MCP 服务 mcpstdio.py 挂上（#178，每一轮用 -c 传），调用回到这个进程（toolsock）。
  以前约定在回复里写「[发送文件] 路径」，老对话还会这样写，照旧认。
- 模型、思考深度、沙箱、审批跟随 Codex 自己的设置（~/.codex/config.toml、项目 .codex/config.toml），ccim 只在用户单独设置时传。
"""
import asyncio, glob, hashlib, json, logging, os, re, signal, sys, time, tomllib

from .history import NOTE_DONE
from .progress import describe_tool, short
from . import devices, history, registry, share, usage
from .session import SKILL_SHARE, Chat, Turn, _can_sync, _tools_ready, guest_of, prompt_note, role_note

log = logging.getLogger("ccim.codex")

LINE_LIMIT = 64 * 1024 * 1024
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp")
NOTE = """\
（以下是 ccim 的说明，不用回复这一段）你正在通过{label}和用户对话，用户多半在手机上看回复：
- 回答简洁，{style}
- 需要把图片、视频、文件交给用户时，调用 ccim 的 send_file 工具发到聊天里。
- 用户发来的图片和文件已保存到本地，路径写在消息里。
- 没有交互式提问框，有问题直接在回复里问。
- 用户要你到点或每隔一段时间做某件事时，用命令 `ccim schedule add` 建定时任务（用法看 `ccim schedule add --help`），
  到点后任务会发回这个对话交给你；查看、暂停、删除也用 `ccim schedule`。跟用户说的时候不提命令：用户在网页的「定时」页能看、能改、能停，也可以直接让你停。

"""
RECONNECT = "网络不稳，重连中"
TOOL_WAIT = 25 * 60                           # 工具最多等这么久：问别的 Agent、转交要等它答完（最多 20 分钟）


def mcp_config(env):
    """把 ccim 的工具作为 MCP 服务挂到这一轮（#178）。Codex 不把自己的环境变量交给 MCP 服务，令牌要写明；
    没人能批准，这个服务的工具自动放行（要人拍板的工具自己会弹确认）。键是 Codex 配置的点分路径。"""
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mcpstdio.py")
    return {f"mcp_servers.ccim.{k}": v for k, v in (
        ("command", sys.executable), ("args", ["-I", script]),
        ("env.CCIM_TOKEN", env["CCIM_TOKEN"]), ("env.CCIM_TOOLS", env["CCIM_TOOLS"]),
        ("default_tools_approval_mode", "approve"), ("tool_timeout_sec", TOOL_WAIT), ("startup_timeout_sec", 30))}


def mcp_args(env):
    out = []
    for k, v in mcp_config(env).items():
        out += ["-c", f"{k}={json.dumps(v)}"]
    return out


GUEST_CONFIG = {"sandbox_workspace_write.network_access": True,   # 访客：网络只放行外网，本机、局域网地址经 Codex 的网络代理拦下（#181）
                "features.network_proxy.enabled": True, "features.network_proxy.domains": {"*": "allow"}}
SEND_RE = re.compile(r"^\s*\[发送文件\]\s*(.+?)\s*$", re.M)
FORK_WAIT = 60


async def fork_thread(exe, thread_id, turn_id, env, cwd):
    """从 Codex 对话的某一轮分出一个新对话，只带到这一轮为止（#1018），返回新对话的编号。
    exec 的 fork 只能整个对话一起分，截到某一轮要走 app-server 的 thread/fork（lastTurnId）。"""
    proc = await asyncio.create_subprocess_exec(
        exe, "app-server", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, cwd=cwd, limit=LINE_LIMIT, start_new_session=True, env=env)

    async def call(i, method, params):
        proc.stdin.write((json.dumps({"id": i, "method": method, "params": params}) + "\n").encode())
        await proc.stdin.drain()
        async for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == i:
                if msg.get("error"):
                    raise RuntimeError((msg["error"] or {}).get("message") or "Codex 分叉失败")
                return msg.get("result") or {}
        raise RuntimeError("Codex 分叉时意外退出")

    async def go():
        await call(1, "initialize", {"clientInfo": {"name": "ccim", "version": "1"}})
        proc.stdin.write(b'{"method":"initialized"}\n')
        r = await call(2, "thread/fork", {"threadId": thread_id, "lastTurnId": turn_id, "excludeTurns": True})
        new = (r.get("thread") or {}).get("id")
        if not new:
            raise RuntimeError("Codex 没有返回分出来的对话")
        return new
    try:
        return await asyncio.wait_for(go(), FORK_WAIT)
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await proc.wait()


STEER_MIN = (0, 177, 0)                       # 从这个版本起用 app-server 跑一轮（能中途补充，#1057）；更旧的照旧用 exec
V2_TYPES = {"commandExecution": "command_execution", "fileChange": "file_change", "mcpToolCall": "mcp_tool_call",
            "webSearch": "web_search", "agentMessage": "agent_message"}


STEER_WAIT = 90                               # 补充来时这一轮还在开始：最多等这么久，等不到就排到后面


def _images(text):
    """消息里单独一行的图片路径：直接给 Codex 看。"""
    return [p for p in re.findall(r"^(/\S+)$", text, re.M) if p.lower().endswith(IMAGE_EXT) and os.path.isfile(p)]


def _inputs(text):
    return [{"type": "text", "text": text}] + [{"type": "localImage", "path": p} for p in _images(text)]


def _v1(item):
    """app-server 的条目写法（commandExecution）换成 exec 的（command_execution），describe 两边共用。"""
    item = dict(item or {})
    item["type"] = V2_TYPES.get(item.get("type"), item.get("type"))
    return item


class AppServer:
    """一轮用一个 `codex app-server`（标准输入输出上的 JSON-RPC，#1057）。exec 跑起来就不再收消息，
    app-server 能在这一轮进行中 turn/steer 补充、turn/interrupt 停下。读输出的任务把回应交给等它的调用，
    通知放进 events，Codex 来要批准等请求一律回绝（和 exec 一样没人能批准）。"""

    def __init__(self, proc):
        self.proc, self.n, self.waiting = proc, 0, {}
        self.events = asyncio.Queue()
        self.thread = self.turn_id = None
        self.err = []                         # 标准错误的最后几行：异常退出时拿来报错
        self.reader = asyncio.create_task(self._read())
        self.err_reader = asyncio.create_task(self._read_err())

    @classmethod
    async def start(cls, exe, env, cwd):
        proc = await asyncio.create_subprocess_exec(
            exe, "app-server", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, cwd=cwd, limit=LINE_LIMIT, start_new_session=True, env=env)
        srv = cls(proc)
        await srv.call("initialize", {"clientInfo": {"name": "ccim", "version": "1"}})
        srv.notify("initialized")
        return srv

    def _write(self, msg):
        if self.proc.returncode is None and not self.proc.stdin.is_closing():
            self.proc.stdin.write((json.dumps(msg) + "\n").encode())

    def notify(self, method, params=None):
        self._write({"method": method, **({"params": params} if params is not None else {})})

    async def call(self, method, params=None):
        self.n += 1
        fut = self.waiting[self.n] = asyncio.get_running_loop().create_future()
        self._write({"id": self.n, "method": method, "params": params or {}})
        try:
            await self.proc.stdin.drain()
        except (ConnectionError, OSError):
            pass
        return await fut

    async def _read(self):
        try:
            async for line in self.proc.stdout:
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if "id" in msg and "method" in msg:   # Codex 来的请求（批准等）：回绝
                    self._write({"id": msg["id"], "error": {"code": -32601, "message": "not supported"}})
                elif "id" in msg:
                    fut = self.waiting.pop(msg["id"], None)
                    if fut and not fut.done():
                        if msg.get("error"):
                            fut.set_exception(RuntimeError(_readable((msg["error"] or {}).get("message") or "Codex 出错了")))
                        else:
                            fut.set_result(msg.get("result") or {})
                elif msg.get("method"):
                    self.events.put_nowait(msg)
        finally:
            for fut in self.waiting.values():
                if not fut.done():
                    fut.set_exception(RuntimeError("Codex 意外退出"))
            self.waiting.clear()
            self.events.put_nowait(None)

    async def _read_err(self):
        async for line in self.proc.stderr:
            self.err = (self.err + [line.decode("utf-8", "replace").rstrip()])[-20:]

    def last_error(self):
        lines = [l for l in self.err if l.strip() and "failed to refresh available models" not in l]
        return short(lines[-1], 300) if lines else None

    async def close(self):
        """关掉标准输入让它自己退出（对话记录写完），等不到再杀。"""
        try:
            self.proc.stdin.close()
        except (ConnectionError, OSError, RuntimeError):
            pass
        try:
            await asyncio.wait_for(self.proc.wait(), 5)
        except asyncio.TimeoutError:
            try:
                self.proc.kill()
            except ProcessLookupError:
                pass
            await self.proc.wait()
        for task in (self.reader, self.err_reader):
            try:
                await asyncio.wait_for(task, 2)
            except (asyncio.TimeoutError, Exception):
                task.cancel()


def _readable(msg):
    """Codex 把服务端的错误原样包成 JSON 字符串，取出里面那句话。"""
    try:
        d = json.loads(msg)
        return (d.get("error") or {}).get("message") or d.get("message") or msg
    except (ValueError, TypeError, AttributeError):
        return msg


_VERS = {}                                    # 路径 → (修改时间, 版本号)
_FOUND = [0.0, None]                          # 上次找的时间、结果：整体状态每次都问，不必每次都跑 --version


def _version(path):
    """codex-cli 0.170.0 → (0, 170, 0)；alpha 等后缀不算。认不出返回 None。按文件修改时间缓存。"""
    import subprocess
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return None
    hit = _VERS.get(path)
    if hit and hit[0] == mt:
        return hit[1]
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", out)
    v = tuple(int(x) for x in m.groups()) if m else None
    _VERS[path] = (mt, v)
    return v


def _candidates():
    """本机能直接跑的 codex 原生程序（都不经过 node，后台进程里也能跑）：
    Codex 桌面端自己维护、自动升级的那份；ChatGPT 桌面版自带的；nvm 装的。"""
    out = [os.path.expanduser("~/.codex/packages/app-server-daemon/current/bin/codex"),
           "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"]
    out += sorted(glob.glob(os.path.expanduser(
        "~/.nvm/versions/node/*/lib/node_modules/@openai/codex/node_modules/@openai/codex-darwin-*/vendor/*/bin/codex")))
    if sys.platform.startswith("linux"):      # Linux 服务器上多半是 npm 全局装的（#522）
        for root in ("~/.nvm/versions/node/*/lib", "~/.npm-global/lib", "~/.local/lib", "/usr/local/lib", "/usr/lib"):
            for tail in ("bin/codex", "codex/codex"):
                out += sorted(glob.glob(os.path.expanduser(
                    root + "/node_modules/@openai/codex/node_modules/@openai/codex-linux-*/vendor/*/" + tail)))
    return [p for p in out if os.access(p, os.X_OK)]


def find_codex():
    """用版本最新的那个（#499）：新模型只有新版本能用，旧版本选上会报不支持；模型清单 ~/.codex/models_cache.json
    是几份 codex 共用的，谁最近跑过就是谁拉的，列表里有的新模型旧版本未必认。"""
    now = time.time()
    if now - _FOUND[0] < 60:
        return _FOUND[1]
    found = _candidates()
    best = max(found, key=lambda p: _version(p) or (0,), default=None) if found else None
    _FOUND[:] = [now, best]
    return best


def _toml(path):
    with open(path, "rb") as f:
        return tomllib.load(f)


def defaults(path):
    """Codex 自己设置里的模型和思考深度：项目 .codex/config.toml 优先，其次 ~/.codex/config.toml。"""
    model = effort = None
    for f in (os.path.join(path, ".codex", "config.toml"), os.path.expanduser("~/.codex/config.toml")):
        try:
            c = registry.load_file(f, _toml)  # 列表里每个 Codex 对话都要查一遍：一次请求里只读一遍（#264）
        except (OSError, ValueError):
            continue
        model = model or c.get("model")
        effort = effort or c.get("model_reasoning_effort")
    return model, effort


FAST_TIERS = ("fast", "priority")             # Codex 设置里写这两个都是极速（/fast 存的是 fast，清单里的编号是 priority）


def fast_default(path):
    """Codex 自己设置里开没开极速（#1120）：项目 .codex/config.toml 优先，其次 ~/.codex/config.toml 的 service_tier。"""
    for f in (os.path.join(path, ".codex", "config.toml"), os.path.expanduser("~/.codex/config.toml")):
        try:
            tier = registry.load_file(f, _toml).get("service_tier")
        except (OSError, ValueError):
            continue
        if tier:
            return str(tier).lower() in FAST_TIERS
    return False


def _command(cmd):
    """`/bin/zsh -lc 'ls -la'` → `ls -la`。"""
    if isinstance(cmd, list):
        cmd = " ".join(cmd)
    m = re.match(r"^\S*/(?:ba|z)?sh -l?c (.*)$", cmd or "", re.S)
    if not m:
        return cmd or ""
    inner = m.group(1).strip()
    if len(inner) > 1 and inner[0] == inner[-1] and inner[0] in "'\"":
        inner = inner[1:-1]
    return inner


def describe(item):
    """Codex 的一步，写成工作中卡片上的一行；返回 None 表示不显示。"""
    kind = item.get("type")
    if kind == "command_execution":
        return "运行：" + short(_command(item.get("command")), 80)
    if kind == "file_change":
        names = [os.path.basename(c.get("path", "")) for c in item.get("changes") or []]
        return "修改 " + "、".join(n for n in names if n)[:80] if names else "修改文件"
    if kind == "mcp_tool_call":
        return describe_tool(f"mcp__{item.get('server') or ''}__{item.get('tool') or ''}", item.get("arguments") or {})
    if kind == "web_search":
        return "搜索：" + short(item.get("query"), 50)
    return None


class CodexChat(Chat):
    agent = "codex"
    SID_KEY = "codex_session_id"
    skills_sig = None                         # 这一轮对应哪一版平台 Skill 清单（_opening）
    SNAP_BG = False                           # 没有工具调用前的钩子，快照拍完再开工（#835）
    fast = None                               # 极速（#1120），见 __init__

    def __init__(self, bridge, chat_id, chat_type, fork_from=None):
        super().__init__(bridge, chat_id, chat_type, fork_from)
        self.proc = None                      # fork_at 是 Codex 的轮次编号：第一次开口前先分出到这一轮为止的对话（#1018）
        self.srv = None                       # app-server 跑的这一轮（#1057）
        self.steer = False                    # 这一轮用 app-server：补充等它开始再交
        self.fast = bridge.saved(chat_id).get("fast")   # 极速（#1120）：True / False 是这个对话选过的，None 跟随 Codex 设置

    # ----- 和 Claude Code 不同的几处 -----

    async def inject(self, prompt, reply_to=None):
        """app-server 跑的这一轮：turn/steer 补充进去，Codex 下一步就会看到（#1057）。
        exec 跑的不接受补充，返回 False 由调用方排到这一轮之后。"""
        t = self.turn
        waited = time.monotonic()
        while (t and self.turn is t and not t.ready and not self.stopping and (t.wording or self.steer)
               and time.monotonic() - waited < STEER_WAIT):   # 还在开 app-server、接着上次的对话：等这一轮开始再补充
            await asyncio.sleep(0.1)
        srv = self.srv
        if not t or self.turn is not t or not t.ready or self.stopping or not srv or not srv.turn_id:
            return False
        if hasattr(prompt, "fence") and self._eff(prompt.fence) != self._eff(self.as_fence):
            return False                      # 多人群聊：别人的话不补进这一轮（这一轮的权限是另一个人的），排到后面按他的权限跑
        async with self.injecting:
            text = await self._to_model(prompt)
            if self.stopping and not self.skipping:   # 译的时候用户发了 /stop：和已经交过去的一样，一起停掉
                return True
            if self.turn is not t or self.srv is not srv:   # 译的时候这一轮结束了
                return False
            try:
                await asyncio.wait_for(srv.call("turn/steer", {"threadId": srv.thread, "expectedTurnId": srv.turn_id,
                                                               "input": _inputs(text)}), 15)
            except Exception as e:             # 刚好答完了等：照常排到后面
                log.info("补充消息没交给 Codex：%s", e)
                return False
        t.steps.append("收到补充：" + short(prompt, 40))
        return True

    async def _interrupt(self):
        if not self.turn:
            return False
        self.stopping = True
        srv = self.srv
        if srv and srv.turn_id and srv.proc.returncode is None:
            try:
                await asyncio.wait_for(srv.call("turn/interrupt", {"threadId": srv.thread, "turnId": srv.turn_id}), 5)
                return True
            except Exception:
                log.info("Codex 没接受停下，结束进程", exc_info=True)
        if self.proc and self.proc.returncode is None:   # exec，或 app-server 这一轮还没开始
            try:
                self.proc.send_signal(signal.SIGINT)
            except ProcessLookupError:
                pass
        return True

    async def _connect(self):
        pass

    async def _disconnect(self):
        pass

    def set(self, **kw):
        super().set(**kw)
        if kw.get("model"):
            self._fit_effort()

    def follow(self, key):
        super().follow(key)
        if key == "model":
            self._fit_effort()

    def _fit_effort(self):
        """换了模型，这个对话单独选的思考深度新模型没有（比如持续工作）：回到默认，不把不认的档位传给 Codex（#1049）。"""
        own = self.b.saved(self.chat_id).get("effort")
        if self.agent == "codex" and own:
            from . import models
            if not models.codex_effort_ok(own, self.model, self.b.path):
                self.follow("effort")

    def effective(self):
        m, e = defaults(self.b.path)
        return self.model or m or "默认", self.effort or e or "默认", bool(self.model), bool(self.effort)

    def fast_tier(self):
        """当前模型极速档的编号，没有极速档（或不是 Codex）返回 None（#1120）。"""
        if self.agent != "codex":
            return None
        from . import models
        return models.codex_fast_tier(self.model, self.b.path)

    def fast_on(self):
        """现在用不用极速：这个对话选过的，没选过跟随 Codex 设置；模型没有极速档就是不用。"""
        if not self.fast_tier():
            return False
        return fast_default(self.b.path) if self.fast is None else bool(self.fast)

    def _tier(self):
        """这一轮要传给 Codex 的 service_tier：对话没选过不传（跟随 Codex 设置），选了极速传极速档，选了标准传 default。"""
        if self.agent != "codex" or self.fast is None:
            return None
        return (self.fast_tier() or None) if self.fast else "default"

    async def _after_turn(self):
        """占用在一轮里取过了（读本地记录，很快，而且要赶在发回答之前），收尾之后不用再取。"""

    async def _context(self):
        """这一轮的 exec 退出后记录已写完。要在 _finish 之前：群聊转回主对话时带的是这里记下的占用。"""
        ctx = self.session_id and await asyncio.to_thread(usage.codex_context, self.session_id)
        if ctx:
            self._save_ctx(ctx)

    # ----- 一轮 -----

    def _opening(self, prompt, fresh):
        """交给底座的话：新会话前面加 ccim 的说明、角色和平台 Skill 清单；接着聊的（也包括分叉出来的）只在清单没给过、变了时补一份（#955）。
        这些底座没有 Claude Code 那样的插件参数，清单只能写在消息里。"""
        from . import agents, skills
        aid = self.b.entry.get("agent_id")
        try:
            brief = skills.brief(agents.get(aid) if aid else None)
        except Exception:
            log.warning("列平台 Skill 出错", exc_info=True)
            brief = None
        self.skills_sig = None if brief is None else hashlib.md5(brief.encode()).hexdigest()[:12] if brief else ""
        if fresh:
            head = (prompt_note(NOTE, self.b.channel).rstrip("\n") + devices.perm_note() + (SKILL_SHARE if _can_sync(self) else "")
                    + (f"\n\n{brief}" if brief else "") + role_note(self.b.entry))
            return f"{head}\n\n{NOTE_DONE}{prompt}"
        sid, _, given = (self.b.saved(self.chat_id).get("skills_given") or "").partition(":")
        if not self.session_id or sid != self.session_id:
            given = ""
        if brief is None or given == self.skills_sig:
            return prompt
        return f"（以下是 ccim 的说明，不用回复这一段）\n{brief or '平台 Skill 现在一个都没有了，之前给的清单作废。'}\n\n{NOTE_DONE}{prompt}"

    def _opened(self):
        """这一轮答出来了：记下这个会话看过哪一版清单。没答出来的不记，下一条再给。"""
        if self.session_id and self.skills_sig is not None:
            self.b.save(self.chat_id, skills_given=f"{self.session_id}:{self.skills_sig}")

    async def _turn_inner(self, prompt, reply_to):
        t = self.turn = Turn()
        ticker = asyncio.create_task(self._tick(t, reply_to))
        result, error, completed = None, None, False
        try:
            exe = find_codex()
            if not exe:
                raise RuntimeError("这台电脑上找不到 Codex，先安装 ChatGPT 桌面版或 Codex 命令行")
            self.steer = (_version(exe) or (0,)) >= STEER_MIN
            prompt = await self._to_model(prompt)   # 中英翻译（#966）
            guest = self._guest()             # 多人群聊里访客叫的这一轮也算（#419）
            if guest:                         # 共享电脑上的访客（#154）：主人允许才能用，只能写自己的目录
                if not share.codex_ok(guest):
                    raise RuntimeError("这台电脑现在只能用 Claude Code，去 Agent 设置里把底座换成 Claude Code")
            await _tools_ready()
            env = self.ccim_env()
            if not self.session_id and self.fork_from and self.fork_at:
                try:
                    self.session_id = await fork_thread(exe, self.fork_from, self.fork_at, {**os.environ, **env}, self.b.path)
                except Exception as e:
                    log.warning("Codex 分叉失败", exc_info=True)
                    self.fork_from = self.fork_at = None   # 下一条消息改成新对话，不至于一直失败
                    self.b.save(self.chat_id, fork_from=None, fork_at=None)
                    raise RuntimeError(f"没能从那条回答分出来：{short(str(e), 200)}")
                self.fork_from = self.fork_at = None
                self.b.save(self.chat_id, fork_from=None, fork_at=None, **{self.SID_KEY: self.session_id})
            # 说明和平台 Skill 清单（#955）：在分 app-server / exec 之前加，两种跑法都带上；用户的话已经译好了，清单不译
            prompt = self._opening(prompt, not self.session_id and not self.fork_from)
            run = self._run_app if self.steer else self._run_exec
            result, error, completed = await run(t, exe, prompt, guest, env)
            if completed and result and self.session_id:   # 记下这是会话里的哪一轮，以后从这条回答分叉（#1018）
                t.uuid = await asyncio.to_thread(history.codex_last_turn, self.session_id)
        finally:
            ticker.cancel()
            self.proc = self.srv = None
            self.steer = False
        if result and not error:
            t.steps = [s for s in t.steps if s != RECONNECT]   # 已经回答了，重连只是过程，不留在卡片上
        if result:
            self._opened()
            result = await self._send_files(result)
        await self._context()
        await self._finish(t, result, error, reply_to)

    def _got_thread(self, tid):
        if tid and tid != self.session_id:
            self.session_id = tid
            self.fork_from = None
            self.b.save(self.chat_id, fork_from=None, **{self.SID_KEY: self.session_id})

    def _fork_failed(self):
        if self.fork_from and not self.session_id:   # 分支没开成：下一条消息改成新对话，不至于一直失败
            self.fork_from = None
            self.b.save(self.chat_id, fork_from=None)

    def _step(self, item, done):
        """开始时报命令、工具调用等；改文件只在完成时报；回答在完成时说。"""
        kind = item.get("type")
        if done and kind == "agent_message":
            if (item.get("text") or "").strip():
                self.turn.say(item["text"])
        elif done == (kind == "file_change"):
            d = describe(item)
            if d:
                self.turn.steps.append(d)
        if done and kind == "command_execution":   # 建 issue、开 PR 记到对话上（#157）；输出的字段名两种跑法不一样
            try:
                self._note_issues(_command(item.get("command")), item.get("aggregatedOutput") or item.get("aggregated_output") or "")
            except Exception:
                log.warning("记 issue 出错", exc_info=True)

    async def _run_app(self, t, exe, prompt, guest, env):
        """用 app-server 跑这一轮（#1057），返回 (回答, 出错, 是否答完)。"""
        result = error = last_error = None
        completed = done = False
        cfg = mcp_config(env)
        if self.effort:
            cfg["model_reasoning_effort"] = self.effort
        tier = self._tier()
        if tier:
            cfg["service_tier"] = tier
        common = {"cwd": self.b.path, "approvalPolicy": "never", "config": cfg}   # 和 exec 一样没人能批准
        if self.model:
            common["model"] = self.model
        if guest:
            common["sandbox"] = "workspace-write"
            cfg.update(GUEST_CONFIG)
        srv = self.srv = await AppServer.start(exe, {**os.environ, **env}, self.b.path)
        self.proc = srv.proc
        try:
            if self.stopping:                 # 译消息的时候就停了（#966）
                return None, None, False
            if self.session_id:
                r = await srv.call("thread/resume", {"threadId": self.session_id, "excludeTurns": True, **common})
            elif self.fork_from:              # 接着别处的对话聊：另开一个分支，原来那个不受影响
                r = await srv.call("thread/fork", {"threadId": self.fork_from, "excludeTurns": True, **common})
            else:
                r = await srv.call("thread/start", common)
            srv.thread = (r.get("thread") or {}).get("id")
            self._got_thread(srv.thread)
            # 接着以前的对话聊：对话里记着上次的速度，这一轮再明说一次，改过的才生效
            r = await srv.call("turn/start", {"threadId": srv.thread, "input": _inputs(prompt),
                                              **({"serviceTier": tier} if tier else {})})
            srv.turn_id = (r.get("turn") or {}).get("id")
            t.ready = time.monotonic()
            self.handed(t)                    # 有回执才算交过去了：重启后不再把原话交一遍（#1170）
            if self.stopping:
                await self._interrupt()
            while True:
                msg = await srv.events.get()
                if msg is None:
                    break
                m, p = msg["method"], msg.get("params") or {}
                if p.get("turnId") and srv.turn_id and p["turnId"] != srv.turn_id:
                    continue
                if m in ("item/started", "item/completed"):
                    self._step(_v1(p.get("item")), m == "item/completed")
                elif m == "error":
                    # 不一定是失败：网络断了 Codex 会自己重连（willRetry），之后照样回答。先记下，最后没有回答才算出错
                    last_error = (p.get("error") or {}).get("message") or last_error
                    if p.get("willRetry") and RECONNECT not in t.steps:
                        t.steps.append(RECONNECT)
                elif m == "turn/completed":
                    turn = p.get("turn") or {}
                    if turn.get("id") and srv.turn_id and turn["id"] != srv.turn_id:
                        continue
                    done = True
                    if turn.get("status") == "completed":
                        result, completed = t.text, True
                    elif turn.get("status") == "failed" and not self.stopping:
                        error = _readable((turn.get("error") or {}).get("message") or last_error) or "Codex 出错了"
                        self._fork_failed()
                    break
        except RuntimeError as e:             # 开对话、开始这一轮时出错，或 Codex 意外退出
            if not self.stopping:
                error = str(e)
                self._fork_failed()
        finally:
            await srv.close()                 # 等它退出：对话记录写完，后面才读得到占用和轮次
        if error == "Codex 意外退出":
            error = srv.last_error() or f"Codex 异常退出（{srv.proc.returncode}）"
        if not result and t.text and not error:
            result = t.text                   # 没等到 turn/completed 也有回答：照发
        if not result and not error and not self.stopping and not done:
            error = _readable(last_error) if last_error else srv.last_error() or "Codex 意外退出"
        return result, error, completed

    async def _run_exec(self, t, exe, prompt, guest, env):
        """旧版本的 codex：一轮跑一次 `codex exec --json`，跑起来就不再收消息。返回 (回答, 出错, 是否答完)。"""
        result, error, last_error, completed = None, None, None, False
        args = [exe, "exec", "--json", "--skip-git-repo-check", "-C", self.b.path]
        if guest:
            # 网络只放行外网，本机、局域网地址经 Codex 的网络代理拦下（#181）
            args += ["-s", "workspace-write", "-c", "sandbox_workspace_write.network_access=true",
                     "-c", "features.network_proxy.enabled=true", "-c", 'features.network_proxy.domains={"*"="allow"}']
        args += mcp_args(env)
        if self.model:
            args += ["-m", self.model]
        if self.effort:
            args += ["-c", f"model_reasoning_effort={self.effort}"]
        if tier := self._tier():
            args += ["-c", f"service_tier={tier}"]
        for p in _images(prompt):             # 用户发来的图片直接给 Codex 看
            args.append(f"--image={p}")       # 不能写成「-i 路径」：-i 能接多个文件，会把后面的消息也当成图片吞掉
        if self.session_id:
            args += ["resume", self.session_id, prompt]
        elif self.fork_from:                  # 接着别处的对话聊：另开一个分支，原来那个不受影响
            args += ["fork", self.fork_from, prompt]
        else:
            args.append(prompt)
        self.proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, cwd=self.b.path, limit=LINE_LIMIT, start_new_session=True,
            env={**os.environ, **env})
        if self.stopping:                     # 译消息的时候就停了（#966）
            await self._interrupt()
        t.ready = time.monotonic()
        err_task = asyncio.create_task(self.proc.stderr.read())
        async for line in self.proc.stdout:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            kind, item = ev.get("type"), ev.get("item") or {}
            if kind == "turn.started":        # 它收下这句了（#1170）
                self.handed(t)
            if kind == "thread.started" and ev.get("thread_id"):
                self._got_thread(ev["thread_id"])
            elif kind in ("item.started", "item.completed"):
                self._step(item, kind == "item.completed")
            elif kind == "turn.completed":
                result, completed = t.text, True
            elif kind == "error":
                # 不一定是失败：网络断了 Codex 会自己重连（「Reconnecting... 2/5」），之后照样回答。先记下，最后没有回答才算出错
                last_error = ev.get("message") or last_error
                if "Reconnecting" in (ev.get("message") or "") and RECONNECT not in t.steps:
                    t.steps.append(RECONNECT)
            elif kind == "turn.failed":
                msg = (ev.get("error") or {}).get("message") if isinstance(ev.get("error"), dict) else ev.get("message")
                if not self.stopping:
                    error = _readable(msg or last_error) or "Codex 出错了"
                    self._fork_failed()
        await self.proc.wait()
        stderr = (await err_task).decode("utf-8", "replace")
        if not result and t.text and not error:
            result = t.text                   # 没等到 turn.completed 也有回答：照发
        if not result and not error and not self.stopping and last_error:
            error = last_error
        if self.proc.returncode not in (0, None) and not result and not error and not self.stopping:
            lines = [l for l in stderr.splitlines() if l.strip() and "failed to refresh available models" not in l]
            error = short(lines[-1] if lines else f"Codex 异常退出（{self.proc.returncode}）", 300)
        return result, error, completed

    async def _send_files(self, text):
        """回复里「[发送文件] 路径」那几行：把文件发出去，再从回复里去掉。"""
        root = os.path.realpath(self.b.path)
        for raw in SEND_RE.findall(text):
            path = os.path.realpath(os.path.join(self.b.path, os.path.expanduser(raw.strip("`'\""))))
            g = self._guest()
            if self.chat_type != "p2p" and not path.startswith(root + os.sep):
                await self._safe_text(f"群聊里只能发送项目目录里的文件：{os.path.basename(path)}")
            elif g and not share.may_send(g, path, self.b.path):
                await self._safe_text(f"只能发送你的文件夹里的文件：{os.path.basename(path)}")
            elif not os.path.isfile(path):
                await self._safe_text(f"文件不存在：{path}")
            else:
                try:
                    await self.b.channel.send_file(self.chat_id, path)
                except Exception as e:
                    await self._safe_text(f"{os.path.basename(path)} 没发出去：{e}")
        return SEND_RE.sub("", text).strip()
