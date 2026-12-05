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

from .codex import NOTE, CodexChat
from .progress import describe_tool, short
from . import devices, registry
from .session import SKILL_SHARE, Turn, _can_sync, _tools_ready, prompt_note, role_note

log = logging.getLogger("ccim.acp")

LINE_LIMIT = 64 * 1024 * 1024
ROOT = os.path.join(registry.HOME, "acp")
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
                stderr=asyncio.subprocess.DEVNULL, cwd=self.b.path, limit=LINE_LIMIT, start_new_session=True, env=run)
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
            text = prompt
            if fresh:
                note = role_note(self.b.entry)
                text = (prompt_note(NOTE, self.b.channel).rstrip("\n") + devices.perm_note() + (SKILL_SHARE if _can_sync(self) else "")
                        + "\n\n" + note.lstrip() + "\n\n" * bool(note) + prompt)
            r = await rpc.call("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": text}]})
            last = flush()
            result = last or t.text
            if r.get("stopReason") == "refusal" and not result:
                error = f"{name_of(base)} 拒绝了这个请求"
        except AcpError as e:
            if e.auth:
                mark_auth(base, False)
                error = f"{name_of(base)} 还没登录：在这台电脑的终端里运行 `{a.get('login')}` 登录后再试"
            elif not self.stopping:
                error = short(f"{name_of(base)} 出错了：{e}", 300)
        except asyncio.TimeoutError:
            error = f"{name_of(base)} 没有响应：可能是还没登录，在终端里运行 `{a.get('login')}` 看看"
        finally:
            ticker.cancel()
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
            result = await self._send_files(result)
        await self._finish(t, result, error, reply_to)
