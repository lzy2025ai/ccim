"""接入总控的安卓手机（#1086）：Agent 的 phone 工具把动作经 peers.forward 交给手机的 /api/phone/act。

手机在总控的 nodes 里 kind 是 phone，不算电脑（不出现在 machines 里、不收推送、只能取活和交结果），
协议和加入的电脑一样（配对、长轮询、签名）。手机那边的实现在 android/ 的 phone 包里。
"""
import base64, json, os, secrets, time

from . import registry, remote

ACT = "/api/phone/act"
APK_LIMIT = 100 * 1024 * 1024
TEXT_LIMIT = 20000

# 动作 → 给 Agent 看的说明（工具描述里列出来）
ACTIONS = {
    "status": "手机状态：亮屏、锁屏、前台 App、权限开没开、存储空间",
    "look": "看屏幕：截图存到本机（用 Read 打开看）+ 屏幕上的元素列表（编号、文字、位置、能不能点 / 输入 / 滚动）",
    "tap": "点：i（look 给的编号）、x/y（截图上的坐标）或 text（包含这段文字的元素）三选一",
    "long_press": "长按，参数同 tap",
    "swipe": "滑动：dir（up/down/left/right）或 x1/y1/x2/y2，可选 ms",
    "type": "输入文字：text，可选 i（先点这个输入框）、enter（输完按发送 / 回车）",
    "key": "按键：key 写 back / home / recents / notifications / quick_settings",
    "open_app": "打开 App：package 或 name（App 名）",
    "open_url": "用手机打开链接：url",
    "apps": "列出装了的 App（有权限时带占用空间）；system 为 true 时包括系统应用",
    "storage": "存储空间：总量、剩余、各个一级文件夹的大小",
    "ls": "列文件夹：path（相对手机存储根目录）",
    "big_files": "找大文件：path（默认根目录）、min_mb（默认 50）、limit（默认 50）",
    "delete": "删除文件或文件夹：paths。删之前先跟用户确认清单",
    "pull": "把手机上的文件取回本机：paths",
    "push": "把本机文件传到手机：upload（本机路径），to（手机上的文件夹，默认 Download），overwrite",
    "install": "安装本机的 APK：apk（本机路径）。系统会弹确认，接着用 look 看、tap 点安装",
    "uninstall": "卸载 App：package。系统会弹确认，接着用 look 看、tap 点确定",
    "notifications": "最近的通知：可选 package（只看这个 App 的）、limit",
}


class Problem(Exception):
    pass


def find(peers, name):
    """按名字找手机。只接了一台时可以不写名字。返回 (手机, 找不到的原因)。"""
    ps = peers.phones()
    if not ps:
        return None, "用户还没有接入手机：请用户在手机上的 ccim App 里打开「手机接入」。"
    name = str(name or "").strip()
    if not name and len(ps) == 1:
        return ps[0], None
    hit = [p for p in ps if p["name"] == name or p["id"] == name] or [p for p in ps if name and name.lower() in p["name"].lower()]
    if len(hit) == 1:
        return hit[0], None
    names = "、".join(f"「{p['name']}」" for p in ps)
    return None, (f"「{name}」对应了好几台，写完整的名字。" if hit else f"没有叫「{name}」的手机。" if name else "接了好几台手机，写上用哪台。") + f"能用的：{names}"


def body(args):
    """工具参数 → 发给手机的请求。本机文件（push 的 upload、install 的 apk）在这里读进来。"""
    action = str(args.get("action") or "").strip()
    if action not in ACTIONS:
        raise Problem(f"没有「{action}」这个动作。能用的：{'、'.join(ACTIONS)}")
    out = {k: v for k, v in args.items() if k not in ("phone", "upload", "apk") and v not in (None, "")}
    if action == "push":
        ups = args.get("upload")
        if not ups:
            raise Problem("push 要在 upload 里写本机文件路径。")
        try:
            out["files"] = remote.pack(ups if isinstance(ups, list) else [ups])
        except remote.Problem as e:
            raise Problem(str(e))
    if action == "install":
        p = os.path.realpath(os.path.expanduser(str(args.get("apk") or "")))
        if not args.get("apk") or not os.path.isfile(p):
            raise Problem(f"本机没有这个安装包：{p}" if args.get("apk") else "install 要在 apk 里写本机的安装包路径。")
        if os.path.getsize(p) > APK_LIMIT:
            raise Problem(f"安装包太大，最多 {APK_LIMIT // 1024 // 1024} MB。")
        with open(p, "rb") as f:
            out.update(name=os.path.basename(p), data=base64.b64encode(f.read()).decode())
    return out


def _save_shot(data):
    d = os.path.join(registry.HOME, "tmp", "phone")
    os.makedirs(d, mode=0o700, exist_ok=True)
    path = os.path.join(d, time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2) + ".jpg")
    with open(path, "wb") as f:
        f.write(base64.b64decode(data))
    return path


def _element(e):
    words = " | ".join(str(x) for x in (e.get("text"), e.get("desc")) if x)
    can = "、".join(n for k, n in (("click", "可点"), ("edit", "可输入"), ("scroll", "可滚动")) if e.get(k))
    if e.get("checked") is not None:
        can = (can + "、" if can else "") + ("已选中" if e["checked"] else "未选中")
    b = e.get("bounds") or []
    where = f" @{b[0]},{b[1]}-{b[2]},{b[3]}" if len(b) == 4 else ""
    kind = (e.get("cls") or "").rsplit(".", 1)[-1]
    return f"[{e.get('i')}] {words or '（无文字）'}" + (f" ({kind})" if kind else "") + where + (f" {can}" if can else "")


def report(name, action, r):
    """手机的回应 → 给 Agent 看的文字。截图、取回的文件存到本机，给路径。"""
    if action == "look":
        lines = [f"「{name}」当前：{r.get('label') or r.get('app') or '未知'}" + (f"（{r['app']}）" if r.get("label") and r.get("app") else "")]
        if r.get("locked"):
            lines.append("手机锁屏了，要请用户解锁后再操作。")
        if r.get("image"):
            lines.append(f"截图（用 Read 打开看，坐标就按这张图算）：{_save_shot(r['image'])}，{r.get('w')}×{r.get('h')}")
        if r.get("note"):
            lines.append(str(r["note"]))
        els = r.get("elements") or []
        lines.append(f"屏幕上的元素（{len(els)} 个，位置是截图坐标 左,上-右,下）：" if els else "没读到屏幕上的元素。")
        lines += [_element(e) for e in els]
        return "\n".join(lines)
    if action == "pull":
        got = remote.save_files(r.get("files"))
        return "取回的文件（本机路径，可以直接打开）：\n" + "\n".join(
            f"- {src} → {local}" if local else f"- {src}：{why}" for src, local, why in got) if got else "没有取回文件。"
    text = json.dumps(r, ensure_ascii=False, indent=1)
    return text if len(text) <= TEXT_LIMIT else text[:TEXT_LIMIT] + f"\n…（还有 {len(text) - TEXT_LIMIT} 字没显示，缩小范围再查）"
