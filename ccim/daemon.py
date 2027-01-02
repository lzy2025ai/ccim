"""前台运行 / 后台运行 / 常驻（launchd）/ 查在线状态 / 关停。

每个项目一个进程。进程启动后把 pid、运行方式写进 ~/.ccim/projects/<key>/state.json，
另外每 30 秒写一次心跳；在不在线以「pid 活着且确实是 ccim 进程」为准。

运行方式：fg 前台；bg 后台（脱离终端，进程没了就没了）；
always 常驻：交给系统托管，开机（macOS 是登录后）自动启动，崩溃或启动失败（比如开机时还没联网）30 秒后自动重启。
macOS 用 launchd；Linux 用用户级 systemd（#522，选它的原因见 docs/模块/运行与升级.md）；都没有就退回后台跑。
"""
import os, plistlib, shutil, signal, subprocess, sys, time

from . import registry


PS_TTL = 10                                   # 同一个 pid 是不是 ccim 进程，这么久内不再问 ps
_ps_seen = {}                                 # pid → (问的时刻, 命令行)
STOP_WAIT = 60                                # 停一个进程最多等它退这么久：会话要把话交过去（session.START_WAIT）、正在收的消息要存好


def _is_ccim(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    hit = _ps_seen.get(pid)                   # 活没活着每次都看（上面那步不开子进程），只有命令行缓存
    if not hit or time.time() - hit[0] >= PS_TTL:
        hit = _ps_seen[pid] = (time.time(), _cmdline(pid))
    return "ccim" in hit[1]


def _runs(args, path, mode=None):
    """这条命令行跑的是不是 path：后台起的写着「run 路径 --channel」，要整段对上，路径只是开头一样的不算。
    终端前台的命令行里没有路径，只有状态里记着是前台的才认，别的子命令（等着重启的那些）不算。"""
    if " run " in args:
        return any(f" run {p} --channel " in args for p in {path, os.path.realpath(path)})
    return mode == "fg" and not any(x in args for x in (" safe-restart-run", " promote", " ccim.upgrade", "/launcher-"))


_libc = None


def _procargs(pid):
    """macOS：直接向系统要一个进程的命令行（sysctl kern.procargs2），不开子进程（#796）。要不到返回 None。
    开子进程问 ps 一次十几毫秒，而且创建子进程那几毫秒整个进程的其他线程都得等；整体状态里每个渠道进程都要问，
    10 秒的缓存又几乎次次过期（整体状态平均一分钟才重算一次），占了整体状态计算的三分之一。"""
    global _libc
    if sys.platform != "darwin":
        return None
    try:
        import ctypes, ctypes.util, struct
        if _libc is None:
            _libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        mib = (ctypes.c_int * 3)(1, 49, int(pid))             # CTL_KERN, KERN_PROCARGS2
        size = ctypes.c_size_t(0)
        if _libc.sysctl(mib, 3, None, ctypes.byref(size), None, ctypes.c_size_t(0)) != 0 or size.value < 8:
            return None
        buf = ctypes.create_string_buffer(size.value)
        if _libc.sysctl(mib, 3, buf, ctypes.byref(size), None, ctypes.c_size_t(0)) != 0:
            return None
        raw = buf.raw[:size.value]
        argc = struct.unpack("i", raw[:4])[0]
        rest = raw[4:]
        rest = rest[max(rest.find(b"\0"), 0):].lstrip(b"\0")   # 先是可执行文件的路径和补齐的 0，后面才是各个参数
        args = rest.split(b"\0")[:argc]
        if argc <= 0 or len(args) < argc:
            return None
        return b" ".join(args).decode(errors="replace")
    except Exception:
        return None


def _cmdline(pid):
    """进程的命令行。Linux 读 /proc（精简系统可能没装 ps），macOS 用 sysctl，都不行才问 ps。"""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        pass
    args = _procargs(pid)
    if args:
        return args
    try:
        return subprocess.run(["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True).stdout
    except OSError:
        return ""


def running(path):
    """在跑就返回 (pid, 运行方式 fg/bg)，否则 None。"""
    s = registry.read_state(path)
    pid = s.get("pid")
    if pid and _is_ccim(pid) and _runs(_ps_seen.get(pid, (0, ""))[1], path, s.get("mode", "fg")):     # 进程号会被别的 ccim 进程用掉
        return pid, s.get("mode", "fg")
    return None


def _is_mine(pid, path):
    """这个进程是不是在跑 path 的那个 ccim：停之前、等它退的时候现查，不看缓存。"""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    args = _cmdline(pid)
    return "ccim" in args and _runs(args, path, registry.read_state(path).get("mode", "fg"))


def _gone(alive, wait=None):
    end = time.monotonic() + (STOP_WAIT if wait is None else wait)
    while alive():
        if time.monotonic() > end:
            return False
        time.sleep(0.1)
    return True


def halt(path, pid, wait=None):
    """请这个 ccim 进程退出，等它真的退了。返回退了没有；没退什么都不改，也不强杀。启动器不动：它看有没有重启要做，决定接着起还是一起退。"""
    if _is_mine(pid, path):
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    return _gone(lambda: _is_mine(pid, path), wait)


# ---------- 启动器（launcher.py，#1170）：后台的 ccim 进程只由它启动 ----------

def launcher():
    """启动器放在代码目录外面，按内容命名：更新代码碰不到它，正在跑的那份也不会被改掉。返回 (Python 本体, 文件)。"""
    import hashlib
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "launcher.py"), "rb") as f:
        code = f.read()
    dest = os.path.join(registry.HOME, "launcher", f"launcher-{hashlib.sha256(code).hexdigest()[:12]}.py")
    if not os.path.exists(dest):
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest + f".{os.getpid()}", "wb") as f:
            f.write(code)
        os.replace(dest + f".{os.getpid()}", dest)
    return os.path.realpath(getattr(sys, "_base_executable", None) or sys.executable), dest


def launcher_argv(path):
    py, f = launcher()
    return [py, "-I", "-S", f, registry.pdir(path), path]


def launching(path):
    """这个项目的启动器的进程号，没在跑是 None。"""
    from . import drain
    f = drain._flock(path, ".launcher.lock")
    if f:
        f.close()
        return None
    try:
        with open(os.path.join(registry.pdir(path), ".launcher.lock"), encoding="utf-8") as f:
            return int(f.read().strip() or 0) or None
    except (OSError, ValueError):
        return None


def recipe(path, channel, mode, python=None, src=None):
    """一种跑法，记给启动器。src：开发版用哪个目录的代码，不写就是现在该用的。"""
    argv = _argv(path, channel, mode, python)
    from . import runtime
    env = _launch_env(argv[0]) if src is None else {"PYTHONPATH": src} if src else {}
    return {"argv": argv, "env": {"PYTHONUNBUFFERED": "1", **env}, "desc": runtime.describe(argv[0])}


def remember(path, run):
    """平时跑什么：开机、崩溃后都跑它。换上稳定版用的那个一起记。"""
    from . import drain, runtime
    spare = runtime.stable_python()
    f = os.path.join(registry.pdir(path), "launch.json")
    old = drain._read(f) or {}
    mode, channel = run["argv"][-1], run["argv"][-3]
    drain._write(f, dict(old, run=run, spare=recipe(path, channel, mode, spare, "") if spare else None))


def ours():
    """我是不是启动器起的：它的子进程。不是的不接单，也就不会有两个同时在做。"""
    return os.environ.pop("CCIM_LAUNCH", None) == str(os.getppid())


def adopt(path, channel, mode):
    """ccim run 被直接跑起来（旧的托管配置、旧版本的重启）：换成由启动器来跑。同一个进程号，系统照样管着。
    已经有启动器的，新来的等在它后面，不改它记着的。"""
    if not launching(path):
        remember(path, recipe(path, channel, mode, sys.executable, os.environ.get("PYTHONPATH") or ""))
    if mode == "always" and is_always(path):
        _write_service(path)                  # 下次开机直接跑启动器，不再依赖要更新的代码
    argv = launcher_argv(path)
    os.execv(argv[0], argv)


def run_lock(path, wait=30):
    """一个项目同一时间只有一个 ccim 进程在跑：进程活着就一直拿着这把锁。前一个还没退完就等它，一直不退就不起（抛 SystemExit）。"""
    from . import drain
    f = drain._flock(path, ".run.lock", wait)
    if not f:
        raise SystemExit("已经有一个在运行，还没退出。")
    f.truncate(0)
    f.write(str(os.getpid()))                 # 启动器要是没了，新的启动器靠它认出还在跑的
    f.flush()
    return f


def log_path(path):
    return os.path.join(registry.pdir(path), "ccim.log")


def _argv(path, channel, mode, python=None):
    """python：用哪个环境跑（稳定版 / 开发版），不写就按项目设置。
    -P：不把当前目录加进 import 路径，不然在 ccim 代码目录里跑稳定版，导入的会是目录里的开发代码。"""
    if not python:
        from . import runtime
        python = runtime.which(path)[0]
    return [python, "-P", "-m", "ccim.cli", "run", path, "--channel", channel, "--mode", mode]


def _launch_env(python):
    from . import runtime
    return runtime.launch_env(python)


def start_background(path, channel, python=None, ready=False):
    """脱离终端在后台跑：关掉终端、关掉 Claude 桌面版都不影响。ready：要跑什么已经记好了（ready()）。"""
    ready or remember(path, recipe(path, channel, "bg", python))
    started = registry.now()
    with open(log_path(path), "ab") as log:
        proc = subprocess.Popen(launcher_argv(path), stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True, cwd="/")
    return _wait_online(path, started, exited=lambda: proc.poll() is not None)


def _wait_online(path, started, exited):
    """等它连上 IM（最多 45 秒；第一次加载飞书 SDK 比较慢）。返回 pid。"""
    for _ in range(180):
        time.sleep(0.25)
        s = registry.read_state(path)
        fresh = s.get("started", "") >= started
        if fresh and s.get("online") and s.get("pid") and _is_ccim(s["pid"]):
            return s["pid"]
        err = s.get("error") if s.get("error_at", "") >= started else None
        if exited() or err:
            raise SystemExit(f"启动失败：{err or _last_line(log_path(path))}\n日志：{log_path(path)}")
    raise SystemExit(f"45 秒还没连上，日志：{log_path(path)}")


# ---------- 常驻：launchd ----------

def label(path):
    return f"com.ccim.{registry.key(path)}"


def plist_path(path):
    return os.path.expanduser(f"~/Library/LaunchAgents/{label(path)}.plist")


def is_always(path):
    if sys.platform == "darwin":
        return os.path.exists(plist_path(path))
    return os.path.exists(unit_path(path))


def _launchctl(*args):
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def _domain():
    return f"gui/{os.getuid()}"


def ready(path, run):
    """要交给启动器跑的先全写好，都写成了才能去停现在这个：写不进去（磁盘满了）就抛错，什么都没动。"""
    remember(path, run)
    if run["argv"][-1] == "always" and (sys.platform == "darwin" or systemd_ok()):
        _write_service(path)


def start_always(path, channel, python=None, ready=False):
    """常驻：macOS 交给 launchd，Linux 交给用户级 systemd，都没有就后台跑（开机不会自动启动）。"""
    if sys.platform != "darwin" and not systemd_ok():
        print("（这台电脑没有可用的 systemd，先在后台跑；重启电脑后要再运行一次 ccim start）")
        return start_background(path, channel, python, ready)
    ready or remember(path, recipe(path, channel, "always", python))
    return _launchd_start(path) if sys.platform == "darwin" else _systemd_start(path)


def _put(f, data):
    """先写好再换上：写到一半磁盘满了，原来那份还在。"""
    os.makedirs(os.path.dirname(f), exist_ok=True)
    try:
        with open(f) as old:
            if old.read() == data:
                return
    except (OSError, ValueError):
        pass
    try:
        with open(f + ".new", "w", encoding="utf-8") as fp:
            fp.write(data)
        os.replace(f + ".new", f)
    finally:
        if os.path.exists(f + ".new"):
            os.unlink(f + ".new")


def _write_service(path):
    """系统托管的配置：跑的是启动器，和跑哪个版本无关，所以换版不用动它。"""
    if sys.platform == "darwin":
        _put(plist_path(path), plistlib.dumps(_plist(path)).decode())
    else:
        _put(unit_path(path), unit_text(path))
        _systemctl("daemon-reload")


def _plist(path):
    home = os.path.expanduser("~")
    env_path = ":".join([os.path.join(home, ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin",
                         "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
    return {
        "Label": label(path),
        "ProgramArguments": launcher_argv(path),
        "WorkingDirectory": path,
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},   # 正常退出（ccim stop）不拉起，崩溃、启动失败才拉起
        "ThrottleInterval": 30,
        "ProcessType": "Interactive",
        "StandardOutPath": log_path(path),
        "StandardErrorPath": log_path(path),
        "EnvironmentVariables": {"PATH": env_path, "HOME": home, "LANG": "zh_CN.UTF-8", "PYTHONUNBUFFERED": "1"},
    }


def _launchd_start(path):
    """写 LaunchAgent 并加载：登录后自动启动，异常退出 30 秒后重启；ccim stop 才真正停。新配置写好了才撤旧的。"""
    _write_service(path)
    _launchctl("bootout", f"{_domain()}/{label(path)}")
    started = registry.now()
    for _ in range(10):                       # 刚撤掉的同名服务系统还没清理完时会报 Input/output error，等一下再试
        r = _launchctl("bootstrap", _domain(), plist_path(path))
        if r.returncode == 0:
            break
        time.sleep(1)
    if r.returncode != 0:
        raise SystemExit(f"交给系统托管失败：{(r.stderr or r.stdout).strip()}（配置留着，重新登录后会再试）")
    # 有的电脑上 RunAtLoad 不会马上启动（launchctl print 里是 pended nondemand spawn = speculative），主动启动一次
    _launchctl("kickstart", f"{_domain()}/{label(path)}")
    try:
        return _wait_online(path, started, exited=lambda: False)
    except SystemExit:
        if "never exited" in _launchctl("print", f"{_domain()}/{label(path)}").stdout and not os.path.exists(log_path(path)):
            raise SystemExit("系统没让它在后台启动。到「系统设置 → 通用 → 登录项与扩展」的「允许在后台」里把 python3 / uv 打开，"
                             f"再运行：launchctl kickstart -k {_domain()}/{label(path)}")
        # 启动失败时 launchd 会每 30 秒重试；这里不撤销，让它在网络恢复后自己连上
        print("（系统会每 30 秒自动重试；不想要了就 ccim stop）")
        raise


def _stop_always(path):
    if sys.platform != "darwin":
        return _systemd_stop(path)
    _launchctl("bootout", f"{_domain()}/{label(path)}")
    try:
        os.remove(plist_path(path))
    except FileNotFoundError:
        pass


# ---------- 常驻：Linux 的用户级 systemd（#522） ----------
# 用户级而不是系统级：ccim 以普通用户运行，自己要能随时停、起、重启（升级、试用、安全重启都会做），系统级每次都要 root。
# 用户级的服务默认要有人登录才跑，所以要 loginctl enable-linger（join.sh 以 root 运行时替它开，见 linger()）。

def unit_name(path):
    return f"ccim-{registry.key(path)}.service"


def unit_path(path):
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "systemd", "user", unit_name(path))


def _user_env():
    """su / sudo -u / ssh 进来时常常没有 XDG_RUNTIME_DIR，systemctl --user 就连不上；补上 /run/user/<uid>。"""
    env = dict(os.environ)
    if not env.get("XDG_RUNTIME_DIR"):
        d = f"/run/user/{os.getuid()}"
        if os.path.isdir(d):
            env["XDG_RUNTIME_DIR"] = d
    if env.get("XDG_RUNTIME_DIR") and not env.get("DBUS_SESSION_BUS_ADDRESS"):
        bus = os.path.join(env["XDG_RUNTIME_DIR"], "bus")
        if os.path.exists(bus):
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"
    return env


def _systemctl(*args):
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, env=_user_env())


_SYSTEMD = []


def systemd_ok():
    """这台电脑能不能用用户级 systemd（容器、没开 systemd 的 WSL 不行）。"""
    if sys.platform == "darwin" or not shutil.which("systemctl"):
        return False
    if not _SYSTEMD:
        try:
            _SYSTEMD.append(_systemctl("show-environment").returncode == 0)
        except OSError:
            _SYSTEMD.append(False)
    return _SYSTEMD[0]


def linger():
    """开机没人登录时用户级服务也跑：查 linger，没开就试着自己开（有的系统允许）。返回开没开。"""
    if not shutil.which("loginctl"):
        return False
    user = _user()
    on = lambda: "Linger=yes" in subprocess.run(["loginctl", "show-user", user, "-p", "Linger"],
                                                capture_output=True, text=True).stdout
    if on():
        return True
    subprocess.run(["loginctl", "enable-linger", user], capture_output=True, text=True)
    return on()


def _user():
    import pwd
    return pwd.getpwuid(os.getuid()).pw_name


def _quote(arg):
    """systemd 单元里的一个参数：双引号括起来，反斜杠、双引号转义，% 写成 %%。"""
    return '"' + str(arg).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def unit_text(path):
    argv = launcher_argv(path)
    home = os.path.expanduser("~")
    env = {"PATH": ":".join([os.path.join(home, ".local/bin"), "/usr/local/bin", "/usr/bin", "/bin",
                             "/usr/local/sbin", "/usr/sbin", "/sbin"]),
           "HOME": home, "LANG": "C.UTF-8", "PYTHONUNBUFFERED": "1"}
    log = log_path(path).replace("%", "%%")
    return "\n".join([
        "[Unit]",
        f"Description=ccim {registry.key(path)}",
        "StartLimitIntervalSec=0",
        "",
        "[Service]",
        "Type=simple",
        "ExecStart=" + " ".join(_quote(a).replace("$", "$$") for a in argv),   # 命令行里 $ 会被当成变量
        "WorkingDirectory=" + path.replace("%", "%%"),
        *[f"Environment={_quote(f'{k}={v}')}" for k, v in env.items()],
        "Restart=on-failure",                 # 正常退出（ccim stop）不拉起，崩溃、启动失败才拉起
        "RestartSec=30",
        f"StandardOutput=append:{log}",
        f"StandardError=append:{log}",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ])


def _systemd_start(path):
    _write_service(path)
    _systemctl("stop", unit_name(path))
    started = registry.now()
    r = _systemctl("enable", "--now", unit_name(path))
    if r.returncode != 0:
        raise SystemExit(f"交给系统托管失败：{(r.stderr or r.stdout).strip()}（配置留着，重新登录后会再试）")
    try:
        return _wait_online(path, started, exited=lambda: False)
    except SystemExit:
        print("（系统会每 30 秒自动重试；不想要了就 ccim stop）")
        raise


def _systemd_stop(path):
    if not os.path.exists(unit_path(path)):
        return
    _systemctl("disable", "--now", unit_name(path))
    try:
        os.remove(unit_path(path))
    except FileNotFoundError:
        pass
    _systemctl("daemon-reload")


def detach(argv):
    """另起一个不跟着当前进程走的进程（安全重启、升级等）要用的命令。Linux 上当前进程由 systemd 托管时，
    子进程默认和它在同一个控制组里，停这个服务会连子进程一起停掉，所以换到单独的 scope 里跑。"""
    if sys.platform != "darwin" and os.environ.get("INVOCATION_ID") and shutil.which("systemd-run") and systemd_ok():
        return ["systemd-run", "--user", "--scope", "--quiet", "--collect", *argv]
    return list(argv)


def _last_line(p):
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            lines = [l.strip() for l in f if l.strip()]
        return lines[-1] if lines else "没有输出"
    except OSError:
        return "没有日志"


def stop(path):
    """关停。常驻的会同时撤掉系统托管，以后登录也不再自动启动。没停下来抛 SystemExit，它的进程号留着，不当成停了。
    停的是启动器，它带着 ccim 一起退；旧版本的、终端前台的没有启动器，直接停。"""
    from . import drain
    was_always, boss, r = is_always(path), launching(path), running(path)
    if boss:
        try:
            os.kill(boss, signal.SIGTERM)
        except ProcessLookupError:
            pass
    if was_always:
        _stop_always(path)
    if not boss and not r:
        return was_always
    if boss and not _gone(lambda: launching(path) == boss) or r and not halt(path, r[0]):
        raise SystemExit(f"没停下来（进程 {r[0] if r else boss} 还在，已经等了 {STOP_WAIT} 秒）。")
    drain.drop(path, "已关停。")               # 正换到一半的重启也不做了
    registry.write_state(path, online=False, pid=None)
    return True
