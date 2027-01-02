"""故障测试用（test_restart_faults.py）：在临时代码目录的 ccim 和启动器里，走到指定的位置把自己强行结束、或者拖几秒；launchctl 换成假的。"""
import json, os, signal, subprocess, time, types

HOME = os.path.expanduser("~")
PLAN = os.path.join(HOME, "fault.json")


def hit(point):
    """fault.json：points 依次在哪几处就地被杀，像断电、被 kill -9 一样，什么都来不及收拾；slow 是每一处先拖几秒。"""
    try:
        with open(PLAN, encoding="utf-8") as f:
            d = json.load(f)
        time.sleep(d.get("slow") or 0 if point[:-1] in ("take", "stop", "swap", "start", "finish") else 0)
        if d["points"][:1] != [point]:
            return
        os.replace(PLAN, PLAN + ".x")         # 几个进程同时到：只算一个
        d["points"].pop(0)
        with open(PLAN, "w", encoding="utf-8") as f:
            json.dump(d, f)
    except (OSError, ValueError, KeyError):
        return
    with open(os.path.join(HOME, "killed.log"), "a") as f:
        f.write(f"{time.time()} {point} {os.getpid()}\n")
    os.kill(os.getpid(), signal.SIGKILL)
    time.sleep(60)


def wrap(ns, name, tag):
    f = ns[name] if isinstance(ns, dict) else getattr(ns, name)

    def g(*a, **k):
        hit(tag + "-")
        r = f(*a, **k)
        hit(tag + "+")
        return r
    ns.__setitem__(name, g) if isinstance(ns, dict) else setattr(ns, name, g)


def mac():
    """daemon 里按 macOS 走（CI 是 Linux）。"""
    import sys
    return types.SimpleNamespace(platform="darwin", executable=sys.executable)


def launchctl(*args):
    """假的 launchctl：交给测试起的那个假 launchd（launchd.py），绝不碰这台电脑真的。"""
    box = os.path.join(HOME, "launchd")
    f = os.path.join(box, f"{time.time_ns()}-{os.getpid()}.json")
    with open(f + ".tmp", "w") as fp:
        json.dump(args, fp)
    os.replace(f + ".tmp", f)
    for _ in range(600):
        try:
            with open(f + ".out") as fp:
                r = json.load(fp)
            os.unlink(f + ".out")
            return subprocess.CompletedProcess(args, *r)
        except (OSError, ValueError):
            time.sleep(0.05)
    return subprocess.CompletedProcess(args, 1, "", "假 launchd 没回应")
