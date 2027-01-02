"""平台重启不打断正在干活的对话（#1151）：Claude 进程由托管进程（keeper.py）持有，平台这一头在这里。

`Link` 是给 SDK 用的 Transport：新会话时起一个托管进程；平台重启后用 `found()` 找到还在的，重新连上，
把这一轮从头重放一遍，Chat 按原来的路子走一遍就还原出步骤、说过的话、没处理完的审批。设计见 docs/模块/会话.md。
"""
import asyncio, dataclasses, json, logging, os, secrets, sys, types, uuid

from claude_agent_sdk import CLIConnectionError, ProcessError, Transport

from . import registry

log = logging.getLogger("ccim.keep")

NOTE, CAUGHT = "ccim_note", "ccim_caught_up"  # 重放时夹在 Claude 的消息里：平台记的事、重放完了
REPLAY = "ccim-replay-"                       # 重放 MCP 握手用的请求编号，答了不用告诉 Claude
MAX_TRIES = 5                                 # 平台接手后很快就崩，连着这么多次：不再接
STEADY = 60                                   # 接手后好好跑了这么多秒，就不算「一接手就崩」
# 断开时没答完的工具调用：只读的重连后再跑一遍；其余的可能已经生效，不能重来，交给 Claude 自己看
SAFE = {"list_chats", "read_chat", "platform_agents", "search_chats", "open_chat", "review_material", "overview", "diary_read",
        "diary_search", "app_list", "app_query", "app_tools", "skill_list", "skill_read", "read_group_reply"}
LOST_CALL = ("ccim 刚重启过，这次调用没拿到结果：可能已经生效，也可能没有。先看看生效了没有"
             "（对话、文件、应用里有没有），确实没做成再重来。")


def enabled(agent_id):
    """这个 Agent 的对话要不要交给托管进程：ccim config --global keep_turns=all，或者 Agent 的编号、名字（逗号分开）。默认不开。"""
    want = {x.strip() for x in str(registry.global_config().get("keep_turns") or "").split(",") if x.strip()}
    if not want or "all" in want:
        return bool(want)
    if not agent_id:
        return False
    if agent_id in want:
        return True
    from . import agents
    return (agents.get(agent_id) or {}).get("name") in want


def _dir():
    d = os.path.join(registry.HOME, "run")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def found(home):
    """这个平台留下的托管进程，新的在前。进程已经不在的顺手清掉。"""
    out, d = [], _dir()
    for name in os.listdir(d):
        if not (name.startswith("keep-") and name.endswith(".json")):
            continue
        p = os.path.join(d, name)
        try:
            with open(p, encoding="utf-8") as f:
                card = json.load(f)
            os.kill(card["pid"], 0)
        except (ProcessLookupError, ValueError, KeyError, TypeError):
            for x in (p, p[:-5] + ".sock"):
                try:
                    os.remove(x)
                except OSError:
                    pass
            continue
        except OSError:
            continue
        if card.get("home") == home:
            out.append(card)
    return sorted(out, key=lambda c: c.get("at") or 0, reverse=True)


def command(opts):
    """SDK 自己启动 Claude Code 时用的命令和环境变量（SubprocessCLITransport.connect 里那一份）。"""
    from claude_agent_sdk import __version__
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    async def nothing():
        return
        yield
    if opts.can_use_tool:                     # 要批准的操作经标准输入输出来问，SDK 连接时也是这样补上的
        opts = dataclasses.replace(opts, permission_prompt_tool_name="stdio")
    t = SubprocessCLITransport(prompt=nothing(), options=opts)
    if t._cli_path is None:
        t._cli_path = t._find_cli()
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
    env.update({"CLAUDE_CODE_ENTRYPOINT": "sdk-py", "CLAUDE_CODE_SDK_READS_SESSION_STATE": "1", **opts.env,
                "CLAUDE_AGENT_SDK_VERSION": __version__, "PWD": str(opts.cwd)})
    if opts.enable_file_checkpointing:
        env["CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING"] = "true"
    return t._build_command(), env


async def fresh(opts, info):
    """新会话用的 Link。启动命令是照着 SDK 内部拼的，SDK 换了版本可能拼不出来：返回 None，照原来的方式直接启动。"""
    try:
        return Link(await asyncio.to_thread(command, opts), info)
    except Exception:
        log.warning("这个版本的 SDK 用不了托管进程，直接启动 Claude", exc_info=True)
        return None


async def _launch(start, info):
    """起一个托管进程，返回它的名片。"""
    from . import daemon, keeper
    cmd, env = start
    kid, key = uuid.uuid4().hex[:12], secrets.token_urlsafe(24)
    spec = {"id": kid, "dir": _dir(), "key": key, "cmd": cmd, "cwd": env["PWD"], "env": env, "info": info}
    argv = await asyncio.to_thread(daemon.detach, [sys.executable, "-I", os.path.abspath(keeper.__file__)])
    p = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.DEVNULL, cwd="/", start_new_session=True)
    try:
        p.stdin.write((json.dumps(spec) + "\n").encode())
        await p.stdin.drain()
        r = json.loads(await asyncio.wait_for(p.stdout.readline(), 20) or b"{}")
    except (OSError, ValueError, asyncio.TimeoutError) as e:
        r = {"error": str(e) or type(e).__name__}
    if not r.get("ok"):
        try:
            p.kill()
        except ProcessLookupError:
            pass
        raise CLIConnectionError(f"Failed to start Claude Code: {r.get('error') or '托管进程没起来'}")
    return {"id": kid, "key": key, "sock": os.path.join(_dir(), f"keep-{kid}.sock")}


class Link(Transport):
    """start：新起一个会话的（命令, 环境变量）；card：连上已有的（平台重启后）。"""

    def __init__(self, start=None, info=None, card=None):
        self.start, self.card = start, card
        self.kept = card is not None          # 接手来的
        self.info = dict(info or {})
        self.r = self.w = None
        self._process = None                  # 看命令进程在不在干活的那段按这个名字取（Chat._watch）
        self.backlog = []                     # 断开期间和这一轮之前存着的：[(第几行, 内容)]
        self.sent = 0                         # 到第几行为止以前的平台收到过
        self.begun = None                     # 还没做完的那一轮：开始时记的事
        self.snap = None                      # 这一轮开始前的快照
        self.seq = 0
        self.results = {}                     # 每个「一轮结束」的编号 → 第几行
        self.calls = {}                       # 正在答的、不能重来的工具调用：请求编号 → 工具名
        self.waits = {}
        self.first = asyncio.Queue()
        self.opened = asyncio.Event()         # Chat 准备好了，可以开始重放
        self.ready = self.frozen = self.closing = False
        self.init_id = None
        self.lock = asyncio.Lock()

    # ----- SDK 要的接口 -----

    async def connect(self):
        if self.ready:
            return
        if not self.card:
            self.card = await _launch(self.start, self.info)
        self.r, self.w = await asyncio.wait_for(asyncio.open_unix_connection(self.card["sock"], limit=1 << 28), 10)
        self._say("hello", key=self.card["key"])
        line = await asyncio.wait_for(self.r.readline(), 30)
        if not line:
            raise CLIConnectionError("托管进程没有回应")
        st = json.loads(line)
        self.info, self.sent = st["info"], st["sent"]
        self._process = types.SimpleNamespace(pid=st["pid"])
        for n in st["seqs"]:
            self.backlog.append((n, await asyncio.wait_for(self.r.readline(), 60)))
        self.seq = st["seq"]
        for _, x in self.backlog:
            if not x.startswith(b'{"ccim"'):
                continue
            m = json.loads(x)
            kind = m.get("kind")
            if kind == "begin":
                self.begun, self.snap = m, m.get("snap")
            elif kind == "snap":
                self.snap = m["snap"]
        self.ready = True

    def is_ready(self):
        return self.ready

    async def end_input(self):
        pass

    async def write(self, data):
        if self.frozen:                       # 平台要退出了：没答完的留给接手的平台答
            return
        if data.startswith('{"type": "control_re'):
            m = json.loads(data)
            if m["type"] == "control_request" and m["request"].get("subtype") == "initialize":
                if self.kept:                 # Claude 早就握过手了：用当时存下来的应答
                    await self.first.put({"type": "control_response", "response": dict(
                        self.info.get("init") or {"subtype": "success", "response": {}}, request_id=m["request_id"])})
                    return
                self.init_id = m["request_id"]
            elif m["type"] == "control_response":
                rid = m["response"].get("request_id")
                if str(rid).startswith(REPLAY):
                    self.waits[rid].set()
                    return
                await self._send(data)
                self.calls.pop(rid, None)
                return
        await self._send(data)

    async def _send(self, data):
        if not self.ready or self.closing:
            raise CLIConnectionError("和 Claude 的连接断了")
        async with self.lock:
            try:
                self.w.write(data.encode())
                await self.w.drain()
            except (ConnectionError, RuntimeError) as e:
                raise CLIConnectionError(f"和 Claude 的连接断了：{e}") from e

    def read_messages(self):
        return self._read()

    async def _read(self):
        if self.kept:
            yield await self.first.get()
            for i, req in enumerate(self.info.get("mcp") or []):   # 新平台的工具服务也要先握手，才肯接 Claude 的调用
                rid = f"{REPLAY}{i}"
                done = self.waits[rid] = asyncio.Event()
                yield {"type": "control_request", "request_id": rid, "request": req}
                try:
                    await asyncio.wait_for(done.wait(), 10)
                except asyncio.TimeoutError:
                    log.warning("工具服务握手没完成")
            await self.opened.wait()
        code = None
        for m, n in self._replay():
            if m.get("ccim") == "exit":
                code = m.get("code") or 0
                break
            async for x in self._take(m, n):
                yield x
        self.backlog = []
        if self.kept:
            yield {"type": "system", "subtype": CAUGHT}
        while code is None:
            try:
                line = await self.r.readline()
            except (ConnectionError, ValueError) as e:
                if self.frozen or self.closing:
                    return
                raise CLIConnectionError(f"读 Claude 的输出出错：{e}") from e
            if not line:
                if self.frozen or self.closing:
                    return
                raise CLIConnectionError("托管进程退出了")
            if line.startswith(b'{"ccim"'):
                m = json.loads(line)
                if m["ccim"] == "exit":
                    code = m.get("code") or 0
                elif m["ccim"] == "err":
                    log.debug("claude: %s", m.get("text"))
                continue
            self.seq += 1
            m = self._parse(line)
            if m:
                async for x in self._take(m, self.seq):
                    yield x
        if code and not self.closing:
            raise ProcessError(f"Command failed with exit code {code}", exit_code=code, stderr="Check stderr output for details")

    @staticmethod
    def _parse(line):
        if not line.lstrip().startswith(b"{"):    # 混进来的不是消息的行，SDK 也是跳过
            return None
        try:
            return json.loads(line)
        except ValueError:
            log.warning("Claude 的一行输出解析不了，跳过（%d 字节）", len(line))
            return None

    def _replay(self):
        """存着的输出里还用得上的：撤回了的请求去掉（答过的托管进程已经去掉了）。"""
        rows = [(m, n) for n, x in self.backlog for m in [self._parse(x)] if m]
        gone = {m.get("request_id") for m, _ in rows if m.get("type") == "control_cancel_request"}
        for m, n in rows:
            if not self.kept:
                yield m, n
            elif m.get("ccim") == "note":
                if m.get("kind") not in ("begin", "snap"):
                    yield {"type": "system", "subtype": NOTE, **{k: v for k, v in m.items() if k != "ccim"}}, n
            elif m.get("type") in ("control_response", "control_cancel_request"):
                continue
            elif m.get("type") == "control_request" and m.get("request_id") in gone:
                continue
            else:
                yield m, n

    async def _take(self, m, n):
        """一条要交给 SDK 的消息：顺手记下接手时要用的。"""
        kind = m.get("type")
        if kind == "result":
            self.results[m.get("uuid")] = self.results[None] = n
        elif kind == "control_response" and m.get("response", {}).get("request_id") == self.init_id and self.init_id:
            self.init_id = None
            if m["response"].get("subtype") == "success":
                self._say("info", info={"init": m["response"]})
        elif kind == "control_request" and (m.get("request") or {}).get("subtype") == "mcp_message":
            req = m["request"]
            msg = req.get("message") or {}
            if msg.get("method") in ("initialize", "notifications/initialized"):
                old = [x for x in self.info.get("mcp") or [] if x["server_name"] != req["server_name"]
                       or x["message"]["method"] != msg["method"] and msg["method"] != "initialize"]
                self.info["mcp"] = old + [req]
                self._say("info", info={"mcp": self.info["mcp"]})
            elif msg.get("method") == "tools/call" and (msg.get("params") or {}).get("name") not in SAFE:
                if self.backlog and self.kept and n <= self.sent:   # 以前的平台收到过、没答完：可能做了一半，不能重来
                    await self._send(json.dumps({"type": "control_response", "response": {
                        "subtype": "success", "request_id": m["request_id"], "response": {"mcp_response": {
                            "jsonrpc": "2.0", "id": msg.get("id"),
                            "result": {"content": [{"type": "text", "text": LOST_CALL}], "isError": True}}}}}) + "\n")
                    return
                self.calls[m["request_id"]] = msg["params"].get("name")
        elif kind == "control_cancel_request":
            self.calls.pop(m.get("request_id"), None)
        yield m

    async def close(self):
        """正常断开：让 Claude 退出。平台要退出时（frozen）只断开连接，Claude 接着干。"""
        if not self.w:
            return
        if not self.frozen and not self.closing:
            self.end()
            try:
                await asyncio.wait_for(self._eof(), 17)
            except (asyncio.TimeoutError, ConnectionError, ValueError):
                pass
        self.ready = False
        self.closing = True
        self.w.close()

    async def _eof(self):
        while await self.r.read(1 << 16):
            pass

    # ----- 给 Chat 用的 -----

    @property
    def queued(self):
        """排在后面、还没轮到的消息（Chat._note_queue 记的）。"""
        return self.info.get("queue") or []

    def _say(self, op, **kw):
        if self.w and not self.frozen and not self.closing:
            self.w.write((json.dumps({"ccim": op, **kw}, ensure_ascii=False) + "\n").encode())

    def note(self, kind, **kw):
        """记一件事，重放时按先后还原。"""
        self._say("note", kind=kind, **kw)

    def keep(self, **info):
        self.info.update(info)
        self._say("info", info=info)

    def keep_if_open(self, info):
        if self.ready and not self.frozen and not self.closing:
            self.keep(**info)

    def trim(self, uid, **info):
        """一轮收尾了（uid 是它那条「一轮结束」的编号）：之前的不用再留。"""
        n = self.results.get(uid, self.results.get(None))
        if n is None:
            return
        self.info.update(info)
        self._say("trim", seq=n, info=info)
        self.results = {k: v for k, v in self.results.items() if v > n}

    def end(self):
        """让 Claude 退出，不等。"""
        self._say("end")
        self.closing = True

    async def freeze(self):
        """平台要退出了：从现在起什么都不再说，Claude 接着干，等新的平台来接。"""
        self.frozen = True
        try:
            await asyncio.wait_for(self.w.drain(), 2)
        except (asyncio.TimeoutError, ConnectionError):
            pass


async def drop(card):
    """不要了的：连上去让它收掉。"""
    link = Link(card=card)
    try:
        await link.connect()
        await link.close()
    except Exception:
        log.warning("收掉托管进程出错", exc_info=True)
