"""定时任务的预检命令（#1060）：到点先跑一条命令，不启动模型，看它有没有发现新情况。

- 退出码 0、没有输出：没有新情况，这次不交给 Agent。
- 退出码 0、有输出：输出拼进这次的提示词。
- 退出码非 0、超时、连不上那台电脑：出错（不当成没有新情况，免得一直悄悄漏掉）。
命令用登录 shell 跑（和终端里一样能找到装的命令行工具），没有标准输入。指定了别的电脑的，
和 run_on_machine 一样经 peers.forward 交给那台的 /api/remote/exec（那台要打开「允许别的电脑执行命令」）。
「上次看到哪」由脚本自己记；环境变量给它任务编号（CCIM_SCHEDULE）和上次预检成功的时间（CCIM_PRECHECK_LAST，秒，第一次为空）。
"""
import asyncio, json, os, shlex, signal

from . import remote

TIMEOUT = 60
MAX_TIMEOUT = remote.MAX_TIMEOUT
OUTPUT_LIMIT = 8000                           # 拼进提示词的输出最多这么多字
COMMAND_LIMIT = 4000


class Problem(Exception):
    pass


def clean(v, peers):
    """存之前检查：None / 空表示去掉；字符串就是命令；dict 可带 machine、timeout。返回存的样子或 None。"""
    if not v:
        return None
    if isinstance(v, str):
        v = {"command": v}
    if not isinstance(v, dict):
        raise Problem("预检命令填得不对。")
    cmd = str(v.get("command") or "").strip()
    if not cmd:
        return None
    if len(cmd) > COMMAND_LIMIT:
        raise Problem(f"预检命令太长了（最多 {COMMAND_LIMIT} 个字），写成脚本再调用。")
    try:
        timeout = max(5, min(int(v.get("timeout") or TIMEOUT), MAX_TIMEOUT))
    except (TypeError, ValueError):
        raise Problem("预检命令的超时要写秒数。")
    out = {"command": cmd, "timeout": timeout}
    name = str(v.get("machine") or "").strip()
    if name and not (peers and any(m["name"] == name or m["id"] == name for m in peers.machines(own=True) if m.get("me"))):
        m, why = remote.find(peers, name) if peers else (None, "只接了这一台电脑。")
        if not m:
            raise Problem(why)
        out["machine"] = m["name"]
    return out


def _env(sid, last):
    return {"CCIM_SCHEDULE": sid, "CCIM_PRECHECK_LAST": str(int(last)) if last else ""}


def _judge(code, out, err, killed, timeout):
    """(kind, text)：kind 是 new / none / error。"""
    if killed:
        return "error", f"超时：{timeout} 秒还没跑完"
    if code != 0:
        tail = (err or out or "").strip()[-500:]
        return "error", f"退出码 {code}" + (f"：{tail}" if tail else "")
    out = (out or "").strip()
    if not out:
        return "none", ""
    if len(out) > OUTPUT_LIMIT:
        out = out[:OUTPUT_LIMIT] + f"\n…（后面还有 {len(out) - OUTPUT_LIMIT} 个字没带上）"
    return "new", out


async def _local(cmd, timeout, env):
    p = await asyncio.create_subprocess_exec(remote._shell(), "-lc", cmd, cwd=os.path.expanduser("~"),
                                             stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.PIPE, start_new_session=True,
                                             env=dict(os.environ, **env))
    killed = False
    try:
        out, err = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        killed = True
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            p.kill()
        out, err = await p.communicate()
    return _judge(p.returncode, out.decode(errors="replace"), err.decode(errors="replace"), killed, timeout)


async def _remote(peers, name, cmd, timeout, env):
    from .peers import Offline
    m, why = remote.find(peers, name)
    if not m:
        return "error", why
    head = "".join(f"export {k}={shlex.quote(v)}; " for k, v in env.items())
    body = {"command": head + cmd, "cwd": "", "timeout": timeout, "files": [], "upload": [],
            "from": peers.me.get("name") or "", "by": "定时任务预检"}
    try:
        status, _, data = await asyncio.to_thread(peers.forward, m["id"], "POST", "/api/remote/exec",
                                                  json.dumps(body).encode(), {"Content-Type": "application/json"})
    except Offline:
        return "error", f"「{m['name']}」现在不在线，连不上。"
    try:
        r = json.loads(data or b"{}")
    except ValueError:
        r = {}
    if status != 200:
        return "error", r.get("error") or f"「{m['name']}」出错了（{status}）"
    return _judge(r.get("code"), r.get("stdout"), r.get("stderr"), r.get("killed"), timeout)


async def run(pf, sid, conf, last=None):
    """跑一次预检，返回 (kind, text)。"""
    env = _env(sid, last)
    try:
        if conf.get("machine"):
            return await _remote(pf.peers, conf["machine"], conf["command"], conf.get("timeout") or TIMEOUT, env)
        return await _local(conf["command"], conf.get("timeout") or TIMEOUT, env)
    except Exception as e:                    # 起不来（找不到 shell 等）也算出错
        return "error", f"没跑起来：{e}"
