"""假的 launchd（故障测试用）：照 plist 起进程；异常退出就再拉起来，正常退出不拉；撤掉时请它退出。收到 TERM 就像关机：全部结束。"""
import json, os, plistlib, signal, subprocess, sys, time

home = sys.argv[1]
box, agents = os.path.join(home, "launchd"), os.path.join(home, "Library", "LaunchAgents")
jobs, off = {}, []
signal.signal(signal.SIGTERM, lambda *a: off.append(1))


def spawn(j):
    log = open(j["plist"]["StandardOutPath"], "ab")
    j["at"], j["p"] = time.time(), subprocess.Popen(j["plist"]["ProgramArguments"], cwd=j["plist"]["WorkingDirectory"], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                                    start_new_session=True, env=j["plist"]["EnvironmentVariables"])
    log.close()


def load(f):
    with open(f, "rb") as fp:
        d = plistlib.load(fp)
    if d["Label"] in jobs:
        return 5, "", "Input/output error"
    jobs[d["Label"]] = {"plist": d}
    spawn(jobs[d["Label"]])
    return 0, "", ""


def unload(name):
    j = jobs.pop(name, None)
    if not j:
        return 3, "", "No such process"
    if j["p"] and j["p"].poll() is None:
        j["p"].terminate()
        try:
            j["p"].wait(20)
        except subprocess.TimeoutExpired:
            j["p"].kill()
    return 0, "", ""


os.makedirs(box, exist_ok=True)
for name in sorted(os.listdir(agents)) if os.path.isdir(agents) else []:      # 登录：装着的都起来
    load(os.path.join(agents, name))
open(os.path.join(home, "launchd.up"), "w").close()
while not off:
    for name in sorted(os.listdir(box)):
        f = os.path.join(box, name)
        if not name.endswith(".json"):
            continue
        with open(f) as fp:
            a = json.load(fp)
        os.unlink(f)
        r = load(a[2]) if a[0] == "bootstrap" else unload(a[1].split("/")[-1]) if a[0] == "bootout" else (0, "", "")
        with open(f + ".out.tmp", "w") as fp:
            json.dump(r, fp)
        os.replace(f + ".out.tmp", f + ".out")
    for j in jobs.values():
        if j["p"] and j["p"].poll() is not None:
            if j["p"].returncode == 0:
                j["p"] = None                 # 正常退出的不拉
            elif time.time() - j["at"] > 2:   # ThrottleInterval，真的是 30 秒
                spawn(j)
    time.sleep(0.05)
for j in jobs.values():
    if j["p"] and j["p"].poll() is None:
        j["p"].kill()
