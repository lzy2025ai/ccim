"""支持 Agent Client Protocol（ACP）的 Agent 当底座：Kimi Code、Antigravity、Hermes、Pi、OpenClaw（#703）。

一轮 = 起一次 Agent 的 ACP 进程（stdio 上逐行 JSON-RPC）：initialize → session/new（接着聊用 session/load 或
session/resume）→ session/prompt，期间收 session/update（回复的字、工具调用）和 session/request_permission（审批卡片），
这一轮结束就关掉进程。对话记录由 Agent 自己存，ccim 另记一份给网页看（和 dsh 一样）。

- ccim 的工具经 session/new 的 mcpServers 挂上（stdio，令牌写进 env）。Pi 的适配器收下了但不转给 pi，所以 Pi 上用不了。
- 登录只能在终端里做：没登录时 session/new 报 Authentication required，记下来，「设置 → 电脑」显示要登录。
- 中途补充：ACP 没有，排到这一轮之后。停止：发 session/cancel，等不到就关进程。
- 各家的不同写在 DIALECT 里（审批里命令放在哪、命令结果怎么包），没写的按协议默认处理。
"""
import asyncio, glob, itertools, json, logging, os, re, shutil, sys, time

from .codex import CodexChat
from .progress import describe_tool, short
from . import registry
from .session import Turn, _tools_ready

log = logging.getLogger("ccim.acp")

LINE_LIMIT = 64 * 1024 * 1024
ROOT = os.path.join(registry.HOME, "acp")
ERR_LINES = 5                                 # 进程提前退出时报错里附上它最后几行错误输出
START_WAIT = 90                               # 握手、建会话最多等这么久（有的 Agent 第一次启动要初始化）
STOP_WAIT = 15                                # 发了取消后等它收尾

# 底座名 → 启动命令、去终端登录的命令。mcp=False：传进去的 ccim 工具它不会用上
AGENTS = {
    "kimi": {"cmd": ["kimi", "acp"], "login": "kimi login"},
    "agy": {"cmd": ["agy", "acp"], "login": "agy"},
    "hermes": {"cmd": ["hermes", "acp"], "login": "hermes --setup"},
    "pi": {"cmd": ["pi-acp"], "login": "pi", "mcp": False},
    "openclaw": {"cmd": ["openclaw", "acp"], "login": "openclaw onboard"},
}


def is_acp(base):
    return base in AGENTS


def name_of(base):
    return registry.base_name(base)


# ----- 找命令、登录状态 -----

def _dirs():
    """后台进程的 PATH 可能很短：npm（nvm）、Homebrew、~/.local/bin 装的也找一遍，nvm 新版本在前。"""
    out = os.environ.get("PATH", "").split(os.pathsep)
    nvm = sorted(glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin")),
                 key=lambda p: [int(x) for x in re.findall(r"\d+", os.path.basename(os.path.dirname(p)))], reverse=True)
    out += nvm + [os.path.expanduser("~/.local/bin"), "/opt/homebrew/bin", "/usr/local/bin",
                  os.path.expanduser("~/.npm-global/bin"), os.path.expanduser("~/.bun/bin")]
    seen, res = set(), []
    for d in out:
        if d and d not in seen:
            seen.add(d)
            res.append(d)
    return res


def find(base):
    a = AGENTS.get(base)
    if not a:
        return None
    return shutil.which(a["cmd"][0], path=os.pathsep.join(_dirs()))


def _auth_file():
    return os.path.join(ROOT, "auth.json")


def _auth():
    try:
        with open(_auth_file(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def mark_auth(base, ok):
    """上一次用的时候登没登录：只有真跑过才知道（登录状态各家存法不同，不去读它们的文件）。"""
    d = _auth()
    if d.get(base) == ok:
        return
    d[base] = ok
    os.makedirs(ROOT, exist_ok=True)
    tmp = f"{_auth_file()}.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f)
    os.replace(tmp, _auth_file())


def status(base):
    """installed：装了；login：上次用时没登录为 False，没试过或登录了为 True。"""
    return {"installed": bool(find(base)), "login": _auth().get(base) is not False}


# ----- 各家的不同 -----

_KIMI_ACTION = re.compile(r"^Requesting approval to (.+)$", re.S)
_KIMI_FAIL = re.compile(r"^(?:([\s\S]*)\n)?Command failed with exit code: (-?\d+)\.$")


def _texts(content):
    """tool_call 的 content 里的文字。"""
    out = []
    for b in content or []:
        c = b.get("content") if isinstance(b, dict) else None
        if isinstance(c, dict) and c.get("type") == "text" and c.get("text"):
            out.append(c["text"])
    return out


def _kimi_request(tool):
    """Kimi 的审批标题只有工具名，要做的事写在 content 里的一行 Requesting approval to …。"""
    for s in _texts(tool.get("content")):
        m = _KIMI_ACTION.match(s.strip())
        if m:
            return m.group(1).strip()
    return None


DIALECT = {"kimi": {"request": _kimi_request}}


def request_of(base, tool):
    """审批卡片上要做的事：(名字, 输入)，交给 progress.describe_request 写成卡片。"""
    tool = tool or {}
    raw = tool.get("rawInput") if isinstance(tool.get("rawInput"), dict) else {}
    cmd = raw.get("command") or raw.get("cmd")
    if isinstance(cmd, list):
        cmd = " ".join(map(str, cmd))
    if cmd:
        return "Bash", {"command": cmd, "description": tool.get("title") or ""}
    path = raw.get("path") or raw.get("file_path") or raw.get("abs_path")
    if tool.get("kind") in ("edit", "delete", "move") and path:
        return "Write", {"file_path": path}
    extra = (DIALECT.get(base) or {}).get("request")
    what = (extra and extra(tool)) or tool.get("title") or "一个操作"
    return what, raw or {}


_PREFIX = re.compile(r"^[A-Za-z_]+:\s*")
_MCP = re.compile(r"^mcp_+ccim_+(\w+)")


def step_of(tool):
    """工作中卡片上的一行。标题常带「工具名: 」前缀（如 terminal: ls），去掉后按种类写。"""
    title = (tool.get("title") or "").strip()
    raw = tool.get("rawInput") if isinstance(tool.get("rawInput"), dict) else {}
    m = _MCP.match(title)
    if m:
        return describe_tool("mcp__ccim__" + m.group(1), raw).strip()
    cmd = raw.get("command") or raw.get("cmd")
    if isinstance(cmd, list):
        cmd = " ".join(map(str, cmd))
    kind = tool.get("kind")
    bare = _PREFIX.sub("", title) if kind else title
    path = raw.get("path") or raw.get("file_path") or raw.get("abs_path")
    if kind in ("read", "edit", "delete") and isinstance(path, str):
        bare = path
    if kind == "execute" or cmd:
        return "运行：" + short(cmd or bare, 80) if (cmd or bare) else "运行命令"
    if kind in LABEL:
        return LABEL[kind] + ("：" + short(bare, 60) if bare else "")
    return short(title, 80) if title else None


LABEL = {"read": "读取", "edit": "修改", "delete": "删除", "move": "移动", "search": "搜索", "fetch": "访问", "think": "思考"}


# ----- 和 Agent 说话 -----

class Rpc:
    """一条 stdio 上的 JSON-RPC：发请求等回答，收通知和 Agent 发来的请求。"""

    def __init__(self, proc, on_update, on_request):
        self.proc, self.on_update, self.on_request = proc, on_update, on_request
        self.ids = itertools.count(1)
        self.waiting = {}
        self.reader = asyncio.create_task(self._read())

    def _write(self, msg):
        if self.proc.stdin.is_closing():
            return
        self.proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))

    async def call(self, method, params, timeout=None):
        i = next(self.ids)
        fut = asyncio.get_running_loop().create_future()
        self.waiting[i] = fut
        self._write({"jsonrpc": "2.0", "id": i, "method": method, "params": params})
        await self.proc.stdin.drain()
        try:
            msg = await (asyncio.wait_for(fut, timeout) if timeout else fut)
        finally:
            self.waiting.pop(i, None)
        if "error" in msg:
            raise AcpError(msg["error"])
        return msg.get("result") or {}

    async def notify(self, method, params):
        self._write({"jsonrpc": "2.0", "method": method, "params": params})
        try:
            await self.proc.stdin.drain()
        except (ConnectionError, OSError):
            pass

    async def _answer(self, msg):
        try:
            result = await self.on_request(msg.get("method"), msg.get("params") or {})
            reply = {"jsonrpc": "2.0", "id": msg["id"], "result": result}
        except Exception as e:
            reply = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": str(e) or "not supported"}}
        self._write(reply)
        try:
            await self.proc.stdin.drain()
        except (ConnectionError, OSError):
            pass

    async def _read(self):
        try:
            async for line in self.proc.stdout:
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "method" not in msg:
                    fut = self.waiting.get(msg.get("id"))
                    if fut and not fut.done():
                        fut.set_result(msg)
                elif "id" in msg:
                    asyncio.create_task(self._answer(msg))
                elif msg["method"] == "session/update":
                    try:
                        self.on_update((msg.get("params") or {}).get("update") or {})
                    except Exception:
                        log.warning("处理 session/update 出错", exc_info=True)
        finally:
            for fut in self.waiting.values():
                if not fut.done():
                    fut.set_result({"error": {"code": -1, "message": "closed"}})


class AcpError(Exception):
    def __init__(self, err):
        err = err if isinstance(err, dict) else {"message": str(err)}
        self.code, self.data = err.get("code"), err.get("data")
        super().__init__(err.get("message") or "出错了")

    @property
    def auth(self):
        return "auth" in str(self).lower() or self.code == -32000 and "login" in json.dumps(self.data or "").lower()


def mcp_servers(env):
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mcpstdio.py")
    return [{"name": "ccim", "command": sys.executable, "args": ["-I", script],
             "env": [{"name": k, "value": env[k]} for k in ("CCIM_TOKEN", "CCIM_TOOLS")]}]


def record(session_id, rows):
    """这一轮记进 ccim 自己的记录（history.acp 读）。"""
    d = os.path.join(ROOT, "history")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, safe_id(session_id) + ".jsonl"), "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def safe_id(session_id):
    return re.sub(r"[^A-Za-z0-9._-]", "_", session_id or "")[:200]


class AcpChat(CodexChat):
    SID_KEY = "acp_session_id"
    plain_error = True

    def __init__(self, bridge, chat_id, chat_type, fork_from=None):
        self.agent = bridge.entry.get("agent")
        self.SID_KEY = registry.sid_key(self.agent)
        super().__init__(bridge, chat_id, chat_type, fork_from)
        self.rpc = None

    def effective(self):
        return "默认", "默认", False, False

    async def _interrupt(self):
        if not self.turn:
            return False
        self.stopping = True
        if self.rpc and self.session_id:
            await self.rpc.notify("session/cancel", {"sessionId": self.session_id})
        asyncio.create_task(self._kill_later())
        return True

    async def _kill_later(self):
        await asyncio.sleep(STOP_WAIT)
        p = self.proc
        if p and p.returncode is None and self.stopping:
            try:
                p.kill()
            except ProcessLookupError:
                pass

    async def _permission(self, base, params):
        """审批：卡片上允许就选 Agent 给的「允许一次」，拒绝选「拒绝一次」。"""
        opts = params.get("options") or []
        if self.stopping:
            return {"outcome": {"outcome": "cancelled"}}
        name, inp = request_of(base, params.get("toolCall") or {})
        r = await self.b.approvals.ask(self.chat_id, name, inp, None)
        ok = type(r).__name__ == "PermissionResultAllow"
        if not ok and self.stopping:
            return {"outcome": {"outcome": "cancelled"}}
        want = ("allow_once", "allow_always") if ok else ("reject_once", "reject_always")
        pick = next((o for k in want for o in opts if o.get("kind") == k), None)
        if not pick:
            return {"outcome": {"outcome": "cancelled"}}
        return {"outcome": {"outcome": "selected", "optionId": pick.get("optionId")}}

    async def _turn_inner(self, prompt, reply_to):
        t = self.turn = Turn()
        ticker = asyncio.create_task(self._tick(t, reply_to))
        base = self.agent
        a = AGENTS.get(base) or {}
        result, error, asked = None, None, time.time()
        buf = []                              # 正在写的这一段
        loading = [False]                     # session/load 会把以前的对话重放一遍，这段不算

        def flush():
            s = "".join(buf).strip()
            buf.clear()
            if s:
                t.say(s)
            return s

        def on_update(u):
            if loading[0]:
                return
            kind = u.get("sessionUpdate")
            t.last = time.monotonic()
            if kind in ("user_message_chunk", "agent_thought_chunk", "agent_message_chunk", "tool_call", "tool_call_update", "plan"):
                t.unsure = False
            if kind == "agent_message_chunk":
                c = u.get("content") or {}
                if c.get("type") == "text":
                    buf.append(c.get("text") or "")
                    t.live = "".join(buf)
            elif kind == "tool_call":
                flush()
                d = step_of(u)
                if d:
                    t.steps.append(d)
                    if u.get("toolCallId") and u.get("status") in (None, "pending", "in_progress"):
                        t.flight[u["toolCallId"]] = (d, time.monotonic())
            elif kind == "tool_call_update":
                if u.get("status") in ("completed", "failed"):
                    t.flight.pop(u.get("toolCallId"), None)

        async def on_request(method, params):
            if method == "session/request_permission":
                return await self._permission(base, params)
            raise RuntimeError("not supported")
        web = getattr(self.b.channel, "live", False)
        errs, errtask = [], None              # Agent 进程的错误输出，留最后几行：进程提前退出时拿来说明原因（#764）

        async def read_errs(stream):
            async for line in stream:
                s = _ANSI.sub("", line.decode("utf-8", "replace")).strip()
                if s:
                    errs.append(short(s, 300))
                    del errs[:-ERR_LINES]

        try:
            exe = find(base)
            if not exe:
                raise RuntimeError(f"这台电脑上还没装 {name_of(base)}")
            if self._guest():
                raise RuntimeError("这台电脑现在只能用 Claude Code，去 Agent 设置里把底座换成 Claude Code")
            await _tools_ready()
            env = self.ccim_env()
            run = {**os.environ, **env, "PATH": os.path.dirname(exe) + os.pathsep + env["PATH"] + os.pathsep
                   + os.pathsep.join(_dirs())}
            self.proc = await asyncio.create_subprocess_exec(
                exe, *a["cmd"][1:], stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, cwd=self.b.path, limit=LINE_LIMIT, start_new_session=True, env=run)
            errtask = asyncio.create_task(read_errs(self.proc.stderr))
            self.rpc = rpc = Rpc(self.proc, on_update, on_request)
            init = await rpc.call("initialize", {
                "protocolVersion": 1, "clientInfo": {"name": "ccim", "version": "1"},
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}}, START_WAIT)
            t.ready = time.monotonic()
            caps = init.get("agentCapabilities") or {}
            more = caps.get("sessionCapabilities") or {}
            servers = mcp_servers(env) if a.get("mcp", True) else []
            where = {"cwd": self.b.path, "mcpServers": servers}
            sid, fresh = self.session_id, True
            try:
                if sid and caps.get("loadSession"):
                    loading[0] = True
                    await rpc.call("session/load", {"sessionId": sid, **where}, START_WAIT)
                    fresh = False
                elif sid and "resume" in more:
                    await rpc.call("session/resume", {"sessionId": sid, **where}, START_WAIT)
                    fresh = False
            except AcpError as e:
                if e.auth:
                    raise
                log.info("%s 接不上原来的会话 %s：%s，开新的", base, sid, e)
            finally:
                loading[0] = False
            if fresh:
                r = await rpc.call("session/new", where, START_WAIT)
                sid = r.get("sessionId")
                if sid and sid != self.session_id:
                    self.session_id = sid
                    self.fork_from = None
                    self.b.save(self.chat_id, fork_from=None, **{self.SID_KEY: sid})
            mark_auth(base, True)
            text = self._opening(await self._to_model(prompt), fresh)   # 中英翻译（#966）只译用户的话
            r = {}
            if not self.stopping:             # 要等它做完才有回执：写过去了就算交过去了，有了第一个动静才确定它收下了（#1170）
                ask = asyncio.ensure_future(rpc.call("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": text}]}))
                try:
                    await asyncio.sleep(0)
                    self.handed(t, unsure=True)
                    r = await ask
                finally:
                    ask.cancel()
            last = flush()
            raw = agent_error(last)
            if raw:                           # Agent 把自己的报错当回复发了（agy）：标明是它报的
                error = format_agent_error(base, raw, web)
            else:
                result = last or t.text
            if r.get("stopReason") == "refusal" and not result:
                error = f"{name_of(base)} 拒绝了这个请求"
        except AcpError as e:
            if e.auth:
                mark_auth(base, False)
                error = login_hint(base, web)
            elif not self.stopping:
                raw = str(e)
                if e.code == -1 and raw == "closed":   # 进程自己退出了：说明用它最后的错误输出
                    if errtask:
                        await asyncio.wait({errtask}, timeout=2)
                    raw = "\n".join(errs) or "进程意外退出了"
                error = format_agent_error(base, raw, web)
        except asyncio.TimeoutError:
            error = f"出错了：{name_of(base)} 没有响应，可能是还没登录。" + (
                f"[登录 {name_of(base)}](#/login/{base})" if can_login(base) and web else f"在终端里运行 `{a.get('login')}` 看看。")
        except RuntimeError as e:             # 没装、访客不能用这些 ccim 自己的问题
            error = f"出错了：{e}"
        finally:
            ticker.cancel()
            if errtask:
                errtask.cancel()
            p, self.proc, self.rpc = self.proc, None, None
            if p and p.returncode is None:
                try:
                    p.terminate()
                    await asyncio.wait_for(p.wait(), 5)
                except (ProcessLookupError, asyncio.TimeoutError):
                    try:
                        p.kill()
                    except ProcessLookupError:
                        pass
        if not result and t.text and not error:
            result = t.text
        if self.session_id and (result or t.text):
            try:
                record(self.session_id, [{"type": "user", "text": prompt, "files": [], "at": asked},
                                         {"type": "answer", "text": result or t.text, "steps": list(t.steps), "state": "done", "at": time.time()}])
            except OSError as e:
                log.warning("记录没写上：%s", e)
        if result:
            self._opened()
            result = await self._send_files(result)
        await self._finish(t, result, error, reply_to)


# ----- 在网页上登录（#703）：替用户在后台跑登录命令，把登录链接、确认码交给网页，授权码从网页贴回来 -----
# paste：登录页给的是授权码，要贴回给命令；否则是设备码，在登录页确认后命令自己结束。没写在这里的只能去终端登录。
# Claude Code、Codex 也走这一套（#734）。Codex 的设备码登录一启动就清掉原来的登录，所以只在登录已经失效时给入口。
LOGIN = {"agy": {"args": ["acp", "--login"], "paste": True},
         "kimi": {"args": ["login"], "paste": False},
         "claude": {"args": ["auth", "login"], "paste": True},
         "codex": {"args": ["login", "--device-auth"], "paste": False}}
LOGIN_WAIT = 30 * 60
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\r")
_URL = re.compile(r"https://[^\s\"'<>]+")
_CODE = re.compile(r"(?:enter code|user code|code)[^\n]{0,40}?[:：\n]\s*([A-Z0-9]{3,}(?:-[A-Z0-9]{3,})+)", re.I)   # Codex 把码另起一行
_OK = re.compile(r"logged in|login successful|successfully|authenticated|signed in", re.I)
_BACK = re.compile(r"redirect_uri=http(?:%3A|:)(?:%2F|/){2}(?:localhost|127\.0\.0\.1)", re.I)   # 授权后回到登录命令自己
CAN_OPEN = sys.platform == "darwin"
_logins = {}


def login_exe(base):
    """跑登录命令用的程序：ACP 底座按 AGENTS 找；Claude Code、Codex 用 ccim 平时启动它们的那个。"""
    if base == "claude":
        from .bases import _claude_cli
        return _claude_cli()
    if base == "codex":
        from .codex import find_codex
        return find_codex()
    return find(base)


def _status_login(base, exe):
    """Claude Code、Codex 自己说登录了没有（claude auth status / codex login status）。"""
    import subprocess
    args = ["auth", "status"] if base == "claude" else ["login", "status"]
    try:
        r = subprocess.run([exe] + args, capture_output=True, text=True, timeout=20, cwd=os.path.expanduser("~"))
    except (OSError, subprocess.SubprocessError):
        return None
    out = (r.stdout or "") + (r.stderr or "")
    if base == "claude":
        try:
            return bool(json.loads(r.stdout).get("loggedIn"))
        except (ValueError, AttributeError):
            return None
    return r.returncode == 0 and "not logged in" not in out.lower()


def verify(base, wait=40):
    """真的登录了没有：起一次 ACP，建个会话看报不报要登录。True / False，判断不了是 None。"""
    import subprocess
    exe = login_exe(base)
    if base in ("claude", "codex"):
        return _status_login(base, exe) if exe else None
    if not exe:
        return None
    env = {**os.environ, "PATH": os.pathsep.join([os.path.dirname(exe)] + _dirs())}
    try:
        p = subprocess.Popen([exe] + AGENTS[base]["cmd"][1:], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, cwd=os.path.expanduser("~"), env=env, text=True)
    except OSError:
        return None
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1, "clientCapabilities": {}}},
            {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": os.path.expanduser("~"), "mcpServers": []}}]
    end, got = time.time() + wait, None
    try:
        for m in msgs:
            p.stdin.write(json.dumps(m) + "\n")
            p.stdin.flush()
            while time.time() < end:
                line = p.stdout.readline()
                if not line:
                    return None
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("id") == m["id"]:
                    got = r
                    break
            else:
                return None
            if "error" in got:
                return False if AcpError(got["error"]).auth else None
        return True
    except (OSError, ValueError):
        return None
    finally:
        p.kill()


_WARN = re.compile(r"^\s*\u26a0\ufe0f?\s*")
# Agent 报错里常见的几种，配一句中文说明；relogin：换个账号登录可能就好
# 连不上本机的后台服务：OpenClaw 是它的网关，网页上能直接启动（#764）
DOWN = re.compile(r"ECONNREFUSED (?:127\.0\.0\.1|localhost|::1)", re.I)
KNOWN = [(re.compile(r"valid license|#3501", re.I), "这个账号没有 {n} 的使用资格，换个有资格的账号登录试试。", True),
         (re.compile(r"API key not valid|API_KEY_[A-Z_]+|invalid api key", re.I), "{n} 用的 API Key 无效。", True),
         (re.compile(r"UNAUTHENTICATED|unauthorized|\b401\b", re.I), "{n} 的登录失效了，重新登录一次。", True),
         (re.compile(r"RESOURCE_EXHAUSTED|rate limit|quota|\b429\b", re.I), "{n} 的额度或频率用到上限了，过一会儿再试。", False),
         (re.compile(r"PERMISSION_DENIED|\b403\b", re.I), "{n} 拒绝了这个账号的请求。", True),
         (re.compile(r"UNAVAILABLE|\b50[0234]\b|overloaded|INTERNAL", re.I), "{n} 的服务暂时出了问题，过一会儿再试。", False)]


def agent_error(text):
    """这一轮的回答其实是 Agent 自己的报错：只有一段、以 ⚠ 开头（agy 把接口错误这样当回复发出来）。返回去掉 ⚠ 的原文。"""
    t = (text or "").strip()
    if not t or len(t) > 4000 or not _WARN.match(t) or re.search(r"\n[ \t]*\n", t):
        return None
    return _WARN.sub("", t)


def format_agent_error(base, raw, web):
    """Agent 报的错：标明是谁报的，认得的配一句中文，原文照附。"""
    n = name_of(base)
    raw = short(raw.strip(), 600)
    if DOWN.search(raw):
        line = f"**{n} 报错**：" + (f"{n} 的网关没在运行，" + ("[启动网关](#/start/openclaw)，" if web else "在终端里运行 `openclaw gateway start`，")
                                     if base == "openclaw" else f"{n} 连不上它在这台电脑上的后台服务，先把它启动起来，") + "然后再发一次。"
        return f"{line}\n\n原文：{raw}"
    for pat, hint, relogin in KNOWN:
        if pat.search(raw):
            line = f"**{n} 报错**：" + hint.format(n=n)
            if relogin and can_login(base) and web:
                line += f"[重新登录](#/login/{base})"
            return f"{line}\n\n原文：{raw}"
    return f"**{n} 报错**：{raw}"


def can_login(base):
    return base in LOGIN


# Claude Code、Codex 登录失效时报的几种原话（#734）
AUTH_FAIL = {
    "claude": re.compile(r"OAuth (?:session|token)[^\n]{0,40}(?:expired|revoked)|Failed to authenticate|Please run /login"
                         r"|Invalid API key|authentication_error|Not logged in", re.I),
    "codex": re.compile(r"401 Unauthorized|Not logged in|sign in again|log ?in again|refresh token (?:was|has been) already used"
                        r"|token_expired|invalid_grant", re.I),
}


def auth_failed(base, raw):
    pat = AUTH_FAIL.get(base)
    return bool(pat and raw and pat.search(raw))


def relogin_text(base, web):
    """登录失效时对话里的那句话：网页上带「重新登录」，登录好了在登录框里点「重试」接着做。"""
    mark_auth(base, False)
    n = name_of(base)
    if web:
        return f"{n} 的登录过期了，[重新登录](#/login/{base})后再试一次。"
    cmd = {"claude": "claude auth login", "codex": "codex login"}.get(base) or (AGENTS.get(base) or {}).get("login", "")
    return f"{n} 的登录过期了：在网页上打开这个对话点「重新登录」，或在这台电脑的终端里运行 `{cmd}`，登录好了再发一次。"


def login_hint(base, web):
    """没登录时对话里的那句话：网页上能直接登录的给个链接，点了弹登录框（web.html 认 #/login/底座）。"""
    a, n = AGENTS.get(base) or {}, name_of(base)
    if can_login(base) and web:
        return f"{n} 还没登录。[登录 {n}](#/login/{base})，登录好了再发一次。"
    if can_login(base):
        return f"{n} 还没登录：在网页上打开这个对话点「登录」，或在这台电脑的终端里运行 `{a.get('login')}`，登录好了再发一次。"
    return f"{n} 还没登录：在这台电脑的终端里运行 `{a.get('login')}` 登录，登录好了再发一次。"


def _url_saver():
    """给登录命令当浏览器用的小脚本：不打开，只把链接记下来，用户选了在这台电脑上打开时再用。"""
    p = os.path.join(ROOT, "save-url.sh")
    os.makedirs(ROOT, exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write('#!/bin/sh\numask 077\n[ -n "$CCIM_LOGIN_URL" ] && printf "%s\\n" "$1" > "$CCIM_LOGIN_URL"\nexit 0\n')
    os.chmod(p, 0o700)
    return p


def _open_url(url):
    import subprocess
    return subprocess.run(["open", url], capture_output=True, timeout=15).returncode


class LoginJob:
    def __init__(self, base):
        import secrets
        self.id, self.base = secrets.token_hex(8), base
        self.out, self.url, self.code = "", None, None
        self.state, self.error = "starting", None   # starting → waiting（给了链接）→ checking（贴了码）→ done / failed
        self.started, self.pid, self.fd, self.lock = time.time(), None, None, __import__("threading").Lock()
        self.auto = os.path.join(ROOT, f"login-{self.id}.url")   # 登录命令想在这台电脑上打开的链接
        self.opened = None                    # 在这台电脑上打开过：auto 授权后自动完成；paste 还要贴授权码

    def start(self):
        import pty, subprocess, threading
        exe = login_exe(self.base)
        if not exe:
            raise RuntimeError(f"这台电脑上还没装 {name_of(self.base)}")
        env = {**os.environ, "PATH": os.pathsep.join([os.path.dirname(exe)] + _dirs()),
               "BROWSER": _url_saver(), "CCIM_LOGIN_URL": self.auto,   # 不在这台电脑上自动开浏览器：用户可能在手机上
               "TERM": "dumb", "NO_COLOR": "1"}
        master, slave = pty.openpty()         # 不用 pty.fork：后台是多线程的，fork 之后子进程可能卡死
        try:
            self.proc = subprocess.Popen([exe] + LOGIN[self.base]["args"], stdin=slave, stdout=slave, stderr=slave,
                                         cwd=os.path.expanduser("~"), env=env, start_new_session=True)
        finally:
            os.close(slave)
        self.pid, self.fd = self.proc.pid, master
        threading.Thread(target=self._read, daemon=True).start()
        return self

    def _read(self):
        while True:
            try:
                chunk = os.read(self.fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            with self.lock:
                self.out = (self.out + _ANSI.sub("", chunk.decode("utf-8", "replace")))[-20000:]
                if not self.url and (m := _URL.search(self.out)):
                    self.url = m.group(0).rstrip(".,)")
                    if self.state == "starting":
                        self.state = "waiting"
                if not self.code and (m := _CODE.search(self.out)):
                    self.code = m.group(1)
                if self.state == "checking" and _OK.search(self.out.split(self._mark, 1)[-1] if getattr(self, "_mark", None) else ""):
                    self._finish(True)
        try:
            rc = self.proc.wait(timeout=10)
        except Exception:
            rc = None
        with self.lock:
            if self.state not in ("done", "failed"):
                self._finish(rc == 0, None if rc == 0 else self._last_line())
        try:
            os.close(self.fd)
        except OSError:
            pass

    def _last_line(self):
        lines = [l.strip() for l in self.out.splitlines() if l.strip()]
        return short(lines[-1], 200) if lines else "登录没有完成"

    def _finish(self, ok, error=None):
        self.state = "done" if ok else "failed"
        self.error = None if ok else (error or "登录没有完成")
        self._forget()
        if ok:
            mark_auth(self.base, True)
            self.kill()

    def _forget(self):
        try:
            os.unlink(self.auto)
        except OSError:
            pass

    def submit(self, code):
        code = (code or "").strip()
        if not code:
            raise ValueError("先把授权码贴进来")
        if not LOGIN[self.base]["paste"] or self.state != "waiting":
            raise ValueError("现在不需要授权码")
        with self.lock:
            self._mark = f"\x00{len(self.out)}"
            self.out += self._mark
            self.state = "checking"
        os.write(self.fd, (code.replace("\n", "") + "\n").encode("utf-8"))
        import threading
        threading.Thread(target=self._confirm, daemon=True).start()

    def _confirm(self):
        """贴了授权码之后：命令没退出、也没打出登录成功的话，隔一会儿直接试一次看登录上了没有。"""
        for wait in (6, 10, 15, 20):
            time.sleep(wait)
            if self.state != "checking":
                return
            ok = verify(self.base)
            with self.lock:
                if self.state != "checking":
                    return
                if ok:
                    self._finish(True)
                    return
        with self.lock:
            if self.state == "checking":
                self.kill()
                self._finish(False, "授权码不对或已过期，重新登录一次")

    def open_here(self):
        """在这台电脑的浏览器里打开登录页。Claude Code 给浏览器的链接授权后会回到登录命令，不用贴授权码（#734）。"""
        if self.state != "waiting" or not self.url:
            raise ValueError("这次登录已经结束了，重新登录一次")
        if not CAN_OPEN:
            raise ValueError("这台电脑上打不开浏览器")
        try:
            with open(self.auto, encoding="utf-8") as f:
                url = f.read().strip()
        except OSError:
            url = ""
        if not _URL.fullmatch(url):
            url = self.url
        if _open_url(url):
            raise RuntimeError("没能打开浏览器")
        self.opened = "auto" if not LOGIN[self.base]["paste"] or _BACK.search(url) else "paste"

    def kill(self):
        self._forget()
        if self.pid:
            try:
                os.kill(self.pid, 9)
            except (ProcessLookupError, PermissionError):
                pass

    def view(self):
        if self.state in ("starting", "waiting", "checking") and time.time() - self.started > LOGIN_WAIT:
            self.kill()
            self.state, self.error = "failed", "等太久了，重新登录一次"
        return {"id": self.id, "base": self.base, "name": name_of(self.base), "state": self.state, "url": self.url,
                "code": self.code, "paste": LOGIN[self.base]["paste"], "error": self.error,
                "can_open": CAN_OPEN, "opened": self.opened}


def login_start(base):
    if not can_login(base):
        raise ValueError(f"{name_of(base)} 只能在终端里登录：运行 `{AGENTS.get(base, {}).get('login', base)}`")
    for j in list(_logins.values()):          # 同一家只留一个：旧的收掉
        if j.base == base or time.time() - j.started > LOGIN_WAIT:
            j.kill()
            _logins.pop(j.id, None)
    j = LoginJob(base).start()
    _logins[j.id] = j
    for _ in range(50):                       # 等它把链接打出来（一般一两秒）
        if j.state != "starting":
            break
        time.sleep(0.2)
    return j.view()


def login_view(jid):
    j = _logins.get(jid or "")
    if not j:
        raise ValueError("找不到这次登录，重新开始一次")
    return j.view()


def login_code(jid, code):
    j = _logins.get(jid or "")
    if not j:
        raise ValueError("找不到这次登录，重新开始一次")
    j.submit(code)
    return j.view()


def login_open(jid):
    j = _logins.get(jid or "")
    if not j:
        raise ValueError("找不到这次登录，重新开始一次")
    j.open_here()
    return j.view()


def login_cancel(jid):
    j = _logins.pop(jid or "", None)
    if j and j.state not in ("done",):
        j.kill()
    return {}
