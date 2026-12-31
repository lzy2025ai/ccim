"""试用环境的入口（#902）：python -P trialrun.py <试用目录> <端口>，PYTHONPATH 指向要试的那份代码。

由验收台（console.py）启动。跑的是某个需求的代码，数据全在试用目录的 home/ 里，和正在用的 ccim 分开。
要试的分支可能是这个文件出现之前拉的，所以隔离都在这里做（导入 ccim 之后替换），不靠分支里的代码配合：
不接飞书和微信、不自动跑定时任务、不连别的电脑，上线、升级这类影响本机的操作一律拒绝。
没有页面开着、一段时间没人用就自己退出。
"""
import os, signal, sys, threading, time

IDLE = 60 * 60
# 会影响这台电脑、或者连到外面的接口：试用里不能用
BLOCK = ("/api/dev/", "/api/upgrade", "/api/peers/", "/api/peer/", "/api/remote/", "/api/connect", "/api/disconnect",
         "/api/agent/connect", "/api/channel/", "/api/bases/", "/api/acp/", "/api/fs/", "/api/start", "/api/stop",
         "/api/restart", "/api/appconn/", "/api/chat/handoff", "/api/diary/dir", "/api/diary/home", "/api/diary/open")


def blocked(path):
    return path.startswith(BLOCK)


class Use:
    """最近一次有人用的时刻；页面开着（推送的长连接还在）就一直算在用。"""
    def __init__(self):
        self.at, self.open, self.lock = time.time(), 0, threading.Lock()

    def enter(self):
        with self.lock:
            self.at, self.open = time.time(), self.open + 1

    def leave(self):
        with self.lock:
            self.at, self.open = time.time(), self.open - 1

    def idle(self):
        with self.lock:
            return 0 if self.open else time.time() - self.at


def guard(make, use):
    """包住平台的请求处理：拦下不能用的接口，记下有没有人在用。"""
    def handler(pf):
        base = make(pf)

        class Handler(base):
            def do_GET(self):
                use.enter()
                try:
                    super().do_GET()
                finally:
                    use.leave()

            def do_POST(self):
                use.enter()
                try:
                    if blocked(self.path.split("?")[0]):
                        self.close_connection = True      # 没读请求体，这个连接不再用
                        return self._send(403, {"error": "试用里不能做这个操作。"})
                    super().do_POST()
                finally:
                    use.leave()
        return Handler
    return handler


def seed(home):
    """第一次启动时放几个样例：两个 Agent、几个对话（「对话」页只列没选 Agent 的，和 Agent 的在它自己那页）、一个群聊。"""
    from ccim import agents, platform, registry
    done = os.path.join(registry.HOME, "seeded")
    if os.path.exists(done):
        return
    a = agents.create(name="开发助手", role="你负责网页开发。现在是试用环境，只在自己的工作目录里动手。")["id"]
    b = agents.create(name="文案助手", role="你负责写文案。现在是试用环境，只在自己的工作目录里动手。")["id"]
    now = time.time()
    logs = platform.Logs(os.path.join(registry.pdir(home), "web"))
    temp = {"temp": {"base": "claude", "dir": None, "model": None, "effort": None}}
    talks = [
        ("w-trial00001", {**temp, "title": "优化登录页"}, [
            ("user", "登录页在手机上有点挤，帮我看看怎么调。"),
            ("answer", "主要是两处：\n\n1. 输入框左右只留了 8 像素，改成 **20 像素**\n2. 登录按钮贴着输入框，中间加 24 像素\n\n"
                       "| 位置 | 现在 | 改成 |\n|---|---|---|\n| 左右边距 | 8 | 20 |\n| 按钮上方 | 6 | 24 |\n\n要我直接改吗？"),
            ("user", "改吧，改完给我看下代码。"),
            ("answer", "改好了，只动了 `login.css`：\n\n```css\n.login-form { padding: 0 20px; }\n.login-form button { margin-top: 24px; }\n```")]),
        ("w-trial00002", {"agent": b, "title": "新品咖啡的介绍"}, [
            ("user", "给新品咖啡「山野晨光」写一句介绍。"),
            ("answer", "海拔 1600 米的晨雾里长大，入口是红枣和蜂蜜的甜。")]),
        ("w-trial00003", {**temp, "title": "图片加载慢", "pin": True}, [
            ("user", "首页图片加载很慢，先帮我查原因，不用改。"),
            ("answer", "原因是首屏一次加载了 32 张原图，共 18 MB。建议先换成缩略图，点开再加载原图。")]),
        ("w-trial00004", {"agent": a, "title": "新品上市小组", "members": [b]}, [
            ("user", "这周把新品页面做出来，页面和文案分头做。"),
            ("answer", "好，我来做页面，文案请 @文案助手 写，写好我放进去。")]),
    ]
    talks.append(("w-trial00005", {"agent": a, "title": "导航栏换个颜色"}, [
        ("user", "导航栏的蓝色太亮了，换个沉一点的。"), ("answer", "换成了 `#2F5A93`，深色模式里用 `#8DB4E8`。")]))
    chats = registry.read_state(home).get("chats") or {}
    for i, (cid, meta, msgs) in enumerate(talks):
        t = now - (i + 1) * 3600
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))
        chats[cid] = {"type": "p2p", "created": stamp, "last_active": stamp, "seen_at": now, **meta}
        for j, (kind, text) in enumerate(msgs):
            logs.append(cid, {"type": kind, "text": text, "at": t - (len(msgs) - j) * 60,
                              **({"state": "done"} if kind == "answer" else {})})
    registry.write_state(home, chats=chats)
    with open(done, "w") as f:
        f.write("1")


def main(root, port):
    root = os.path.realpath(root)
    for k in [k for k in os.environ if k.startswith("CCIM_")]:
        del os.environ[k]
    data = os.path.join(root, "home")
    os.environ["CCIM_HOME"] = data            # 试用里的 Agent 运行 ccim 命令时也用这一份
    from ccim import registry
    registry.HOME, registry.REG = data, os.path.join(data, "registry.json")   # 要在导入别的模块之前：它们导入时就按它算路径
    diary = os.path.join(root, "日记")
    os.makedirs(diary, exist_ok=True)
    os.makedirs(data, exist_ok=True)
    registry.set_global(diary_dir=diary)
    from ccim import cli, devpanel, peers, platform, schedules
    devpanel.enabled = lambda: False
    peers.Peers.start = lambda self: None
    schedules.Schedules.start = lambda self: None
    use = Use()
    platform._handler = guard(platform._handler, use)
    if hasattr(platform, "frame_headers"):    # 嵌在验收台里：端口不同，不算同一个来源
        platform.frame_headers = lambda origins: {
            "Content-Security-Policy": "frame-ancestors 'self' http://127.0.0.1:* http://localhost:*"}
    home, _ = platform.ensure_registered(port)
    registry.update(home, port=port)
    seed(home)

    def watch():
        while use.idle() < IDLE:
            time.sleep(30)
        os.kill(os.getpid(), signal.SIGTERM)
    threading.Thread(target=watch, daemon=True).start()
    cli.run(home, "bg")


if __name__ == "__main__":
    main(sys.argv[1], int(sys.argv[2]))
