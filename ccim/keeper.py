"""托管进程（#1151）：替平台启动、持有一个 Claude 进程，平台重启时它不受影响。

平台断开期间 Claude 的输出照常收着，平台重新连上后从这一轮的开头补发。一个会话一个托管进程，
所以改了这个文件不用管在跑的：新会话用新的，旧的做完手头的自己退出。

单独的脚本，用 `python -I 这个文件` 跑，不 import ccim 的任何东西，尽量少改。平台那一头在 keep.py。

启动：标准输入一行 JSON {id, dir, key, cmd, cwd, env, info, grace}；起来后标准输出回一行 {"ok": true} 或 {"error": …}。
之后只在 unix socket 上说话，每行一条：
- 平台 → 这里：第一行 {"ccim": "hello", "key"}；{"ccim": "note" | "info" | "trim" | "end"} 给这里的；其余原样写给 Claude
- 这里 → 平台：第一行 {"ccim": "state", …}，接着补发存着的，再往后是 Claude 的输出原样转发；{"ccim": "exit" | "err"} 是这里说的
"""
import asyncio, hmac, json, os, signal, sys, time

LIMIT = 1 << 28                               # 一行最长多少（Claude 读图片、大文件时一条消息有几十 MB）
SLIM = 20000                                  # 比这长的工具输出，存的时候去掉内容
GRACE = 300                                   # 平台断开这么久还没回来就收掉 Claude


class Keeper:
    def __init__(self, spec):
        self.spec = spec
        self.info = spec.get("info") or {}    # 平台存在这里的东西，重新连上时原样还给它
        self.grace = spec.get("grace") or GRACE
        self.buf = []                         # 还没收尾的这一轮：[(第几行, 内容)]
        self.seq = 0                          # Claude 一共输出了多少行
        self.streams = 0                      # buf 里有几条流式片段
        self.sent = 0                         # 到第几行为止交给过平台（平台没收到过的工具调用一定没执行过）
        self.conn = None                      # 连着的平台
        self.left = time.monotonic()          # 平台什么时候断开的
        self.proc = None
        self.code = None                      # Claude 退出了：退出码
        self.told = False                     # 已经告诉平台它退出了
        self.ending = None
        base = os.path.join(spec["dir"], "keep-" + spec["id"])
        self.sock, self.card = base + ".sock", base + ".json"

    # ----- Claude 这一头 -----

    async def start(self):
        s = self.spec
        self.proc = await asyncio.create_subprocess_exec(
            *s["cmd"], cwd=s.get("cwd"), env=s["env"], limit=LIMIT,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)

    async def pump(self):
        while line := await self.proc.stdout.readline():
            if not line.endswith(b"\n"):
                line += b"\n"
            self.seq += 1
            head = line[:60]
            if b'"control_response"' in head:     # 答平台的，只有当时在问的那个平台用得上
                await self.tell(line)
                continue
            if b'"stream_event"' in head:
                self.streams += 1
            elif self.streams and b'"assistant"' in head:    # 这段写完了：前面那些片段不用留，补发时用不上
                self.buf = [x for x in self.buf if b'"stream_event"' not in x[1][:60]]
                self.streams = 0
            self.buf.append((self.seq, self.slim(line)))
            if await self.tell(line):
                self.sent = self.seq
        self.code = await self.proc.wait()
        self.add({"ccim": "exit", "code": self.code})
        self.told = await self.tell(self.buf[-1][1])

    @staticmethod
    def slim(line):
        """存着的那份：大段的工具输出（读的文件、图片、命令输出）去掉内容，重放时只看哪一步有结果了。一轮做得再久也不会越占越多。"""
        if len(line) < SLIM or b'"tool_result"' not in line or b'"user"' not in line[:60]:
            return line
        try:
            m = json.loads(line)
            for b in m["message"]["content"]:
                if b.get("type") == "tool_result":
                    b["content"] = ""
            m.pop("tool_use_result", None)
            return json.dumps(m, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
        except (ValueError, KeyError, TypeError, AttributeError):
            return line

    async def errors(self):
        while line := await self.proc.stderr.readline():
            await self.tell(self.line({"ccim": "err", "text": line.decode(errors="replace").rstrip()[:2000]}))

    async def tell(self, line):
        w = self.conn
        if not w:
            return False
        try:
            w.write(line)
            await w.drain()
            return True
        except (ConnectionError, RuntimeError):
            self.drop(w)
            return False

    @staticmethod
    def line(d):
        return (json.dumps(d, ensure_ascii=False) + "\n").encode()

    def add(self, d):
        self.buf.append((self.seq, self.line(d)))

    def drop(self, w):
        if self.conn is w:
            self.conn, self.left = None, time.monotonic()
        try:
            w.close()
        except Exception:
            pass

    async def end(self):
        """让 Claude 正常退出：关掉标准输入，等它把记录写完；不退再停掉。"""
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        for how in (None, self.proc.terminate, self.proc.kill):
            if self.proc.returncode is not None:
                return
            try:
                if how:
                    how()
                await asyncio.wait_for(asyncio.shield(self.proc.wait()), 5)
            except (asyncio.TimeoutError, ProcessLookupError):
                pass

    def finish(self):
        if not self.ending:
            self.ending = asyncio.create_task(self.end())
        return self.ending

    # ----- 平台这一头 -----

    async def serve(self, r, w):
        try:
            hello = json.loads(await asyncio.wait_for(r.readline(), 10))
            if not hmac.compare_digest(str(hello.get("key")), self.spec["key"]):
                raise ValueError
        except (ValueError, AttributeError, asyncio.TimeoutError, ConnectionError):
            w.close()
            return
        old, self.conn = self.conn, w
        if old:
            old.close()
        w.write(self.line({"ccim": "state", "info": self.info, "pid": self.proc.pid, "seq": self.seq,
                           "seqs": [n for n, _ in self.buf], "sent": self.sent}))
        for _, line in self.buf:
            w.write(line)
        self.sent = self.seq
        if self.code is not None:
            self.told = True
        try:
            while line := await r.readline():
                if not line.endswith(b"\n"):      # 平台说到一半断了：半句话不能交给 Claude
                    break
                if line.startswith(b'{"ccim"'):
                    self.control(json.loads(line))
                    continue
                if b'"control_response"' in line[:60]:
                    self.answered(line)
                try:
                    self.proc.stdin.write(line)
                    await self.proc.stdin.drain()
                except (ConnectionError, RuntimeError):
                    pass                          # Claude 已经退出了，退出会另外告诉平台
        except (ConnectionError, ValueError):
            pass
        finally:
            self.drop(w)

    def answered(self, line):
        """平台答了 Claude 的一个请求：那个请求不用再留。"""
        try:
            rid = json.loads(line)["response"]["request_id"].encode()
        except (ValueError, KeyError, TypeError, AttributeError):
            return
        self.buf = [x for x in self.buf if b'"control_request"' not in x[1][:60] or rid not in x[1]]

    def control(self, m):
        op = m.get("ccim")
        if op == "note":                          # 平台记的事，按先后和 Claude 的输出排在一起
            self.add(m)
        elif op in ("info", "trim"):
            self.info.update(m.get("info") or {})
            if op == "trim":                      # 一轮收尾了：到这一行为止的不用留
                self.buf = [x for x in self.buf if x[0] > m["seq"]]
                self.streams = sum(b'"stream_event"' in x[1][:60] for x in self.buf)
        elif op == "end":
            self.finish()

    # ----- -----

    async def run(self):
        try:
            await self.start()
        except OSError as e:
            return {"error": str(e)}
        old = os.umask(0o177)
        try:
            server = await asyncio.start_unix_server(self.serve, path=self.sock, limit=LIMIT)
            with open(self.card, "w", encoding="utf-8") as f:
                json.dump({"id": self.spec["id"], "pid": os.getpid(), "sock": self.sock, "key": self.spec["key"],
                           "at": time.time(), **{k: self.info.get(k) for k in ("home", "chat")}}, f, ensure_ascii=False)
        except OSError as e:
            self.proc.kill()
            return {"error": str(e)}
        finally:
            os.umask(old)
        self.server = server
        return {"ok": True}

    async def watch(self):
        """等到没事可做：Claude 退出了而且平台知道了，或者平台一直没回来。"""
        loop = asyncio.get_running_loop()
        loop.add_signal_handler(signal.SIGTERM, self.finish)
        jobs = [asyncio.create_task(self.pump()), asyncio.create_task(self.errors())]
        while True:
            await asyncio.sleep(0.5)
            if self.ending and self.ending.done():
                for _ in range(20):           # 退出这件事还没说完：再等两秒（它起的命令可能还占着输出）
                    if self.told or not self.conn:
                        break
                    await asyncio.sleep(0.1)
                break
            if self.conn:
                continue
            if self.code is not None and self.told:
                break
            if time.monotonic() - self.left > self.grace:
                await self.finish()
                break
        for j in jobs:
            j.cancel()

    def clean(self):
        for p in (self.sock, self.card):
            try:
                os.remove(p)
            except OSError:
                pass


async def main():
    k = Keeper(json.loads(sys.stdin.buffer.readline()))
    r = await k.run()
    sys.stdout.write(json.dumps(r, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(null, fd)
    try:
        if r.get("ok"):
            await k.watch()
    finally:
        k.clean()


if __name__ == "__main__":
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    asyncio.run(main())
