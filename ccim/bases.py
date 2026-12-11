"""这台电脑上各个底座装没装、能不能用（#522）：网页「设置 → 电脑」里标出来，没装底座的电脑也能接入。

只看文件，不启动底座（整体状态常要算，问一次 claude auth status 要一两秒）：
- Claude Code：本机的 claude 或 SDK 自带的；登录看 ~/.claude.json 里的账号、~/.claude/.credentials.json，或者配了 API Key
- Codex：codex.find_codex()；登录看 ~/.codex/auth.json 里有没有令牌或 API Key
- DeepSeek Harness：dsh.status()
"""
import json, os

ORDER = ("claude", "codex", "dsh", "kimi", "agy", "hermes", "pi", "openclaw")
_cache = {}                                   # 文件 → (修改时间, 结果)


def _read_json(path, pick):
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return None
    hit = _cache.get(path)
    if hit and hit[0] == mt:
        return hit[1]
    try:
        with open(path, encoding="utf-8") as f:
            v = pick(json.load(f))
    except (OSError, ValueError, AttributeError, TypeError):
        v = None
    _cache[path] = (mt, v)
    return v


def _claude_cli():
    from .session import CLI
    if CLI:
        return CLI
    try:
        import claude_agent_sdk
        d = os.path.join(os.path.dirname(claude_agent_sdk.__file__), "_bundled")
        return next((os.path.join(d, n) for n in ("claude", "claude.exe") if os.path.exists(os.path.join(d, n))), None)
    except ImportError:
        return None


def _claude_login():
    home = os.path.expanduser("~")
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return True
    if _read_json(os.path.join(home, ".claude.json"), lambda d: bool(d.get("oauthAccount"))):
        return True
    if os.path.exists(os.path.join(home, ".claude", ".credentials.json")):
        return True
    env = _read_json(os.path.join(home, ".claude", "settings.json"), lambda d: d.get("env") or {}) or {}
    helper = _read_json(os.path.join(home, ".claude", "settings.json"), lambda d: bool(d.get("apiKeyHelper")))
    return bool(env.get("ANTHROPIC_API_KEY") or env.get("ANTHROPIC_AUTH_TOKEN") or helper)


def _codex_login():
    if os.environ.get("OPENAI_API_KEY"):
        return True
    return bool(_read_json(os.path.expanduser("~/.codex/auth.json"),
                           lambda d: bool(d.get("tokens") or d.get("OPENAI_API_KEY"))))


def status():
    """{底座: {installed, ready, need}}。need：没就绪时差什么（install 没装 / login 没登录 / key 没填 Key）。"""
    from .codex import find_codex
    from . import dsh
    out = {}
    from . import acp
    bad = acp._auth()                         # 上次用时报了登录失效（#734），重新登录好之前算没登录
    cl = bool(_claude_cli())
    out["claude"] = _row(cl, cl and _claude_login() and bad.get("claude") is not False, "login")
    cx = bool(find_codex())
    out["codex"] = _row(cx, cx and _codex_login() and bad.get("codex") is not False, "login")
    d = dsh.status()
    out["dsh"] = _row(d["ready"], d["ready"] and d["key"], "key")
    for b in acp.AGENTS:                      # 只列装了的（#703）；登没登录只有用过才知道：没用过的按已登录算
        s = acp.status(b)
        if s["installed"]:
            gw = b != "openclaw" or openclaw_gateway()
            out[b] = _row(True, s["login"] and gw, "login" if not s["login"] else "gateway")
    return out


# ---------- OpenClaw 网关（#764） ----------
# openclaw acp 要先连本机的 OpenClaw 网关，网关没运行时进程一启动就退出。底座状态里查一下，没运行时标「没启动」，能一键启动。

def _openclaw_cfg():
    path = os.environ.get("OPENCLAW_CONFIG_PATH") or os.path.expanduser("~/.openclaw/openclaw.json")
    try:
        with open(path, encoding="utf-8") as f:
            g = json.load(f).get("gateway")
        return g if isinstance(g, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def openclaw_gateway():
    """本机网关在不在：连一下它的端口。连的是别的电脑上的网关（remote 模式）时不查，按在算。"""
    import socket
    g = _openclaw_cfg()
    if g.get("mode") == "remote":
        return True
    try:
        port = int(os.environ.get("OPENCLAW_GATEWAY_PORT") or g.get("port") or 18789)
    except (TypeError, ValueError):
        port = 18789
    try:
        socket.create_connection(("127.0.0.1", port), 0.3).close()
        return True
    except OSError:
        return False


def start_gateway(base):
    """启动 OpenClaw 网关：先按已装的服务启动，没装服务的装上（装的时候会顺带启动、设成开机自启），再等它起来。"""
    import subprocess, time
    from . import acp
    if base != "openclaw":
        raise ValueError("这个底座不用启动")
    exe = acp.find(base)
    if not exe:
        raise ValueError("这台电脑上还没装 OpenClaw")
    if not openclaw_gateway():
        cmd = f"'{exe}' gateway start || '{exe}' gateway install"
        try:
            subprocess.run(["bash", "-lc", cmd], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, env=_env(), timeout=90)
        except subprocess.TimeoutExpired:
            pass
        end = time.time() + 20
        while not openclaw_gateway() and time.time() < end:
            time.sleep(1)
    ok = openclaw_gateway()
    return {"ok": ok, "error": "" if ok else "网关没起来，在终端里运行 openclaw gateway status 看看原因"}


def _row(installed, ready, missing):
    return {"installed": bool(installed), "ready": bool(ready),
            "need": None if ready else ("install" if not installed else missing)}


# ---------- 安装、登录（#751） ----------
# 网页「设置 → 电脑」里点「安装」：在这台电脑后台跑官方的安装命令，日志留着，装不上时交给 Agent 接着处理。
# 命令取各家官方说明里的装法；没有固定装法的（DeepSeek Harness）不在这里，网页直接给「让 Agent 处理」。
INSTALL = {
    "claude": ("curl", "curl -fsSL https://claude.ai/install.sh | bash"),
    "codex": ("npm", "npm install -g @openai/codex"),
    "kimi": ("npm", "npm install -g @moonshot-ai/kimi-code"),
    "agy": ("brew", "brew install --cask antigravity-cli"),
    "hermes": ("curl", "curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash"),
    "pi": ("npm", "npm install -g @earendil-works/pi-coding-agent pi-acp"),
    "openclaw": ("npm", "npm install -g openclaw"),
}
INSTALL_WAIT = 15 * 60
_jobs = {}                                    # 底座 → {state: running / done / failed, at, cmd, error, log}
_jobs_lock = __import__("threading").Lock()


def _log_path(base):
    from . import registry
    d = os.path.join(registry.HOME, "bases")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f"install-{base}.log")


def _tail(path, n=40):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return "".join(f.readlines()[-n:]).strip()
    except OSError:
        return ""


def _env():
    from . import acp
    env = dict(os.environ)
    env["PATH"] = os.pathsep.join(acp._dirs())
    env.update({"CI": "1", "NONINTERACTIVE": "1", "HOMEBREW_NO_AUTO_UPDATE": "1"})
    return env


def install(base):
    import shutil, subprocess, threading, time
    if base not in INSTALL:
        raise ValueError("这个底座不能在这里安装")
    need, cmd = INSTALL[base]
    with _jobs_lock:
        j = _jobs.get(base)
        if j and j["state"] == "running":
            return jobs()
        env = _env()
        job = {"state": "running", "at": time.time(), "cmd": cmd, "error": "", "log": ""}
        _jobs[base] = job
    if not shutil.which(need, path=env["PATH"]):
        what = {"npm": "Node.js（npm）", "brew": "Homebrew", "curl": "curl"}[need]
        job.update(state="failed", error=f"这台电脑上没有 {what}")
        return jobs()

    def run():
        path = _log_path(base)
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(f"$ {cmd}\n")
                f.flush()
                p = subprocess.run(["bash", "-lc", cmd], stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,
                                   env=env, timeout=INSTALL_WAIT)
            ok = p.returncode == 0 and bool(status().get(base, {}).get("installed") or _installed(base))
            job.update(state="done" if ok else "failed",
                       error="" if ok else (f"安装命令退出码 {p.returncode}" if p.returncode else "装完了但找不到命令"))
        except subprocess.TimeoutExpired:
            job.update(state="failed", error="装了 15 分钟还没装完，已停止")
        except Exception as e:
            job.update(state="failed", error=str(e))
        job["log"] = _tail(path)
        job["at"] = time.time()

    threading.Thread(target=run, daemon=True, name=f"install-{base}").start()
    return jobs()


def _installed(base):
    from . import acp
    if acp.is_acp(base):
        return bool(acp.find(base))
    if base == "codex":
        from .codex import find_codex
        return bool(find_codex())
    if base == "claude":
        return bool(_claude_cli())
    return False


def jobs():
    import time
    now = time.time()
    return {"jobs": {b: dict(j) for b, j in _jobs.items() if j["state"] == "running" or now - j["at"] < 3600}}


LOGIN = {"claude": "claude", "codex": "codex login"}


def login_cmd(base):
    from . import acp
    return LOGIN.get(base) or (acp.AGENTS.get(base) or {}).get("login")


def open_login(base):
    """在这台电脑上开一个终端窗口跑登录命令（macOS）；别的系统把命令交回去，网页上让用户自己运行。"""
    import platform as _p, subprocess
    cmd = login_cmd(base)
    if not cmd:
        raise ValueError("这个底座不用登录")
    if _p.system() != "Darwin":
        return {"cmd": cmd, "opened": False}
    script = f'tell application "Terminal"\nactivate\ndo script "{cmd}"\nend tell'
    subprocess.Popen(["osascript", "-e", script], env=_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"cmd": cmd, "opened": True}
