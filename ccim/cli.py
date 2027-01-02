"""命令入口。

    ccim                       在当前目录前台运行（第一次会先扫码配对）
    ccim start|stop|restart [项目]   后台常驻 / 关停 / 重启
    ccim list                  所有已配对项目和在线状态
    ccim logs [项目] [-f]       查看日志
    ccim web                   在浏览器里打开控制台
    ccim config [项目] 键=值     group=owner|all、model=、effort=
    ccim unpair [项目]          解除配对
"""
import argparse, asyncio, logging, os, re, signal, sys, threading, time

from . import asks, daemon, drain, handoff, registry, runtime
from .channels import NAMES, load, send_once

CAPS = ["handoff", "safe-restart", "ask", "weixin-handoff", drain.CAP]   # 这个版本的 ccim 进程支持的功能；handoff 据此判断正在运行的是不是旧版本
EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max", "ultra")   # minimal、ultra 只有 Codex 有；持续工作不当默认设置（#1049）
GLOBAL_KEYS = ("model", "effort", "codex_model", "codex_effort")
KEEP_KEY = "keep_turns"                       # 平台重启时哪些 Agent 的对话不断（#1151）
CONFIG_KEYS = {"group": ("owner", "all"), "model": None, "effort": EFFORTS, "codex_model": None, "codex_effort": EFFORTS,
               "reaction": None, "runtime": ("dev", "stable"), "agent": registry.BASES}


# ---------- 运行 ----------

def _logging(mode):
    fmt = "%(asctime)s %(message)s" if mode == "fg" else "%(asctime)s %(levelname)s %(name)s %(message)s"
    logging.basicConfig(level=logging.INFO, format=fmt, datefmt="%m-%d %H:%M:%S", stream=sys.stdout, force=True)
    for noisy in ("httpx", "claude_agent_sdk", "Lark"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("Lark").propagate = False   # 飞书 SDK 自己会打一遍，别再转给根日志重复打


RESUME_GAP = 5                                # 被打断的对话一个个错开唤醒（#644）


async def _after_restart(path, channel, bridge, log, gate=None):
    """重启好了：打断的接着做，交接时收下的消息接着处理，发起重启的对话说一声。微信主动发的消息可能被丢，只处理收下的。"""
    try:
        cut = [] if (registry.get(path) or {}).get("kind") == "weixin" else (registry.read_state(path).get("restart_cut") or {}).get("chats") or []
        if gate:
            gate.resuming, gate.cut = bool(cut), set(cut)
        try:
            bridge.take_held(skip=cut)        # 没被打断的对话：马上处理（#1170）
        except Exception:
            log.exception("重启前收下的消息没接上")
        chats = registry.read_state(path).get("chats") or {}
        mail = [x for x in cut if (chats.get(x) or {}).get("handover")]      # 还收着消息的先来、不错开：用户这时新说的不能跑到前面
        for i, cid in enumerate(mail + [x for x in cut if x not in mail]):    # 被重启打断的：接着做（#644）。话真的交过去了才从名单里划掉（Gate.resumed），中途又重启了剩下的还在
            if i >= max(len(mail), 1):
                await asyncio.sleep(RESUME_GAP)
            while gate and gate.closed:       # 又要重启了：没轮到的留给下次
                await asyncio.sleep(0.2)
            try:
                try:
                    woke = await bridge.resume_cut(cid)
                finally:
                    bridge.take_held(only=cid)
                if not woke:                  # 已经有人接着聊了、对话删掉了
                    gate.resumed(cid) if gate else drain.uncut(path, cid)
            except Exception:
                gate.resumed(cid) if gate else drain.uncut(path, cid)
                log.warning("没能接着做（%s）", cid, exc_info=True)
                try:
                    await channel.send_text(getattr(channel, "outer", lambda c: c)(cid), "上一轮被 ccim 重启打断了，没做完。要接着做就跟它说一声。")
                except Exception:
                    pass
        if gate:
            gate.resuming = False
        if (registry.get(path) or {}).get("kind") == "weixin":
            return
        _, notes = await asyncio.to_thread(runtime.after_restart_note, path, (lambda: gate.exiting) if gate else None)
        for cid, text in notes:
            try:
                await channel.send_text(getattr(channel, "outer", lambda c: c)(cid), text)
            except Exception:
                log.warning("重启后的说明没发出去（%s）", cid, exc_info=True)
    except Exception:
        log.exception("重启后的说明出错")
    finally:
        if gate:
            gate.resuming = False


def _preload(log):
    """把 ccim 自己的模块都先导入好：等着重启的时候代码可能已经换了（别的进程先重启），用到时再导入就是新旧混着跑（#1170）。"""
    import importlib, pkgutil
    from . import __path__ as where
    for m in pkgutil.walk_packages(where, "ccim."):
        if m.name.startswith("ccim.channels.") or m.name[5:] in ("__main__", "keeper", "mcpstdio", "voice_worker", "hubserver"):
            # 别的渠道的（带着很大的依赖）、单独当脚本跑的
            continue
        try:
            importlib.import_module(m.name)
        except Exception as e:
            log.debug("没能先导入 %s：%s", m.name, e)
        time.sleep(0.02)                      # 让着点主循环


async def _adopt(path, bridge, kept, log):
    """接回留给托管进程的会话（#1151）。kept：上次停的时候说好会接的；没接上的和被重启打断的一样，唤醒它接着做。
    接上了的不能再唤醒（执行重启的可能是旧版本，把它们也记成了被打断的）。"""
    taken = set()
    try:
        taken = await bridge.adopt()
    except Exception:
        log.exception("接回重启前的会话出错")
    cut = (registry.read_state(path).get("restart_cut") or {}).get("chats") or []
    want = [x for x in dict.fromkeys(cut + kept) if x not in taken]
    if want != cut:
        registry.write_state(path, restart_cut={"at": registry.now(), "chats": want} if want else None)


async def _note(channel, cid, text, log, path=None):
    try:
        if cid == runtime.OWNER:              # Agent 主动通知主人（#463）：发到主人的私聊
            owner = (registry.get(path) or {}).get("owner_open_id") if path else None
            if not owner:
                log.warning("还没认主人，通知没发出去")
                return
            await channel.send_to_user(owner, text)
        else:
            await channel.send_text(cid, text)
    except Exception:
        log.warning("回报没发出去（%s）", cid, exc_info=True)


async def _serve(path, entry, secret, mode):
    from .bridge import Bridge
    log = logging.getLogger("ccim")
    if entry.get("kind") == "weixin":
        from .weixin_hub import Hub
        bridge = Hub(path, entry)
    elif entry.get("kind") == "platform":
        from .platform import Platform
        bridge = Platform(path, entry)
    else:
        bridge = Bridge(path, entry)
        bridge.reload = lambda: registry.get(path)
    channel = load(entry["channel"])(path, entry, secret, bridge.handlers())
    bridge.attach(channel)
    gate = drain.Gate(path, bridge)
    runtime.note_callers(path), runtime.note_busy(path)      # 这次重启是谁发起的、打断了谁
    chats, kept = registry.read_state(path).get("chats"), []
    if entry.get("kind") == "weixin":         # 一个微信号管好几个项目，多一层
        stale = [c for per in (chats or {}).values() for c in (per or {}).values() if isinstance(c, dict) and c.get("busy")]
        for c in stale:
            c.update(busy=False, asked=None, since=None, steps=[])
        if stale:
            registry.write_state(path, chats=chats)
    elif isinstance(chats, dict) and any(isinstance(c, dict) and c.get("busy") for c in chats.values()):
        for c in chats.values():              # 上次退出时正在干活的对话：新进程里它们都没在干活（#136，不清掉的话重启前会一直等它们）
            if isinstance(c, dict) and c.get("busy"):
                if c.pop("kept", None):       # 留给托管进程接着做的（#1151）
                    kept += [cid for cid, x in chats.items() if x is c]
                c.update(busy=False, asked=None, since=None, steps=[])
        registry.write_state(path, chats=chats)
    if hasattr(bridge, "adopt"):
        if isinstance(chats, dict):
            words = [cid for cid, c in chats.items() if isinstance(c, dict) and c.get("unsent")]   # 退出时还没交给 Agent 的话（#644）
            if words and registry.read_state(path).get("quit"):      # 用户自己关停的：不替他接着做
                for cid in words:
                    chats[cid].pop("unsent")
                registry.write_state(path, chats=chats)
            else:
                kept += [cid for cid in words if cid not in kept]
        await _adopt(path, bridge, kept, log)
    registry.write_state(path, pid=os.getpid(), mode=mode, started=registry.now(), online=False, error=None, quit=None,
                         caps=CAPS, python=sys.executable)
    try:
        await channel.start()
    except Exception as e:
        registry.write_state(path, pid=None, error=str(e), error_at=registry.now())
        raise SystemExit(f"启动失败：{e}")
    registry.write_state(path, online=True, heartbeat=registry.now())
    name = entry.get("bot_name") or "机器人"
    end = "。按 Ctrl+C 退出。" if mode == "fg" else "。"
    if channel.cards:
        log.info("已连上%s：在%s里找「%s」发消息就行%s", channel.label, channel.label, name, end)
    else:
        log.info("已连上%s：在%s里给它发消息就行%s", channel.label, channel.label, end)
    if entry.get("claim_code"):
        log.info("先在飞书里私聊「%s」，发送 %s 认领这个机器人。", name, entry["claim_code"])
    threading.Thread(target=_preload, args=(log,), daemon=True).start()
    after = asyncio.create_task(_after_restart(path, channel, bridge, log, gate))   # 重启前没做完的对话、发起重启的对话：说一声（#136）
    watch = asyncio.create_task(gate.loop())  # 有人要重启时，由主循环自己回答能不能停（#1170）

    stop = asyncio.Event()
    gate.stop = stop.set                      # 被认领了就自己退出，不等别人来停：认领它的进程没了也一样
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        tick = 0
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), 1)
            except asyncio.TimeoutError:
                tick += 1
                if gate.closed:               # 正要重启：派来的任务、转接、要发的话都在文件里，起来后再取（#1170）
                    continue
                for task in asks.take(path):  # agent 派的任务（ccim ask）
                    bridge.ask(task)
                for cid, text in runtime.take_notes(path):   # 后台做完的事回报给发起的对话（#146）
                    asyncio.create_task(_note(channel, cid, text, log, path))
                req = handoff.take(path)      # Claude Code 那边要把对话转过来（ccim handoff）
                if req:
                    try:
                        res = await bridge.handoff(req)
                    except Exception as e:
                        log.exception("转接失败")
                        res = {"ok": False, "error": str(e)}
                    handoff.done(path, req, **res)
                if tick % 30 == 0:
                    registry.write_state(path, online=channel.connected(), heartbeat=registry.now(),
                                         error=channel.error, **({"error_at": registry.now()} if channel.error else {}))
    finally:
        log.info("正在退出…")
        watch.cancel(), after.cancel()
        gate.exiting = True
        try:
            gate.tick()                       # 刚被认领马上就来停了，主循环可能还没看到：现在看一眼，来的消息好存
        except Exception:
            log.exception("看能不能重启出错")
        if entry.get("kind") != "platform":   # 正在收的消息先收完（网页平台停对话要几秒，它自己在最后收）
            await drain.seal(path)
        await bridge.shutdown()
        await channel.stop()
        await drain.seal(path)                # 停对话的那几秒里又来的消息也存好
        registry.write_state(path, online=False, pid=None)


def run(path, mode):
    entry = registry.get(path)
    if not entry:
        raise SystemExit(f"{path} 还没配对")
    secret = registry.get_secret(entry["app_id"]) if entry.get("app_id") else None
    _logging(mode)
    for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):   # 在 Claude Code 的终端里启动时，别让子进程以为自己是嵌套会话
        os.environ.pop(k, None)
    os.chdir(path)
    if not daemon.ours() and mode != "fg":    # 后台的只由启动器起（#1170）：不是它起的（旧的托管配置）就变成它，由它来起
        daemon.adopt(path, entry["channel"], mode)
    lock = daemon.run_lock(path)              # noqa: F841  活着就一直拿着，同一时间只有一个在跑
    os.environ["CCIM_PROCESS"] = os.path.realpath(path)   # 子进程（Agent 跑的命令）知道自己在哪个 ccim 进程里（#70）
    asyncio.run(_serve(path, entry, secret, mode))


def pair(path, channel, **kw):
    print(f"把「{os.path.basename(path)}」接入{NAMES[channel]}。")
    entry = load(channel).pair(path, **kw)
    secret = entry.pop("secret")
    registry.set_secret(entry["app_id"], secret)
    entry.update(paired_at=registry.now())
    registry.put(path, entry)
    print(f"\n配对好了：机器人「{entry.get('bot_name') or entry['app_id']}」。")
    return entry


# ---------- 子命令 ----------

def _weixin_only(project):
    """只接了微信的项目（登记在微信号下面，没有自己的登记）：返回路径，不是返回 None。"""
    from . import weixin_hub
    all_ = {p for _, e in weixin_hub.hubs() for p in (e.get("projects") or {})}
    p = os.path.realpath(os.path.expanduser(project or os.getcwd()))
    if p in all_:
        return p
    hits = [x for x in all_ if os.path.basename(x) == project]
    return hits[0] if project and len(hits) == 1 else None


def _need(project, single_ok=False, weixin_ok=False):
    """weixin_ok：只接了微信的项目也行，这时返回的条目是空的。"""
    path, entry = registry.find(project)
    data = registry.all_projects()
    if not entry and project is None and single_ok and len(data) == 1:   # 只配对过一个项目时，不写也能找到
        path, entry = next(iter(data.items()))
    if not entry and _weixin_only(project):
        from . import weixin_hub
        path = _weixin_only(project)
        if weixin_ok:
            return path, {}
        names = "、".join(e.get("bot_name") for _, e in weixin_hub.hubs_of(path))
        raise SystemExit(f"「{os.path.basename(path)}」只接了微信，由微信「{names}」负责：开关、重启、看日志用 ccim start / stop / "
                         f"restart / logs 加上微信号的名字。")
    if not entry:
        if project:
            raise SystemExit(f"找不到「{project}」。用 ccim list 看看已配对的项目。")
        raise SystemExit("当前目录还没配对。先在项目目录里运行 ccim，或者写上项目名、机器人名。")
    return path, entry


AGENT_NAMES = registry.BASE_NAMES


def _apply_agent(path, agent):
    """--agent：换这个项目用的助手。返回是否换了。两边的对话分开记，切回来还能接着原来的聊。"""
    entry = registry.get(path)
    if not agent or (entry.get("agent") or "claude") == agent:
        return False
    registry.update(path, agent=None if agent == "claude" else agent)
    from . import agents
    agents.absorb(path, agent=agent)
    print(f"「{os.path.basename(path)}」改用 {AGENT_NAMES[agent]}。")
    desc = runtime.which(path, registry.get(path))[1]
    if agent == "codex" and desc.startswith("稳定版 ") and desc.split()[1] < "0.8":
        print(f"它跑的{desc}还不支持 Codex，先改用开发版运行。")
        registry.update(path, runtime="dev")
    return True


def add_weixin(path, name, agent, model=None, effort=None, show=None):
    """ccim --weixin：扫码，扫的哪个微信就加到哪个（已经登录过的不会重复登录）。
    ccim --weixin 名字：不扫码，直接加到这个已登录的微信号；还没有这个名字就扫码登录一个新的。"""
    from . import weixin_hub
    hub, e = weixin_hub.find(name) if name else (None, None)
    if not hub:
        if name:
            print(f"还没有叫「{name}」的微信号，扫码登录一个。")
        hub, e, existed, changed = weixin_hub.login(name, show=show)
        if existed and changed and daemon.running(hub):   # 重新扫码后旧的登录凭证马上失效，后台进程要换上新的
            print("重启一下这个微信，用上新的登录…", flush=True)
            drain.cancel(hub)
            daemon.stop(hub)
        if name and existed and e.get("bot_name") != name:   # 想登录新的号，却拿已经登录过的微信扫了
            if e.get("projects"):
                weixin_hub.ensure_running(hub)
            raise SystemExit(f"扫码的是已经登录过的微信「{e['bot_name']}」，不是新的微信，「{os.path.basename(path)}」没有加进去。\n"
                             f"要登录「{name}」，用另一个微信扫码：ccim --weixin {name}")
    else:
        changed = False
    pname = os.path.basename(path)
    already = path in (e.get("projects") or {})
    weixin_hub.add_project(hub, path, agent=None if agent == "claude" else agent, model=model, effort=effort)
    switched = False
    if changed and not already:
        # 重新扫过码，发不了提醒：直接切到新项目，用户在微信里发下一条消息时先告诉他
        old = registry.read_state(hub).get("current")
        if old and old != path and os.path.realpath(old) in (registry.get(hub).get("projects") or {}):
            back = os.path.basename(old)
            registry.write_state(hub, current=path, notice=f"已切到新加的项目「{pname}」，要回到「{back}」发 /项目 {back}")
            switched = True
    weixin_hub.ensure_running(hub)
    n = len(registry.get(hub).get("projects") or {})
    print(f"「{pname}」{'本来就在' if already else '已加到'}微信「{e['bot_name']}」里。" +
          ("微信里已经切到它，直接发消息就行。" if switched else "直接在微信里给它发消息就行。" if n == 1
           else f"在微信里发 /项目 {pname} 切过去。"))
    # 刚重新扫过码的话不发：换了登录后，用户在微信里发消息之前，机器人主动发的消息微信会丢掉
    if n > 1 and not already and not changed:
        try:
            asyncio.run(send_once(hub, registry.get(hub), f"新加了项目「{pname}」，发 /项目 {pname} 切过去。"))
        except BaseException as err:
            print(f"（没能在微信里提醒：{err}）")


def _check_dir(path, yes):
    """接入前看看这个目录合不合适：根目录不行；主目录要确认（--yes 跳过；不在终端里又没加 --yes 就不接）。"""
    if path == "/":
        raise SystemExit("这里是根目录，先 cd 到项目目录再运行。")
    if path != os.path.realpath(os.path.expanduser("~")) or registry.get(path) or _weixin_only(path) or yes:
        return
    if not sys.stdin.isatty():
        raise SystemExit("这里是用户主目录，Claude 能读写你所有的文件。确定要接入的话加上 --yes；接某个项目的话先 cd 到项目目录。")
    if input("这里是用户主目录，Claude 能读写你所有的文件。确定要接入吗？(y/N)：").strip().lower() != "y":
        raise SystemExit("没有接入。要接某个项目的话，先 cd 到项目目录再运行。")


def cmd_default(args):
    path = os.path.realpath(os.getcwd())
    _check_dir(path, args.yes)
    if args.weixin is not None:
        return add_weixin(path, args.weixin or None, args.agent, args.model, args.effort)
    entry = registry.get(path) or pair(path, args.channel or "feishu")
    _apply_agent(path, args.agent)
    _apply_settings(path, args)
    entry = registry.get(path)
    r = daemon.running(path)
    if r:
        where = {"bg": "后台", "always": "后台常驻"}.get(r[1], "另一个终端")
        raise SystemExit(f"它已经在{where}运行了（进程 {r[0]}）。要在这里前台运行，先 ccim stop。")
    run(path, "fg")


def cmd_run(args):
    run(os.path.realpath(args.path), args.mode)


def _apply_settings(path, args):
    """--model / --effort：等于先 ccim config 再启动。返回是否改了。"""
    changes = {k: getattr(args, k, None) for k in GLOBAL_KEYS if getattr(args, k, None)}
    entry = registry.get(path)
    if not changes or all(entry.get(k) == v for k, v in changes.items()):
        return False
    registry.update(path, **changes)
    from . import agents
    agents.absorb(path, **changes)
    print(f"「{os.path.basename(path)}」默认用 " + "、".join(f"{k}={v}" for k, v in changes.items()) + "。")
    return True


def cmd_start(args):
    if args.project is None and not registry.find(None)[1] and not _weixin_only(None):
        path = os.path.realpath(os.getcwd())     # 还没配对：先扫码配对，配好直接后台运行
        _check_dir(path, args.yes)
        pair(path, "feishu")
    path, entry = _need(args.project)
    name = os.path.basename(path)
    r = daemon.running(path)
    changed = _apply_settings(path, args) if entry.get("kind") != "weixin" else False
    if args.use:
        runtime.use_stable(path, args.use)
        args.always = args.always or daemon.is_always(path)
        drain.cancel(path)
        if not r and daemon.launching(path):  # 正在反复试着起来的那个也停掉
            daemon.stop(path)
        changed = True
    if (_apply_agent(path, args.agent) or changed) and r:      # 换了助手、模型、版本：正在运行的要重启才生效
        if r[1] == "fg":
            raise SystemExit(f"「{name}」正在另一个终端前台运行，先在那里按 Ctrl+C 停掉，再运行一次。")
        drain.cancel(path)
        daemon.stop(path)
        r = None
    if args.always:
        if daemon.is_always(path) and r:
            print(f"「{name}」已经是常驻的了（进程 {r[0]}）。")
            return
        if r and r[1] == "fg":
            raise SystemExit(f"「{name}」正在另一个终端前台运行，先在那里按 Ctrl+C 停掉。")
        if r:
            drain.cancel(path)
            daemon.stop(path)
        pid = daemon.start_always(path, entry["channel"])
        if daemon.is_always(path):
            boot = "开机登录后" if sys.platform == "darwin" else "开机后"
            print(f"「{name}」已常驻（进程 {pid}）：{boot}自动启动，意外退出会自动重启。ccim stop 关停并取消常驻。")
        else:
            print(f"「{name}」已在后台运行（进程 {pid}），ccim stop 关停。")
        return
    if r:
        print(f"「{name}」已经在运行了（进程 {r[0]}）。")
        return
    pid = daemon.start_background(path, entry["channel"])
    print(f"「{name}」已在后台运行（进程 {pid}）。关掉终端也不影响，ccim stop 关停。想开机自启、崩溃自动重启，用 ccim start --always。")


def cmd_stop(args):
    path, _ = _need(args.project)
    name = os.path.basename(path)
    always = daemon.is_always(path)
    drain.cancel(path)                        # 在等着重启的也不重启了
    registry.write_state(path, quit=True)     # 是关停不是重启：正在干活的对话也停下（#1151）
    if daemon.stop(path):
        print(f"「{name}」已关停" + ("，也不再常驻。" if always else "。"))
    else:
        print(f"「{name}」本来就没在运行。")


def cmd_restart(args):
    path, entry = _need(args.project)
    _apply_agent(path, args.agent)
    if entry.get("kind") != "weixin":
        _apply_settings(path, args)
    if args.cancel:
        print("不重启了。" if drain.cancel(path) else "现在没有在等的重启。")
        return
    if args.kill:
        r = runtime.kill(path)
        if not r["ok"] and not r.get("online"):
            raise SystemExit(r["msg"])
        return print(r["msg"])
    name = runtime.proc_label(path)
    proc, chat = os.environ.get("CCIM_PROCESS"), os.environ.get("CCIM_CHAT")
    if args.safe or runtime.inside(path) or chat:   # 在 ccim 的对话里：停掉它自己会连带停掉这条命令（#70），别的可能要等很久，都不在这里等
        runtime.schedule_restart(path, delay=args.delay, now=args.now, label="重启",
                                 caller={"process": proc, "chat": chat} if proc and chat else None)
        when = "马上重启，正在做的对话会被打断，起来后接着做" if args.now else \
            "等手头的对话都做完就重启（这一轮先收尾）" if runtime.inside(path) else "等手头的对话都做完就重启"
        where = "好了在这个对话里说" if proc and chat else f"结果发到{NAMES[entry['channel']]}"
        print(f"{name}{when}；新版本起不来会用稳定版顶上，{where}。")
        return
    a = runtime.schedule_restart(path, delay=0, now=args.now, notify=False, fg=True)
    r = runtime.follow(path, a["id"])
    if r is None:
        print(f"{name}在后台接着等，手头的对话做完就重启。不重启了：ccim restart --cancel {os.path.basename(path)}")
    elif r["ok"]:
        print(r["msg"])
    else:
        raise SystemExit(r["msg"])


def _state_text(path):
    r = daemon.running(path)
    s = registry.read_state(path)
    if r and s.get("error"):
        return "出错：" + s["error"], s, r
    how = {"bg": "（后台）", "always": "（常驻）"}.get(r[1], "（前台）") if r else ""
    state = ("在线" if s.get("online") else "连接中") + how if r else (
        "离线（等待自动重启）" if daemon.is_always(path) else "离线")
    wait = drain.load(path) if r else None
    if wait:
        state += "，要重启但它没有响应（ccim restart --now 不等了直接停）" if drain.problem(path, wait) else f"，等 {len(drain.rows_of(path, wait))} 个对话做完就重启"
    return state, s, r


def cmd_list(args):
    data = registry.all_projects()
    if not data:
        print("还没有配对过的项目。在项目目录里运行 ccim 开始。")
        return
    rows = [("项目", "渠道", "机器人", "状态", "版本", "路径")]
    for path, e in sorted(data.items(), key=lambda kv: (kv[1].get("kind") == "weixin", kv[0])):
        state, s, r = _state_text(path)
        ver = (runtime.describe(s.get("python")) + ("（顶替中）" if s.get("fallback") else "")) if r else ""
        if e.get("kind") == "platform":
            rows.append(("智能体平台", "网页", f"127.0.0.1:{s.get('port') or e.get('port')}", state, ver, ""))
            continue
        if e.get("kind") == "weixin":
            names = "、".join(os.path.basename(p) for p in e.get("projects") or {}) or "（还没有项目）"
            rows.append((names, "微信", e.get("bot_name", ""), state, ver, ""))
            continue
        rows.append((os.path.basename(path), NAMES.get(e.get("channel"), e.get("channel", "")),
                     (e.get("bot_name") or e.get("app_id", "")) + ("（Codex）" if e.get("agent") == "codex" else ""), state,
                     ver, path))
    width = lambda s: sum(2 if ord(c) > 0x2e80 else 1 for c in s)
    cols = [max(width(r[i]) for r in rows) for i in range(5)]
    for r in rows:
        print(("  ".join(r[i] + " " * (cols[i] - width(r[i])) for i in range(5)) + "  " + r[5]).rstrip())


def _codex_effective(path, model=None, effort=None):
    from .codex import defaults
    m, e = defaults(path)
    return model or m or "默认", effort or e or "默认", bool(model), bool(effort)


def _print_rows(rows):
    width = lambda t: sum(2 if ord(c) > 0x2e80 else 1 for c in t)
    pad = max(width(k) for k, _ in rows)
    for k, v in rows:
        print(f"{k}{' ' * (pad - width(k))}  {v}")


def _show_hub(path, e):
    state, s, r = _state_text(path)
    cur = s.get("current")
    projects = list(e.get("projects") or {})
    _print_rows([
        ("微信号", e.get("bot_name", "")),
        ("状态", state + (f"，进程 {r[0]}，{s.get('started', '')} 启动" if r else "")),
        ("版本", (runtime.describe(s.get("python")) if r else "") + f"　设置：{runtime.which(path, e)[1]}"),
        ("项目", "、".join(os.path.basename(p) + ("（当前）" if p == cur else "") for p in projects) or "还没有，到项目目录里运行 ccim --weixin"),
        ("登录时间", e.get("paired_at", "")),
    ])


def cmd_show(args):
    from . import weixin_hub
    path, e = _need(args.project, single_ok=True, weixin_ok=True)
    if e.get("kind") == "weixin":
        return _show_hub(path, e)
    hubs = weixin_hub.hubs_of(path)
    settings = {k: v for _, h in hubs[:1] for k, v in ((h.get("projects") or {}).get(path) or {}).items()} if not e else e
    codex = settings.get("agent") == "codex"
    eff = _codex_effective if codex else registry.effective
    g = registry.global_config()
    px = "codex_" if codex else ""                 # 全局默认 Claude Code、Codex 各一套
    settings = dict(settings, model=settings.get("model") or g.get(px + "model"), effort=settings.get("effort") or g.get(px + "effort"))
    default_model, default_effort, m_set, e_set = eff(path, settings.get("model"), settings.get("effort"))
    follow = "（跟随 Codex 设置）" if codex else "（跟随 Claude Code 设置）"
    rows = [("项目", os.path.basename(path)), ("路径", path)]
    if e:
        state, s, r = _state_text(path)
        rows += [
            ("机器人", f"{e.get('bot_name') or e.get('app_id')}（{NAMES.get(e.get('channel'), e.get('channel'))}）"),
            ("状态", state + (f"，进程 {r[0]}，{s.get('started', '')} 启动" if r else "")),
            ("版本", (runtime.describe(s.get("python")) + ("（新版本没起来，暂时顶替）" if s.get("fallback") else "")
                      if r else "") + f"　设置：{runtime.which(path, e)[1]}"),
            ("群聊", "所有人 @ 都响应" if e.get("group") == "all" else "只响应主人"),
        ]
    if hubs:
        rows.append(("微信", "、".join(f"「{h.get('bot_name')}」（{_state_text(hp)[0]}）" for hp, h in hubs)))
    rows += [
        ("助手", "Codex" if codex else "Claude Code"),
        ("模型", default_model + ("" if m_set else follow)),
        ("思考深度", default_effort + ("" if e_set else follow)),
    ]
    if e:
        rows += [("收到消息表情", e.get("reaction") or "OnIt（默认）"), ("配对时间", e.get("paired_at", ""))]
    if e.get("claim_code"):
        rows.append(("待认领", f"在{NAMES[e['channel']]}里私聊机器人发送 {e['claim_code']}"))
    _print_rows(rows)

    chats = registry.all_chats(path)
    if not chats:
        print("\n还没有聊过天。")
        return
    print(f"\n对话（{len(chats)} 个）")
    width = lambda t: sum(2 if ord(c) > 0x2e80 else 1 for c in t)
    kinds = {"p2p": "私聊", "group": "群聊"}
    lines = []
    for where, key, c in sorted(chats, key=lambda x: x[2].get("last_active", ""), reverse=True):
        kind = where + kinds.get(c.get("type"), "聊天") + ("·话题" if "|" in key else "")
        title = f"{kind}「{c['name']}」" if c.get("name") else kind
        model, effort, _, _ = eff(path, c.get("model") or settings.get("model"), c.get("effort") or settings.get("effort"))
        custom = "（本聊天单独设置）" if c.get("model") or c.get("effort") else ""
        sid = (c.get("codex_session_id" if codex else "session_id") or "")[:8] or "新对话"
        lines.append((title, f"{model} · {effort}{custom}", sid, c.get("last_active") or "—"))
    w = [max(width(l[i]) for l in lines) for i in range(3)]
    for l in lines:
        print("  " + "  ".join(l[i] + " " * (w[i] - width(l[i])) for i in range(3)) + f"  最近 {l[3]}")
    print(f"\n在终端里接着聊：ccim resume {os.path.basename(path)} 对话编号")


def cmd_resume(args):
    """在终端里接着飞书里的某个对话聊。飞书那边还开着这个对话时，终端里另开一个分支，免得两边同时往一个对话里写。"""
    import shutil
    project, prefix = args.project, args.session
    if project and not prefix and re.fullmatch(r"[0-9a-f]{4,}(-[0-9a-f-]*)?", project) and not registry.find(project)[1]:
        project, prefix = None, project               # 只写了对话编号
    path, e = _need(project, single_ok=True, weixin_ok=True)
    if e.get("agent") == "codex":
        raise SystemExit("这个项目用的是 Codex，在终端里用 codex resume 接着聊。")
    if e.get("agent") == "dsh" or e.get("agent") in registry.ACP_BASES:
        raise SystemExit(f"这个项目用的是 {registry.base_name(e.get('agent'))}，没有这个功能。")
    found = [(w, c) for w, _, c in registry.all_chats(path)
             if c.get("session_id") and c["session_id"].startswith(prefix or "")]
    if not found:
        raise SystemExit(f"找不到编号以 {prefix} 开头的对话。用 ccim show 看看有哪些。" if prefix
                         else "这个项目还没有对话。")
    if prefix and len(found) > 1:
        raise SystemExit(f"编号 {prefix} 对应了 {len(found)} 个对话，多写几位。")
    where, chat = max(found, key=lambda kv: kv[1].get("last_active", ""))   # 没写编号就接最近聊过的
    sid = chat["session_id"]
    live = bool(chat.get("live"))
    claude = shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
    argv = [claude, "--resume", sid] + (["--fork-session"] if live or args.fork else [])
    if live:
        print(f"这个对话在{where}那边还开着，终端里接着聊会另开一个分支：之前的内容都在，之后两边各聊各的。")
    print(f"在「{os.path.basename(path)}」里接着对话 {sid[:8]}…")
    os.chdir(path)
    for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
        os.environ.pop(k, None)
    os.execv(argv[0], argv)


def cmd_handoff(args):
    """在 Claude Code 的对话里运行：把这个对话转到飞书私聊接着聊。"""
    sid = args.session or os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not sid:
        raise SystemExit("要在 Claude Code 的对话里运行（或者写上对话编号）。")
    info = handoff.read(sid, os.getcwd())
    if not info:
        raise SystemExit(f"找不到对话 {sid[:8]} 的记录。")
    path = os.path.realpath(info["cwd"] or os.getcwd())
    if not registry.get(path) and _weixin_only(path):
        raise SystemExit("这个项目只接了微信，还不能从这里转过去。可以在微信里发 /resume 接上这个对话。")
    entry = registry.get(path) or pair(path, "feishu", show=lambda url: handoff.show_qr_page(path, url),
                                       interactive=False)
    name = os.path.basename(path)
    r = daemon.running(path)
    if r and "handoff" not in (registry.read_state(path).get("caps") or []):
        if r[1] == "fg":
            raise SystemExit(f"「{name}」正在一个终端里前台运行，而且是旧版本。先在那个终端按 Ctrl+C 停掉，再转接。")
        print(f"「{name}」正在运行的 ccim 是旧版本，重启一下…", flush=True)
        if daemon.is_always(path):
            drain.cancel(path)
            daemon.stop(path)
            daemon.start_always(path, entry["channel"])
        else:
            drain.cancel(path)
            daemon.stop(path)
            daemon.start_background(path, entry["channel"])
    elif not r:
        print(f"「{name}」的 ccim 没在运行，先在后台启动…", flush=True)
        daemon.start_background(path, entry["channel"])
    effort = os.environ.get("CLAUDE_EFFORT") if not args.session else None
    res = handoff.request(path, {"session_id": sid, "at": info["at"], "title": info["title"],
                                 "last_reply": info["last_reply"], "model": info["model"], "effort": effort})
    if not res.get("ok"):
        raise SystemExit(f"没转过去：{res.get('error')}")
    name = entry.get("bot_name") or "机器人"
    label = NAMES[entry["channel"]]
    print(f"已转到{label}：「{name}」给你发了一条消息，点开就能接着聊。")
    if entry["channel"] != "feishu":
        return
    print("在电脑上打开飞书，或者用手机扫这个码：")
    from .channels.feishu import _print_qr
    link = handoff.open_link(entry)
    _print_qr(link)
    print(link)


def cmd_handback(args):
    """在当初转出去的那个 Claude Code 对话里运行：把飞书那边聊过的内容整理出来，接回这里。"""
    sid = args.session or os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not sid:
        raise SystemExit("要在当初转出去的那个 Claude Code 对话里运行（或者写上对话编号）。")
    info = handoff.read(sid, os.getcwd())
    path = os.path.realpath((info or {}).get("cwd") or os.getcwd())
    entry = registry.get(path)
    chat_id, rec = handoff.find_branch(path, sid) if entry else (None, None)
    if not rec:
        raise SystemExit("这个对话没有转到过飞书或微信。")
    label = NAMES[entry["channel"]]
    ts, pending = handoff.pull_feishu(path, sid)
    if ts:
        print(f"{label}那边有 {len(ts)} 轮还没带过来，内容如下：\n")
        print(handoff.render(ts))
    elif not pending:
        print(f"{label}那边没有新内容，直接在这里接着聊就行。")
    if pending:
        print(("\n" if ts else "") + f"{label}那边还有一轮正在回复，等它答完再运行一次 ccim handback 带过来。")
    if not ts:
        return
    try:
        asyncio.run(send_once(path, entry, "已回到电脑上接着聊了，这边聊过的内容已经带过去。", chat_id))
    except Exception as e:
        print(f"\n（没能在{label}里发提醒：{e}）")



def cmd_safe_restart_run(args):
    quiet = bool(os.environ.get("CCIM_RESTART_QUIET"))      # ccim try：成功不通知，出问题照样在飞书、微信里说
    os.environ.pop("PYTHONPATH", None)        # 只给自己用的（runtime._runner），不能带给要启动的进程
    r = runtime.safe_restart(os.path.realpath(args.path), delay=args.delay, target=args.target, notify=not quiet, asked=args.asked)
    sys.exit(0 if not r or r["ok"] else 1)


def cmd_promote(args):
    if os.environ.get("CCIM_PROCESS") and os.environ.get("CCIM_CHAT") and not args.wait:   # 在 ccim 的对话里：后台做（#146）
        runtime.start_promote()
        print("已经在后台升级 ccim：装好新版本后，在跑的机器人各自等手头的活做完再重启。做完会在这个对话里说结果，不用等，接着做别的。")
        return
    label, results = runtime.promote()
    for line in results:
        print(line)
    if not results:
        print("没有跑稳定版的项目。")


def cmd_ship(args):
    """上线 ccim 的需求（#230）：和网页开发页的「上线」一样，先检查，能合的按顺序合并，最后更新开发机。"""
    import time
    prs = [int(x.lstrip("#")) for x in args.prs]
    c = _platform_api("/api/dev/check", {"prs": prs})
    items = c.get("items") or []
    for n in c.get("merged") or []:
        print(f"#{n} 已经合并过了")
    bad = [it for it in items if it.get("problem")]
    for it in bad:
        print(f"#{it.get('issue') or it['pr']} {it['title']}：{it['problem']}")
    if bad:
        raise SystemExit("有合不了的，一个都没动。处理好再运行（冲突：在它的工作目录里 rebase 到最新的 main、推上去）。")
    if not items:
        raise SystemExit("没有要上线的。")
    if getattr(args, "auto", False):          # Agent 自己上线（#862）：范围、测试过了才合
        from . import devpanel
        if len(items) != 1:
            raise SystemExit("--auto 一次只上一个需求。")
        it = items[0]
        sc = devpanel.auto_scope(it["head"])
        if sc["problems"]:
            raise SystemExit("不能直接上线，照旧等用户验收：\n" + "\n".join("- " + x for x in sc["problems"]))
        print(f"改了 {sc['lines']} 行代码，跑测试：" + "、".join(sc["tests"]), flush=True)
        ok, out = devpanel.run_tests(it, sc["tests"])
        if not ok:
            raise SystemExit("测试没通过，没有上线：\n" + out)
        print("测试通过", flush=True)
    caller = {"process": os.environ.get("CCIM_PROCESS"), "chat": os.environ.get("CCIM_CHAT")}   # 在对话里运行的（#282）
    sent = _platform_api("/api/dev/ship", {"prs": [it["pr"] for it in items], "caller": caller if all(caller.values()) else None,
                                    "auto": bool(getattr(args, "auto", False))})
    tags = "、".join(f"#{it.get('issue') or it['pr']}" for it in items)
    ahead = sent.get("ahead") or 0
    print(f"排队上线：{tags}，前面还有 {ahead} 个" if ahead else f"开始上线：{tags}", flush=True)
    last, started, mine = None, time.time(), {it["pr"] for it in items}
    while True:
        time.sleep(5)
        try:
            d = _platform_api("/api/dev")
            j = d.get("job") or {}
        except SystemExit:                    # 网页平台在重启：上线已经做完了，重启好了再看结果
            if time.time() - started > 3600:
                raise
            continue
        if "line" in d:                       # 上线队列（#1104）：只看自己的这几个
            rows = {x["pr"]: x for x in d["line"] if x.get("kind") == "ship" and x["pr"] in mine}
            left = [x for x in d["line"] if x["state"] not in ("merged", "missed")]
            if any(x["pr"] in rows for x in left if x.get("kind") == "ship"):
                if j.get("step") and j["step"] != last and any(x["state"] != "wait" for x in rows.values()):
                    last = j["step"]
                    print(last, flush=True)
                continue
            if not left and j.get("state") == "running":   # 都合好了，等它排上重启
                continue
            for x in rows.values():
                if x["state"] == "missed":
                    print(f"#{x.get('issue') or x['pr']} 没合上：{x.get('why') or ''}")
            ok = [f"#{x.get('issue') or x['pr']}" for x in rows.values() if x["state"] == "merged"]
            if not ok:
                raise SystemExit("没有合上的。" if rows else "已经取消排队。")
            if left:
                print(f"{'、'.join(ok)} 已合并，后面还有 {len(left)} 个在上线，全部合好后一起重启生效。")
                if all(caller.values()):
                    print("生效了会在这个对话里说一声。这一轮先收尾，别再接着做别的。")
                return
        elif j.get("kind") != "ship" or (j.get("at") or 0) < started - 5:
            continue
        if j.get("step") and j["step"] != last:
            last = j["step"]
            print(last, flush=True)
        for m in j.get("missed") or [] if j.get("state") in ("done", "failed") and "line" not in d else []:
            print(f"{m['tag']} 没合上：{m['why']}")
        if j.get("state") == "done":
            print(j.get("note") or "已上线")
            if all(caller.values()) and j.get("queued"):
                print("这台 Mac 上的 ccim 等这一轮和别的对话都做完再重启，"
                      "重启好了在这个对话里说明各进程的版本。这一轮先收尾，别再接着做别的。")
            elif all(caller.values()) and "不用重启" not in (j.get("note") or ""):
                print("这台 Mac 上的 ccim 等这一轮和别的对话都做完再重启，"
                      "重启好了在这个对话里说明各进程的版本。这一轮先收尾，别再接着做别的。")
            return
        if j.get("state") == "failed":
            raise SystemExit(j.get("error") or "上线没成功")


def cmd_promote_run(args):
    runtime.promote_run()


def cmd_try(args):
    """验收时试某个需求（#42）：跑开发版的进程切到那个需求的工作目录上；ccim try main 切回。"""
    if not args.what:
        t = runtime.trying()
        print(f"正在试 {t['label']}（{t['branch']}，{t['src']}）" if t else "没有在试别的需求，跑的是主目录的代码。")
        for path, branch in runtime.worktrees()[1:]:
            print(f"  {branch:32} {path}")
        return
    label, results = runtime.set_try(args.what)
    print(f"切到 {label}：" if label != "main" else "切回 main：")
    for line in results:
        print("  " + line)


def cmd_weixin(args):
    from . import weixin_hub
    act, name = args.action, args.name
    if act == "login":
        hub, e, existed, _ = weixin_hub.login(name)
        if daemon.running(hub):               # 重新登录换了 token，要重启才用上
            drain.cancel(hub)
            daemon.stop(hub)
        if e.get("projects"):
            weixin_hub.ensure_running(hub)
        if name and existed and e.get("bot_name") != name:
            raise SystemExit(f"扫码的是已经登录过的微信「{e['bot_name']}」（顺便更新了它的登录），不是新的微信。"
                             f"要登录「{name}」，用另一个微信扫码。")
        if e.get("projects"):
            print(f"微信「{e['bot_name']}」已在后台常驻。")
        else:
            print(f"到项目目录里运行 ccim --weixin {e['bot_name']}，把项目加进来。")
        return
    if act == "remove":
        path = _weixin_only(name) or os.path.realpath(os.path.expanduser(name or os.getcwd()))
        hubs = [(h, e) for h, e in weixin_hub.hubs_of(path) if not args.account or e.get("bot_name") == args.account]
        if not hubs:
            raise SystemExit(f"「{os.path.basename(path)}」不在{'微信「' + args.account + '」' if args.account else '任何微信号'}里。")
        for h, e in hubs:
            weixin_hub.remove_project(h, path)
            print(f"已把「{os.path.basename(path)}」移出微信「{e['bot_name']}」。")
        return
    if act == "rename":
        if not name or not args.new:
            raise SystemExit("用法：ccim weixin rename 现在的名字 新名字")
        weixin_hub.rename(name, args.new)
        print(f"已改名：「{name}」→「{args.new}」。")
        return
    if act == "logout":
        hub, e = weixin_hub.find(name)
        if not hub:
            raise SystemExit(f"没有叫「{name}」的微信号。" if name else "还没有登录微信。")
        if input(f"退出微信「{e['bot_name']}」？它管的项目在微信里就用不了了。(y/N)：").strip().lower() != "y":
            return
        drain.cancel(hub)
        daemon.stop(hub)
        registry.del_secret(e["app_id"])
        registry.remove(hub)
        print("已退出。")
        return
    hs = weixin_hub.hubs()
    if not hs:
        print("还没有登录微信。到项目目录里运行 ccim --weixin，扫码登录并把项目加进来。")
        return
    for hub, e in hs:
        cur = registry.read_state(hub).get("current")
        print(f"微信「{e.get('bot_name')}」　{_state_text(hub)[0]}")
        for p in e.get("projects") or {}:
            print(f"  {os.path.basename(p)}{'（当前）' if p == cur else ''}　{p}")
        if not e.get("projects"):
            print("  还没有项目")


ASK_CODES = {"ok": 0, "error": 2, "stopped": 3}


def _ask_home(path, e, to):
    """这个任务交给哪个 ccim 进程：返回 (进程登记的路径, 微信号的话是它的条目)。"""
    from . import weixin_hub
    hubs = weixin_hub.hubs_of(path)
    named = [(h, x) for h, x in hubs if to and x.get("bot_name") == to]
    if named:
        return named[0]
    if to in ("微信", "weixin") or (not e and hubs):
        if len(hubs) == 1:
            return hubs[0]
        if not hubs:
            raise SystemExit(f"「{os.path.basename(path)}」没有接微信。")
        raise SystemExit(f"「{os.path.basename(path)}」在好几个微信号里：{'、'.join(x.get('bot_name') for _, x in hubs)}。"
                         f"用 --to 写上微信号的名字。")
    return path, None


def _print_result(res):
    if res["state"] == "ok":
        print(res.get("answer") or "")
    elif res["state"] == "stopped":
        print("任务被停下了，没有做完。", file=sys.stderr)
    else:
        print(f"任务出错：{res.get('answer') or '未知错误'}", file=sys.stderr)
    sys.exit(ASK_CODES.get(res["state"], 2))


def _wait_result(home, tid, timeout=0):
    """等任务做完。ccim 进程没了（关停、重启）就不再等。"""
    st = None
    deadline = time.monotonic() + timeout if timeout else None
    while True:
        res = asks.result(home, tid)
        if res:
            _print_result(res)
        st = asks.status(home, tid) or st
        if st and st.get("pid") and not daemon._is_ccim(st["pid"]):
            raise SystemExit("ccim 在任务做完之前退出了（关停或重启），这个任务没有做完。")
        if deadline and time.monotonic() > deadline:
            print(f"还没做完。之后用 ccim ask --result {tid} 取结果。", file=sys.stderr)
            sys.exit(4)
        time.sleep(1)


# ---------- ccim schedule：Agent 建平台定时任务（#122） ----------

WEEK = "一二三四五六日"


def _platform_api(path, body=None):
    import json, urllib.error, urllib.request
    from .platform import url
    req = urllib.request.Request(url().rstrip("/") + path, method="GET" if body is None else "POST",
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"X-CCIM": "1", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            msg = json.load(e).get("error")
        except ValueError:
            msg = None
        raise SystemExit(msg or f"网页平台出错了（{e.code}）。")
    except (urllib.error.URLError, OSError):
        raise SystemExit("网页平台没在运行，定时任务靠它到点去跑。先运行 ccim web 打开它。")


def _sched_freq(s):
    if s["freq"] == "every":
        n = s.get("every") or 60
        return f"每 {n // 60} 小时" if n % 60 == 0 else f"每 {n} 分钟"
    return {"daily": f"每天 {s['time']}", "workday": f"每个工作日 {s['time']}",
            "weekly": f"每周{'、'.join(WEEK[d] for d in s.get('days') or [])} {s['time']}",
            "monthly": f"每月 {s.get('dom')} 号 {s['time']}"}.get(s["freq"], f"{s.get('date')} {s['time']}，只跑一次")


def _sched_when(ts):
    import datetime as dt
    if not ts:
        return "—"
    d = dt.datetime.fromtimestamp(ts)
    day = (d.date() - dt.date.today()).days
    return ("今天" if day == 0 else "明天" if day == 1 else f"{d.month}月{d.day}日") + d.strftime(" %H:%M")


def _sched_target(args):
    """建在哪：网页对话里就回到这个对话；飞书、微信里就交给这个 Agent，结果私聊发回那边。返回 (target, deliver)。"""
    from . import agents
    if args.agent:
        a = agents.get(args.agent) or next((dict(x, id=k) for k, x in agents.all_agents().items() if x.get("name") == args.agent), None)
        if not a:
            raise SystemExit(f"找不到叫「{args.agent}」的 Agent。")
        return {"kind": "agent", "id": a["id"]}, []
    chat, channel = os.environ.get("CCIM_CHAT"), os.environ.get("CCIM_CHANNEL")
    if channel == "web" and chat and chat[:2] not in ("s-", "p-", "m-"):
        return {"kind": "chat", "id": chat}, []
    aid = os.environ.get("CCIM_AGENT") or ((agents.for_path(os.environ["CCIM_PROJECT"]) or {}).get("id")
                                             if os.environ.get("CCIM_PROJECT") else None)
    if not aid:
        raise SystemExit("不知道交给哪个 Agent：加上 --agent 名字。")
    return {"kind": "agent", "id": aid}, [channel] if channel in ("feishu", "weixin") else []


def _sched_fields(args):
    f = {"name": args.name, "prompt": args.task}
    if args.every:
        m = re.fullmatch(r"\s*(\d+)\s*(m|min|分|分钟|h|小时)?\s*", args.every)
        if not m:
            raise SystemExit("--every 写成 30m 或 2h 这样。")
        f.update(freq="every", every=int(m.group(1)) * (60 if m.group(2) in ("h", "小时") else 1))
        return f
    if not args.at:
        raise SystemExit("写上什么时候跑：--every 30m（每隔多久），或者 --at 09:00（几点，默认每天）。")
    f["time"] = args.at
    if args.date:
        f.update(freq="once", date=args.date)
    elif args.days:
        try:
            f.update(freq="weekly", days=[int(x) - 1 for x in re.split(r"[,，、\s]+", args.days.strip()) if x])
        except ValueError:
            raise SystemExit("--days 写星期几的数字，比如 1,3,5（周一、三、五）。")
    elif args.monthly:
        f.update(freq="monthly", dom=args.monthly)
    else:
        f["freq"] = "workday" if args.workday else "daily"
    return f


def cmd_tool(args):
    """会话里用 ccim 的工具（#178）：给不支持 MCP 的底座。凭环境变量 CCIM_TOKEN 认出是哪个对话。"""
    import json
    from . import mcpstdio
    if not os.environ.get("CCIM_TOKEN") or not os.environ.get("CCIM_TOOLS"):
        raise SystemExit("只能在 ccim 的对话里用（网页、飞书、微信里的助手跑这个命令）。")
    try:
        if not args.name:
            r = mcpstdio.call({"op": "list"}, timeout=30)
        else:
            try:
                a = json.loads(args.args) if args.args else {}
            except ValueError:
                raise SystemExit('参数要写成 JSON，比如 ccim tool send_file \'{"path": "/tmp/a.png"}\'')
            r = mcpstdio.call({"op": "call", "name": args.name, "args": a})
    except OSError:
        raise SystemExit("连不上 ccim（可能正在重启），稍后再试。")
    if r.get("error"):
        raise SystemExit(r["error"])
    if not args.name:
        for t in r.get("tools") or []:
            props = (t.get("inputSchema") or {}).get("properties") or {}
            print(f"{t['name']}({', '.join(props)})：{t.get('description', '')}")
        return
    res = r.get("result") or {}
    print("\n".join(c.get("text", "") for c in res.get("content") or [] if c.get("type") == "text"))
    if res.get("is_error"):
        sys.exit(1)


def cmd_mcp(args):
    from . import mcpstdio
    mcpstdio.main()


def _sched_precheck(args, old=None):
    """命令行里的预检参数（#1060）：没写就是 None（不动）。"""
    if args.no_precheck:
        return ""
    if not (args.precheck or args.precheck_on or args.precheck_timeout):
        return None
    p = dict(old or {})
    if args.precheck:
        p["command"] = args.precheck
    if args.precheck_on:
        p["machine"] = args.precheck_on
    if args.precheck_timeout:
        p["timeout"] = args.precheck_timeout
    if not p.get("command"):
        raise SystemExit("写上预检命令：--precheck '命令'。")
    return p


def _sched_pre_text(s):
    p = s.get("precheck")
    if not p:
        return ""
    st = s.get("pre") or {}
    where = f"在「{p['machine']}」上" if p.get("machine") else ""
    out = f"预检{where}：{p['command'][:80]}（最多 {p.get('timeout')} 秒）"
    if st.get("at"):
        out += f"；上次检查 {_sched_when(st['at'])}，没新情况跳过 {st.get('skips', 0)} 次"
    if st.get("fail"):
        out += f"；连续出错 {st['fail']} 次：{(st.get('error') or '')[:120]}"
    return out


def cmd_schedule(args):
    act = args.action
    if act == "add":
        if not args.task or not args.name:
            raise SystemExit('用法：ccim schedule add "每次要做的事" --name 名字 --every 30m（或 --at 09:00）')
        target, deliver = _sched_target(args)
        f = dict(_sched_fields(args), target=target, deliver=deliver, quiet=not args.always_reply,
                 session="same" if args.same_session else "new")
        pre = _sched_precheck(args)
        if pre:
            f["precheck"] = pre
        sid = _platform_api("/api/schedule/save", {"id": None, "fields": f})["id"]
        s = _platform_api(f"/api/schedule?id={sid}")
        where = (("到点后在这个对话里交给你" if args.same_session else "到点后另开一个会话做，过程和结果显示在这个对话里")
                 if target["kind"] == "chat" else
                 "到点后交给这个 Agent" + ("，结果私聊发回来" if deliver else "，结果在网页的定时任务页"))
        print(f"建好了：「{s['name']}」（编号 {sid}），{_sched_freq(s)}，下一次 {_sched_when(s.get('next_run'))}。{where}"
              + ("；没有值得说的就不会出声。" if f["quiet"] else "。")
              + (f"\n{_sched_pre_text(s)}，有输出才交给 Agent。" if s.get("precheck") else ""))
        return
    if act == "edit":
        if not args.task:
            raise SystemExit("用法：ccim schedule edit 编号 [--name …] [--prompt …] [--every 30m | --at 09:00 …] "
                             "[--precheck '命令' | --no-precheck]（编号用 ccim schedule list 查）")
        old = _platform_api(f"/api/schedule?id={args.task}")
        f = {k: old.get(k) for k in ("name", "prompt", "target", "freq", "time", "days", "dom", "date", "deliver",
                                     "session", "quiet", "every")}
        if args.name:
            f["name"] = args.name
        if args.prompt:
            f["prompt"] = args.prompt
        if args.every or args.at:
            for k in ("days", "dom", "date"):
                f.pop(k, None)
            f.update(_sched_fields(argparse.Namespace(**dict(vars(args), name=f["name"], task=f["prompt"]))))
        pre = _sched_precheck(args, old.get("precheck"))
        if pre is not None:
            f["precheck"] = pre or None
        _platform_api("/api/schedule/save", {"id": args.task, "fields": f})
        s = _platform_api(f"/api/schedule?id={args.task}")
        print(f"改好了：「{s['name']}」，{_sched_freq(s)}，"
              + (f"下一次 {_sched_when(s.get('next_run'))}。" if s.get("on") else "已暂停。")
              + (f"\n{_sched_pre_text(s)}" if s.get("precheck") else "\n没有预检命令。"))
        return
    if act == "list":
        rows = _platform_api("/api/schedule/list")["schedules"]
        if not args.all:
            chat, aid = os.environ.get("CCIM_CHAT"), os.environ.get("CCIM_AGENT")
            rows = [r for r in rows if r["target"].get("id") in (chat, aid)] if chat or aid else rows
        if not rows:
            print("没有定时任务。" + ("（加 --all 看所有的）" if not args.all else ""))
        for r in rows:
            state = "正在跑" if r.get("running") else f"下一次 {_sched_when(r.get('next_run'))}" if r.get("on") else "已跑完" if r.get("finished") else "已暂停"
            pre = _sched_pre_text(r)
            print(f"{r['id']}  {r['name']}  {_sched_freq(r)}  {state}\n    {r['prompt'][:80]}" + (f"\n    {pre}" if pre else ""))
        return
    if not args.task:
        raise SystemExit(f"用法：ccim schedule {act} 编号（编号用 ccim schedule list 查）")
    sid = args.task
    if act in ("pause", "resume"):
        _platform_api("/api/schedule/toggle", {"id": sid, "on": act == "resume"})
        print("已暂停。" if act == "pause" else "已恢复。")
    elif act == "delete":
        _platform_api("/api/schedule/delete", {"id": sid})
        print("已删除。")
    elif act == "run":
        _platform_api("/api/schedule/run", {"id": sid})
        print("已开始跑这一次。")


def cmd_ask(args):
    if args.result:
        d = asks.find(args.result)
        if not d:
            raise SystemExit(f"找不到任务 {args.result}。")
        res = asks.read_in(d, args.result, "result")
        if res:
            _print_result(res)
        st = asks.read_in(d, args.result, "status") or {}
        if st.get("state") == "error":
            raise SystemExit(f"任务没接下：{st.get('error')}")
        if st.get("pid") and not daemon._is_ccim(st["pid"]):
            raise SystemExit("ccim 在任务做完之前退出了（关停或重启），这个任务没有做完。")
        print("还没做完。", file=sys.stderr)
        sys.exit(4)
    if not args.project or args.task is None:
        raise SystemExit('用法：ccim ask 项目 "任务"（任务写 - 就从标准输入读）')
    task = sys.stdin.read() if args.task == "-" else args.task
    if not task.strip():
        raise SystemExit("任务是空的。")
    path, e = _need(args.project, weixin_ok=True)
    home, hub = _ask_home(path, e, args.to)
    name = f"微信「{hub.get('bot_name')}」" if hub else f"「{os.path.basename(path)}」"
    r = daemon.running(home)
    if not r:
        raise SystemExit(f"{name}的 ccim 没在运行，先 ccim start {hub.get('bot_name') if hub else os.path.basename(path)}。")
    if "ask" not in (registry.read_state(home).get("caps") or []):
        raise SystemExit(f"{name}正在运行的 ccim 是旧版本，不能派任务。先 ccim restart "
                         f"{hub.get('bot_name') if hub else os.path.basename(path)}。")
    tid = asks.submit(home, {"project": path, "task": task.strip(), "to": None if hub else args.to,
                             "from": args.who})
    for _ in range(60):                       # 等 ccim 接下（它每秒看一次）
        st = asks.status(home, tid)
        if st:
            break
        time.sleep(0.25)
    else:
        raise SystemExit("ccim 没有响应。")
    if st.get("state") == "error":
        raise SystemExit(f"任务没接下：{st.get('error')}")
    if args.no_wait:
        print(tid)
        return
    if st.get("ahead"):
        print(f"前面还有 {st['ahead']} 条在处理，排着队。", file=sys.stderr)
    _wait_result(home, tid, args.timeout)


def cmd_logs(args):
    path, _ = _need(args.project)
    log = daemon.log_path(path)
    if not os.path.exists(log):
        print("还没有日志（只有后台运行才写日志）。")
        return
    os.execvp("tail", ["tail", "-n", str(args.n)] + (["-f"] if args.follow else []) + [log])


def _parse_settings(items, keys):
    changes = {}
    for it in items:
        k, _, v = it.partition("=")
        if k not in keys:
            raise SystemExit(f"不认识 {k}，可以设置：{'、'.join(keys)}")
        if CONFIG_KEYS.get(k) and v and v not in CONFIG_KEYS[k]:
            raise SystemExit(f"{k} 只能是：{' / '.join(CONFIG_KEYS[k])}")
        changes[k] = v or None
    return changes


def cmd_config(args):
    items = list(args.items)
    if args.globally:
        if not items:
            g = registry.global_config()
            print(f"Claude Code：model={g.get('model', '跟随 Claude Code')}  effort={g.get('effort', '跟随 Claude Code')}")
            print(f"Codex：codex_model={g.get('codex_model', '跟随 Codex')}  codex_effort={g.get('codex_effort', '跟随 Codex')}")
            return
        changes = _parse_settings(items, GLOBAL_KEYS + (KEEP_KEY,))
        registry.set_global(**changes)
        if set(changes) == {KEEP_KEY}:
            print("已保存，各个对话下次接上会话时用上。")
            return
        running = [os.path.basename(p) if e.get("kind") != "weixin" else e.get("bot_name")
                   for p, e in registry.all_projects().items() if daemon.running(p)]
        print("已保存。没单独设置的项目都用它" +
              (f"；正在运行的要重启才生效：{'、'.join(running)}" if running else "。"))
        return
    project = None
    if items and "=" not in items[0]:
        project = items.pop(0)
    path, entry = _need(project)
    if entry.get("kind") == "weixin":
        raise SystemExit("微信号没有这些设置。")
    if not items:
        g = registry.global_config() if entry.get("agent") != "codex" else {}
        show = lambda k: entry.get(k) or (f"{g[k]}（全局）" if g.get(k) else "跟随 " + ("Codex" if entry.get("agent") == "codex"
                                                                                      else "Claude Code"))
        print(f"group={entry.get('group', 'owner')}  model={show('model')}  effort={show('effort')}"
              f"  reaction={entry.get('reaction', '默认')}")
        return
    changes = _parse_settings(items, CONFIG_KEYS)
    registry.update(path, **changes)
    from . import agents
    agents.absorb(path, **changes)
    print("已保存。" + ("正在运行的要重启才生效：ccim restart " + os.path.basename(path) if daemon.running(path) else ""))


def cmd_web(args):
    from . import platform
    if args.no_open:
        from . import daemon
        h, _ = platform.ensure_registered()
        if not daemon.running(h):
            daemon.start_always(h, "web")
        print(f"ccim：{platform.url()}")
        return
    platform.open_in_browser()


def cmd_join(args):
    """加入另一台电脑（#13）：在一个网页里管理几台电脑的 Agent。
    已经加入了这个总控就不再配对，只确认在运行（#175，新电脑接入脚本每次都会来这一步）。"""
    from . import daemon, peers, platform
    h, _ = platform.ensure_registered()
    fresh = False
    if args.leave:
        if not os.path.exists(os.path.join(registry.HOME, "hub.json")):
            raise SystemExit("这台电脑没有加入别的电脑。")
        peers.leave()
        print("已断开。网页里只显示这台电脑自己的东西了。")
        fresh = True
    else:
        usage = "用法：ccim join 地址 配对码（配对码在总控网页的「设置」→「电脑」里生成，地址也在那里）"
        if not args.host:
            raise SystemExit(usage)
        url = peers.hub_url(args.host)
        hub = peers._load("hub.json", None)
        same = bool(hub and hub.get("url") == url)
        ok = peers.check_joined() if same else False
        if same and ok is not False:
            print(f"这台电脑已经加入「{hub.get('hub_name')}」了。" + ("" if ok else "现在连不上总控，连上后会自动接上。"))
        elif not args.code:
            raise SystemExit("总控不认这台电脑了（可能被移除了）。到网页「设置 → 电脑」里重新生成配对码，再运行网页上给的命令。"
                             if same else usage)
        else:
            name = peers.join(args.host, args.code)
            print(f"已加入「{name}」。")
            fresh = True
    if args.restart:                          # 刚换了版本（#175）：在跑的飞书、微信也换成新代码
        for p, e in registry.all_projects().items():
            if e.get("kind") != "platform" and daemon.running(p):
                runtime.schedule_restart(p, delay=0, notify=False)
                print(f"{runtime.proc_label(p)}等手头的对话做完就重启。")
    if fresh or args.restart or not daemon.running(h):
        if daemon.running(h):                 # 手头的对话做完再重启（#1170）
            a = runtime.schedule_restart(h, delay=0, notify=False)
            if os.environ.get("CCIM_CHAT"):   # 在对话里跑的：不在这里等，不然和等它做完的那边互相等
                print("等手头的对话做完就重启，重启好了才连上新的总控。")
            else:
                runtime.follow(h, a["id"])
        else:
            _keep_running(h)
        print("ccim 已在后台运行，开机后自动启动。" if daemon.is_always(h) else "ccim 已在后台运行。")
        if sys.platform != "darwin" and daemon.is_always(h) and not daemon.linger():
            print(f"注意：这台电脑重启后，要有人登录 {daemon._user()} 这个用户 ccim 才会启动。"
                  f"让它开机就启动，用管理员运行一次：sudo loginctl enable-linger {daemon._user()}")
    else:
        print("ccim 在运行。")
    if args.code and not args.leave:
        peers.report(peers.hub_url(args.host), args.code, "done", name=peers.identity()["name"])
    print(f"在这台电脑上打开 {platform.url()} 就能看到{'各台' if not args.leave else '这台'}电脑的 Agent 和对话。")


def _keep_running(h):
    """网页平台常驻：macOS 交给 launchd，Linux 交给用户级 systemd，都没有就后台跑（#522）。"""
    from . import daemon
    daemon.start_always(h, "web")


def cmd_hub(args):
    """服务器上的总控（#16）：网页、登录、把请求转给各台电脑。前面用 nginx 做 HTTPS。"""
    from . import hubserver
    if args.action == "setup-link":
        link = hubserver.Hub(args.url, args.port).setup_link()
        print(link or "已经设置过登录了。忘了密码的话删掉 ~/.ccim/hub/accounts.json 和 auth.json 再运行这个命令（别的账号会一起删掉）。")
        return
    if args.action == "accounts":                 # 多账号（#154）：打开后在网页「设置 → 账号」里建账号、共享电脑
        if args.value:
            s = hubserver._load("settings.json", {})
            s["accounts"] = args.value == "on"
            hubserver._save("settings.json", s)
        on = hubserver._load("settings.json", {}).get("accounts")
        print("多账号已打开：在网页「设置 → 账号」里建账号、把电脑共享给别人。" if on
              else "多账号是关着的：只有你自己能登录。要给别人开账号，运行 ccim hub accounts on。")
        return
    hubserver.run(args.url, args.port, args.peer_port)


def cmd_unpair(args):
    path, entry = _need(args.project)
    if entry.get("kind") == "weixin":
        raise SystemExit(f"退出微信号用 ccim weixin logout {entry.get('bot_name')}。")
    if input(f"解除「{os.path.basename(path)}」和机器人「{entry.get('bot_name') or entry['app_id']}」的配对？(y/N)：").strip().lower() != "y":
        return
    drain.cancel(path)
    daemon.stop(path)
    registry.del_secret(entry["app_id"])
    registry.remove(path)
    print("已解除。" + ("飞书里的那个机器人应用还在，不再需要的话去飞书开放平台删掉。" if entry["channel"] == "feishu" else ""))


def parser():
    p = argparse.ArgumentParser(prog="ccim", description="把本机 Claude Code 接到飞书或微信。")
    p.add_argument("--feishu", dest="channel", action="store_const", const="feishu", help="用飞书（默认）")
    p.add_argument("--weixin", nargs="?", const="", metavar="微信号",
                   help="把当前目录加进微信（登录了好几个微信号时写上名字）")
    p.add_argument("--agent", choices=registry.BASES, help="用哪个助手：claude（默认）、codex、dsh、kimi、agy、hermes、pi、openclaw")
    p.add_argument("--yes", "-y", action="store_true", help="不问确认（比如在用户主目录接入）")
    p.add_argument("--model", help="这个项目默认用的模型，等于 ccim config model=…")
    p.add_argument("--effort", choices=EFFORTS, help="这个项目默认的思考深度，等于 ccim config effort=…")
    sub = p.add_subparsers(dest="cmd")
    for name, fn, help_ in [("start", cmd_start, "后台运行（没配对过就先扫码配对）"), ("stop", cmd_stop, "关停（常驻的同时取消常驻）"),
                            ("restart", cmd_restart, "重启"), ("unpair", cmd_unpair, "解除配对")]:
        s = sub.add_parser(name, help=help_)
        s.add_argument("project", nargs="?", help="项目名或路径，不写就是当前目录")
        if name == "start":
            s.add_argument("--always", action="store_true", help="常驻：开机登录后自动启动，意外退出自动重启")
            s.add_argument("--use", metavar="版本", help="换成这个稳定版来跑（~/.ccim/stable/ 里的名字），新版本起不来时用它恢复；换回开发版用 ccim config runtime=dev")
        if name in ("start", "restart"):
            s.add_argument("--agent", choices=registry.BASES, help="换用哪个助手：claude、codex、dsh、kimi、agy、hermes、pi、openclaw")
            s.add_argument("--model", default=argparse.SUPPRESS, help="这个项目默认用的模型，等于 ccim config model=…")
            s.add_argument("--effort", choices=EFFORTS, default=argparse.SUPPRESS,
                           help="这个项目默认的思考深度，等于 ccim config effort=…")
        if name == "start":
            s.add_argument("--yes", "-y", action="store_true", default=argparse.SUPPRESS, help="不问确认（比如在用户主目录接入）")
        if name == "restart":
            s.add_argument("--now", action="store_true", help="不等手头的对话做完，马上重启（被打断的起来后接着做）")
            s.add_argument("--cancel", action="store_true", help="还在等的重启不做了")
            s.add_argument("--kill", action="store_true", help="强制结束停不下来的那个，再用原来的版本起来")
            s.add_argument("--safe", action="store_true", help="不在这里等：另起进程等手头的对话做完再重启，结果私聊告诉你")
            s.add_argument("--delay", type=int, default=15, help="几秒后重启（默认 15，留时间把当前回复发出去）")
        s.set_defaults(fn=fn)
    sub.add_parser("list", help="所有已配对项目").set_defaults(fn=cmd_list)
    s = sub.add_parser("resume", help="在终端里接着飞书 / 微信里的对话聊（不写编号就接最近聊过的）")
    s.add_argument("project", nargs="?", help="项目名、机器人名或路径；也可以直接写对话编号")
    s.add_argument("session", nargs="?", help="对话编号，ccim show 里那 8 位就行")
    s.add_argument("--fork", action="store_true", help="另开一个分支，不动飞书 / 微信里的对话")
    s.set_defaults(fn=cmd_resume)
    s = sub.add_parser("handoff", help="在 Claude Code 的对话里运行：把这个对话转到飞书 / 微信接着聊")
    s.add_argument("session", nargs="?", help="对话编号，不写就是当前所在的对话")
    s.set_defaults(fn=cmd_handoff)
    s = sub.add_parser("handback", help="在当初转出去的那个 Claude Code 对话里运行：把飞书 / 微信那边聊过的内容接回来")
    s.add_argument("session", nargs="?", help="对话编号，不写就是当前所在的对话")
    s.set_defaults(fn=cmd_handback)
    s = sub.add_parser("show", help="查看一个项目的详情：状态、模型、思考深度、各个对话")
    s.add_argument("project", nargs="?", help="项目名、机器人名或路径，不写就是当前目录")
    s.set_defaults(fn=cmd_show)
    s = sub.add_parser("weixin", help="微信号：不写参数是查看；login [名字] 登录；rename 名字 新名字 改名；"
                                      "remove [项目] 移出项目；logout 名字 退出")
    s.add_argument("action", nargs="?", choices=("login", "rename", "remove", "logout"))
    s.add_argument("name", nargs="?", help="login / rename / logout 写微信号的名字，remove 写项目")
    s.add_argument("new", nargs="?", help="rename 的新名字")
    s.add_argument("--from", dest="account", help="remove 时只从这个微信号移出")
    s.set_defaults(fn=cmd_weixin)
    s = sub.add_parser("ask", help="给项目里的 Claude Code / Codex 派任务，做完把回答打印出来（给 agent 用）")
    s.add_argument("project", nargs="?", help="项目名或路径")
    s.add_argument("task", nargs="?", help="任务内容；写 - 就从标准输入读")
    s.add_argument("--to", help="发到哪个对话：不写是你的私聊；可以写群名、对话编号，或者微信号的名字（微信）")
    s.add_argument("--from", dest="who", default="Agent", help="派任务的是谁，聊天里会显示（默认 Agent）")
    s.add_argument("--no-wait", action="store_true", help="不等做完，打印任务编号就返回")
    s.add_argument("--timeout", type=float, default=0, help="最多等几秒，不写就一直等")
    s.add_argument("--result", metavar="任务编号", help="取之前 --no-wait 派的任务的结果")
    s.set_defaults(fn=cmd_ask)
    s = sub.add_parser("schedule", help="定时任务（给 agent 用）：add 建、list 列、edit / pause / resume / delete / run 编号",
                       description="在网页平台建定时任务。在网页对话里建的，到点后另开一个会话做，结果显示在这个对话里；"
                                   "在飞书、微信里建的，到点后交给这个 Agent，结果私聊发回去。"
                                   "高频巡查、多数时候没有新情况的，加 --precheck 先用一条命令检查，有新情况才交给 Agent。")
    s.add_argument("action", choices=("add", "list", "edit", "pause", "resume", "delete", "run"))
    s.add_argument("task", nargs="?", help="add：每次要做的事；edit / pause / resume / delete / run：任务编号")
    s.add_argument("--name", help="add、edit：任务名字，网页上显示")
    s.add_argument("--prompt", help="edit：改每次要做的事")
    s.add_argument("--every", help="每隔多久跑一次：30m、2h（最少 5 分钟）")
    s.add_argument("--at", help="几点跑，24 小时制 09:00；只写这个就是每天")
    s.add_argument("--workday", action="store_true", help="和 --at 一起：只在周一到周五")
    s.add_argument("--days", help="和 --at 一起：每周哪几天，1-7 是周一到周日，比如 1,3,5")
    s.add_argument("--monthly", type=int, help="和 --at 一起：每月几号（1-28）")
    s.add_argument("--date", help="和 --at 一起：只跑一次，哪天（2026-10-23）")
    s.add_argument("--always-reply", action="store_true", help="每次都把结果告诉用户（默认没有值得说的就不出声）")
    s.add_argument("--same-session", action="store_true",
                   help="每次接着同一个对话的上下文跑，记得之前聊过、跑过的（默认每次新开，只带任务说明，结果照样回到原处）")
    s.add_argument("--new-session", action="store_true", help=argparse.SUPPRESS)   # 以前的写法，现在就是默认
    s.add_argument("--agent", help="交给哪个 Agent（名字或编号）；不写就是你自己")
    s.add_argument("--all", action="store_true", help="list：列出这台电脑上所有的定时任务")
    s.add_argument("--precheck", metavar="命令",
                   help="add、edit：到点先跑这条 shell 命令，不启动模型。退出码 0 且没有输出 = 没有新情况，这次不交给你；"
                        "有输出 = 输出附在任务后面交给你；退出码非 0 或超时算出错，连续出错会提醒用户。"
                        "「上次看到哪」由脚本自己记，环境变量 CCIM_PRECHECK_LAST 是上次检查成功的时间（秒）")
    s.add_argument("--precheck-on", metavar="电脑", help="预检命令在用户的哪台电脑上跑（默认这台）")
    s.add_argument("--precheck-timeout", type=int, metavar="秒", help="预检命令最多跑多久，默认 60，最多 600")
    s.add_argument("--no-precheck", action="store_true", help="edit：去掉预检命令")
    s.set_defaults(fn=cmd_schedule)
    s = sub.add_parser("tool", help="在 ccim 的对话里用 ccim 的工具（给 agent 用）：不写名字列出能用的，ccim tool 名字 'JSON 参数' 调用")
    s.add_argument("name", nargs="?", help="工具名字")
    s.add_argument("args", nargs="?", help="参数，JSON")
    s.set_defaults(fn=cmd_tool)
    s = sub.add_parser("mcp", help="在 ccim 的对话里把 ccim 的工具作为 MCP 服务（stdio）提供给助手（给 agent 用）")
    s.set_defaults(fn=cmd_mcp)
    s = sub.add_parser("logs", help="查看后台日志")
    s.add_argument("project", nargs="?")
    s.add_argument("-f", "--follow", action="store_true", help="持续输出")
    s.add_argument("-n", type=int, default=60)
    s.set_defaults(fn=cmd_logs)
    s = sub.add_parser("config", help="项目设置：group=owner|all model=名字 effort=等级；--global 设所有项目的默认模型、思考深度")
    s.add_argument("items", nargs="*")
    s.add_argument("--global", dest="globally", action="store_true", help="设全局默认（model、effort），所有项目都用；keep_turns=all 或 Agent 名字（逗号分开）：平台重启时它们的对话不断")
    s.set_defaults(fn=cmd_config)
    s = sub.add_parser("web", help="在浏览器里打开 ccim：和 Agent 对话、管理 Agent、接飞书和微信")
    s.add_argument("--port", type=int, default=8977, help="端口（默认 8977，被占用就往后找）")
    s.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    s.set_defaults(fn=cmd_web)
    s = sub.add_parser("hub", help="在服务器上运行总控：各台电脑连上来，用浏览器登录后在哪都能管")
    s.add_argument("action", nargs="?", choices=["run", "setup-link", "accounts"], default="run")
    s.add_argument("value", nargs="?", choices=["on", "off"], help="accounts 后面跟：打开 / 关掉多账号")
    s.add_argument("--url", help="对外的地址，比如 https://1.2.3.4")
    s.add_argument("--port", type=int, default=8977, help="网页端口（只听本机，前面用 nginx）")
    s.add_argument("--peer-port", type=int, default=8978, help="电脑连进来的端口（只听本机，前面用 nginx）")
    s.set_defaults(fn=cmd_hub)
    s = sub.add_parser("join", help="加入另一台电脑：在一个网页里管理几台电脑的 Agent 和对话")
    s.add_argument("host", nargs="?", help="那台电脑的地址（局域网 IP）")
    s.add_argument("code", nargs="?", help="配对码：在那台电脑的网页「设置」→「电脑」里生成")
    s.add_argument("--leave", action="store_true", help="断开，不再加入别的电脑")
    s.add_argument("--restart", action="store_true", help="刚升级过 ccim：把在跑的都重启成新版本")
    s.set_defaults(fn=cmd_join)
    s = sub.add_parser("try", help="开发 ccim 时用：验收某个需求时把开发版切到它的工作目录上（ccim try 40），ccim try main 切回")
    s.add_argument("what", nargs="?", help="需求编号、分支名或工作目录；main 切回；不写就列出能试的")
    s.set_defaults(fn=cmd_try)
    s = sub.add_parser("promote", help="验收通过后：把最新的 main 装成稳定版，逐个升级跑稳定版的项目")
    s.add_argument("--wait", action="store_true", help="在 ccim 的对话里也等它做完再返回")
    s.set_defaults(fn=cmd_promote)
    s = sub.add_parser("ship", help="开发 ccim 时用：上线需求（ccim ship PR编号…），和网页开发页的「上线」一样，合并后更新开发机")
    s.add_argument("prs", nargs="+", help="PR 编号，可以写几个")
    s.add_argument("--auto", action="store_true",
                   help="Agent 判断是小需求、自己上线：改动小、不碰要人把关的部分、不改界面、带测试且通过才合，否则照旧等验收")
    s.set_defaults(fn=cmd_ship)
    s = sub.add_parser("promote-run", help=argparse.SUPPRESS)
    s.set_defaults(fn=cmd_promote_run)
    s = sub.add_parser("safe-restart-run")    # 内部用：安全重启的独立进程
    s.add_argument("path")
    s.add_argument("--delay", type=float, default=0)
    s.add_argument("--target", choices=("dev", "stable"))
    s.add_argument("--asked", action="store_true")
    s.set_defaults(fn=cmd_safe_restart_run)
    s = sub.add_parser("run")                 # 内部用：后台进程的入口
    s.add_argument("path")
    s.add_argument("--channel", default="feishu")
    s.add_argument("--mode", default="fg")
    s.set_defaults(fn=cmd_run)
    return p


def _more_files():
    """一直跑着的进程同时开着很多连接、子进程；macOS 默认一个进程只能开 256 个文件，用满了连总控都连不上。"""
    import resource
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = 4096 if hard == resource.RLIM_INFINITY else min(4096, hard)
    if soft < want:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
        except (ValueError, OSError):
            pass


def main(argv=None):
    args = parser().parse_args(argv)
    if getattr(args, "fn", None) in (cmd_run, cmd_safe_restart_run, cmd_hub):
        _more_files()
    if getattr(args, "fn", None) not in (cmd_run, cmd_safe_restart_run, cmd_hub, cmd_tool, cmd_mcp):   # tool、mcp 在会话里跑，不动登记表
        from . import agents, weixin_hub
        weixin_hub.migrate()
        agents.migrate()                      # 以前的「项目」变成 Agent
    try:
        (getattr(args, "fn", None) or cmd_default)(args)
    except KeyboardInterrupt:
        print()


if __name__ == "__main__":
    main()
