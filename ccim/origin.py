"""本机接口的请求是谁发的（#714）：找出连过来的那个进程，看它是不是 Agent 运行的命令。

Agent 的进程（Claude Code、Codex、ACP 底座）启动时都带 ccim 给的环境变量（session.ccim_env），
它跑的命令都是它的子孙进程。顺着连过来的进程往上找，路上有带这些变量的就算 Agent 发的。
找不到连过来的进程（工具不在、出错）时不拦，只记日志。
"""
import logging
import os
import subprocess
import sys

log = logging.getLogger("ccim")

MARKS = ("CCIM_TOKEN=", "CCIM_CHAT=")         # session.ccim_env 给 Agent 进程的
MAX_DEPTH = 64


def peer_pid(client, server_port):
    """连到本机 server_port、从 client=(地址, 端口) 来的那个进程号。查不到返回 None。"""
    host, port = client[0], client[1]
    if sys.platform.startswith("linux"):
        return _peer_pid_proc(port, server_port)
    try:
        r = subprocess.run(["lsof", "-nP", f"-iTCP@{host}:{port}", "-sTCP:ESTABLISHED", "-Fpn"],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        log.warning("查不到连过来的进程", exc_info=True)
        return None
    pid, me = None, os.getpid()
    for line in r.stdout.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n") and pid and pid != me and line[1:].endswith(f":{port}->{host}:{server_port}"):
            return pid
    return None


def _peer_pid_proc(port, server_port):
    inode = None
    for name in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(name) as f:
                rows = f.read().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            c = row.split()
            if len(c) > 9 and int(c[1].rsplit(":", 1)[1], 16) == port and int(c[2].rsplit(":", 1)[1], 16) == server_port:
                inode = c[9]
                break
        if inode:
            break
    if not inode:
        return None
    want = f"socket:[{inode}]"
    for d in os.listdir("/proc"):
        if not d.isdigit() or int(d) == os.getpid():
            continue
        try:
            for fd in os.listdir(f"/proc/{d}/fd"):
                if os.readlink(f"/proc/{d}/fd/{fd}") == want:
                    return int(d)
        except OSError:
            continue
    return None


def _parents():
    r = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, timeout=5)
    out = {}
    for line in r.stdout.splitlines():
        c = line.split()
        if len(c) == 2 and c[0].isdigit() and c[1].isdigit():
            out[int(c[0])] = int(c[1])
    return out


def _envs(pids):
    """这些进程的环境变量（整段文字）。只看得到同一个用户的进程，别人的是空的。"""
    if sys.platform.startswith("linux"):
        out = {}
        for p in pids:
            try:
                with open(f"/proc/{p}/environ", "rb") as f:
                    out[p] = f.read().replace(b"\0", b"\n").decode("utf-8", "replace")
            except OSError:
                out[p] = ""
        return out
    r = subprocess.run(["ps", "-Eww", "-o", "pid=,command=", "-p", ",".join(map(str, pids))],
                       capture_output=True, text=True, timeout=5)
    out = {}
    for line in r.stdout.splitlines():
        c = line.strip().split(None, 1)
        if c and c[0].isdigit():
            out[int(c[0])] = c[1] if len(c) > 1 else ""
    return out


def chain(pid):
    """pid 和它往上的进程，到本进程或 1 号为止（不含）。"""
    parents, me, out = _parents(), os.getpid(), []
    while pid and pid > 1 and pid != me and pid not in out and len(out) < MAX_DEPTH:
        out.append(pid)
        pid = parents.get(pid)
    return out


def from_agent(pid):
    """这个进程是不是 Agent 运行的命令（或 Agent 进程本身）。"""
    pids = chain(pid)
    if not pids:
        return False
    envs = _envs(pids)
    return any(m in (envs.get(p) or "") for p in pids for m in MARKS)


def agent_request(client, server_port):
    """这个连接是 Agent 运行的命令发来的。查不出来按不是处理。"""
    try:
        pid = peer_pid(client, server_port)
        return bool(pid) and from_agent(pid)
    except Exception:
        log.warning("判断请求来源出错", exc_info=True)
        return False
