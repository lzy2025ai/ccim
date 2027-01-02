"""渠道管理：各项目（飞书、微信）的进程状态、启动停止、日志、断开，和扫码接入。网页平台（platform.py）的接口在用。

早先这里是 ccim web 的本机控制台，页面服务已经换成网页平台，这里只剩被它复用的部分（#934）。
扫码接入在后台线程里跑（feishu.pair / cli.add_weixin 本身是阻塞的），二维码通过 show 回调交给网页，网页轮询任务状态。
"""
import glob, json, os, secrets, subprocess, threading

from . import daemon, drain, registry, runtime, weixin_hub

EFFORTS = ("low", "medium", "high", "xhigh", "max")
CODEX_EFFORTS = ("minimal", "low", "medium", "high", "xhigh")


# ---------- 读状态 ----------

def _proc(proc):
    """一个 ccim 进程（飞书项目或微信号）的状态。"""
    r = daemon.running(proc)
    s = registry.read_state(proc)
    always = daemon.is_always(proc)
    if r and s.get("error"):
        state = "error"
    elif r:
        state = "online" if s.get("online") else "connecting"
    elif always:
        state = "retrying"                     # 常驻的进程没了：launchd 30 秒后会拉起
    else:
        state = "stopped"
    wait = drain.load(proc) if r else None     # 在等手头的对话做完再重启（#1170）
    return {"proc": proc, "state": state, **({"restart_left": len(drain.rows_of(proc, wait))} if wait else {}), "error": s.get("error") if state in ("error", "retrying") else None,
            "always": always, "foreground": bool(r and r[1] == "fg"),
            "version": (runtime.describe(s.get("python"), lazy=True) if r else ""),   # 显示用：不等 git（#805）
            "fallback": bool(r and s.get("fallback"))}


def _channels(path):
    out = []
    e = registry.get(path)
    if e:
        out.append({"kind": e.get("channel", "feishu"), "bot": e.get("bot_name") or e.get("app_id"),
                    "group": e.get("group") or "owner", "claim_code": e.get("claim_code"), **_proc(path)})
    for hub, h in weixin_hub.hubs_of(path):
        others = [os.path.basename(p) for p in (h.get("projects") or {}) if p != path]
        out.append({"kind": "weixin", "bot": h.get("bot_name"), "shared_with": others, **_proc(hub)})
    return out


def _all_paths():
    paths = [p for p, e in registry.all_projects().items() if e.get("kind") not in ("weixin", "platform")]
    for _, h in weixin_hub.hubs():
        paths += [p for p in (h.get("projects") or {}) if p not in paths]
    return paths


def _codex():
    from .codex import find_codex
    return bool(find_codex())


def _acp_ok(base):
    if base in registry.ACP_BASES:
        from . import acp
        if not acp.find(base):
            raise Problem(f"这台电脑上还没装 {registry.base_name(base)}。")


def _dsh():
    from .dsh import find_dsh
    return bool(find_dsh())


def _tilde(p):
    h = os.path.expanduser("~")
    return "~" + p[len(h):] if p == h or p.startswith(h + os.sep) else p


# ---------- 操作 ----------

class Problem(Exception):
    """给用户看的错误。"""


def _known_proc(proc):
    e = registry.get(proc)
    if not e:
        raise Problem("找不到这个项目，可能已经断开了。")
    return e


def start(proc):
    e = _known_proc(proc)
    r = daemon.running(proc)
    if r:
        return
    daemon.start_always(proc, e["channel"])


def stop(proc):
    _known_proc(proc)
    drain.cancel(proc)                        # 在等着重启的也不重启了，不然停掉又被它拉起来
    daemon.stop(proc)


def restart(proc, now=False):
    """等它手头的对话做完再重启（#1170）；now：不等。返回 {left: 还在等几个}。"""
    e = _known_proc(proc)
    r = daemon.running(proc)
    if r and r[1] == "fg":
        raise Problem("它正在终端里运行，到那个终端按 Ctrl+C 停掉，再在这里启动。")
    if not r:
        daemon.start_always(proc, e["channel"])
        return {"left": 0}
    runtime.schedule_restart(proc, delay=0, now=now, notify=False)
    return {"left": 0 if now else len(drain.state_rows(proc))}


def _all_chats(proc):
    chats = registry.read_state(proc).get("chats") or {}
    if registry.get(proc).get("kind") == "weixin":
        return [c for per in chats.values() for c in (per or {}).values()]
    return list(chats.values())


def disconnect(path, kind, proc):
    """断开一个渠道：飞书是解除配对（机器人应用还留在飞书里）；微信是把项目移出这个微信号。"""
    if kind == "weixin":
        if path not in (registry.get(proc) or {}).get("projects", {}):
            raise Problem("这个项目已经不在这个微信里了。")
        weixin_hub.remove_project(proc, path)
        return
    e = registry.get(path)
    if not e:
        raise Problem("这个项目已经断开了。")
    drain.cancel(path)
    daemon.stop(path)
    registry.del_secret(e["app_id"])
    registry.remove(path)


def logs(proc, n=300):
    try:
        with open(daemon.log_path(proc), encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-n:]
    except OSError:
        return ""
    return "".join(lines)


def reveal(path):
    if os.path.isdir(path):
        subprocess.run(["open", path], capture_output=True)


def pick_folder():
    """弹出系统的选择文件夹窗口。取消返回 None。"""
    script = ['tell application "System Events"', "activate",
              'set f to choose folder with prompt "选择要接到手机上的项目文件夹"', "end tell", "POSIX path of f"]
    r = subprocess.run(["osascript"] + [a for line in script for a in ("-e", line)], capture_output=True, text=True)
    p = r.stdout.strip()
    return p.rstrip("/") or "/" if r.returncode == 0 and p else None


def recent_folders(limit=6):
    """最近在 Claude Code 里打开过的文件夹（还没接入的），给「选文件夹」那一步当快捷选项。"""
    root = os.path.expanduser("~/.claude/projects")
    h = os.path.expanduser("~")
    taken = set(_all_paths()) | {h, "/"} | {os.path.join(h, d) for d in ("Desktop", "Documents", "Downloads")}
    skip = lambda p: (p in taken or not p.startswith(h + os.sep) or "/." in p[len(h):])   # 临时目录、隐藏目录（工作树等）不要
    found = []
    for d in glob.glob(os.path.join(root, "*")):
        files = glob.glob(os.path.join(d, "*.jsonl"))
        if not files:
            continue
        newest = max(files, key=os.path.getmtime)
        cwd = _cwd_of(newest)
        if cwd and not skip(cwd) and os.path.isdir(cwd) and cwd not in (p for _, p in found):
            found.append((os.path.getmtime(newest), cwd))
    found.sort(reverse=True)
    return [{"path": p, "name": os.path.basename(p), "home": _tilde(p)} for _, p in found[:limit]]


def _cwd_of(f):
    try:
        with open(f, encoding="utf-8", errors="replace") as fh:
            for _, line in zip(range(30), fh):
                if '"cwd"' in line:
                    try:
                        return os.path.realpath(json.loads(line).get("cwd") or "") or None
                    except ValueError:
                        continue
    except OSError:
        pass
    return None


# ---------- 扫码接入 ----------

JOBS = {}


class Job:
    """一次接入：working → scan（有二维码了）→ starting → done / error。"""

    def __init__(self, path, channel, agent):
        self.id = secrets.token_hex(6)
        self.path, self.channel, self.agent = path, channel, agent
        self.state, self.qr, self.link, self.error, self.bot = "working", None, None, None, None
        self.agent_id = None                  # 智能体平台里给某个 Agent 接的：接好后关联过去
        JOBS[self.id] = self

    def show(self, url):
        import qrcode
        import qrcode.image.svg
        from qrcode.constants import ERROR_CORRECT_H     # 中间要盖一个项目印章
        self.qr = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=0,
                              error_correction=ERROR_CORRECT_H).to_string(encoding="unicode")
        self.link, self.state = url, "scan"

    def run(self):
        from . import cli
        try:
            if self.channel == "weixin":
                cli.add_weixin(self.path, None, self.agent, show=self.show)
                hubs = weixin_hub.hubs_of(self.path)
                self.bot = hubs[0][1].get("bot_name") if hubs else "微信"
            else:
                cli.pair(self.path, "feishu", show=self.show, interactive=False)
                cli._apply_agent(self.path, self.agent)
                self.state = "starting"
                daemon.start_always(self.path, "feishu")
                self.bot = registry.get(self.path).get("bot_name")
            if self.agent_id:
                from . import agents
                proc = (weixin_hub.hubs_of(self.path) or [(None,)])[0][0] if self.channel == "weixin" else self.path
                if proc:
                    agents.link(self.agent_id, self.channel, proc, self.path)
            self.state = "done"
        except SystemExit as e:
            self.state, self.error = "error", str(e.code if e.code is not None else "没有接入成功。")
        except Exception as e:
            self.state, self.error = "error", f"没有接入成功：{e}"

    def view(self):
        return {"id": self.id, "state": self.state, "qr": self.qr, "link": self.link, "error": self.error,
                "bot": self.bot, "channel": self.channel, "path": self.path, "name": os.path.basename(self.path)}


def connect(path, channel, agent, confirmed=False):
    path = os.path.realpath(os.path.expanduser((path or "").strip()))
    if not os.path.isdir(path):
        raise Problem("找不到这个文件夹。")
    if path == "/":
        raise Problem("不能接入整个硬盘，选一个项目文件夹。")
    if path == os.path.realpath(os.path.expanduser("~")) and not confirmed:
        return {"confirm": "home"}
    if channel not in ("feishu", "weixin"):
        raise Problem("选飞书或微信。")
    if agent == "codex" and not _codex():
        raise Problem("这台电脑上还没装 Codex。")
    if agent == "dsh" and not _dsh():
        raise Problem("这台电脑上还没装 DeepSeek Harness。")
    _acp_ok(agent)
    if channel == "feishu" and registry.get(path):
        raise Problem("这个项目已经接到飞书了。")
    if channel == "weixin" and weixin_hub.hubs_of(path):
        raise Problem("这个项目已经接到微信了。")
    job = Job(path, channel, agent)
    threading.Thread(target=job.run, daemon=True).start()
    return job.view()


# ---------- HTTP ----------


def _missing():
    raise Problem("这次接入已经结束了，重新开始一次。")


