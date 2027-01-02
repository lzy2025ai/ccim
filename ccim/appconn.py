"""接入 ccim 的外部应用（#616）：连接登记、应用开着时给 Agent 提供的工具、工具调用的往返。

登记存在 ~/.ccim/connected_apps.json（旧的「应用」用的是 ~/.ccim/apps/，两回事）：{应用编号: {id, name, origin, at, seen, key, icon?, color?}}。
name、icon、color 是应用自己报的（#1015）：重新登记、嵌入页登记工具时更新，应用卡片按它显示，不用 Agent 每次自己填。
origin 是应用里嵌对话页的那一层页面的来源（如 app://obsidian.md）：本机网页只许它嵌，应用桥也只认它发来的消息。
key 是登记时发给应用的凭据（#724）：应用调本机接口时放在 X-CCIM-App 头里，平台按这个应用处理，不再查请求是哪个进程发的。
只在登记时交给应用，列表、info 里都不给；断开时作废。

工具只在内存里：应用开着的嵌入页登记（tools），每 30 秒报一次在线（ping），90 秒没报就当下线。
Agent 调用时平台发推送 app_call 给那个嵌入页，嵌入页交给应用、拿到结果再交回来（result）。
"""
import json
import os
import re
import secrets
import threading
import time
from concurrent.futures import Future
from urllib.parse import urlparse

from . import registry

ONLINE = 90                                   # 这么久没报在线就当应用关了
CALL_TIMEOUT = 60
MAX_TOOLS = 30
SCHEMA_MAX = 20000
_lock = threading.Lock()


class Problem(ValueError):
    pass


def _file():
    return os.path.join(registry.HOME, "connected_apps.json")


def _read():
    try:
        with open(_file(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(d):
    tmp = _file() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, _file())


def clean_id(v):
    v = re.sub(r"[^\w.-]", "", str(v or ""))[:64]
    return v if re.match(r"\w", v) else ""


def clean_name(v):
    return " ".join(str(v or "").split())[:40]


def clean_origin(v):
    """宿主页面的来源：scheme://host[:port]，不带路径。认不出返回空。"""
    v = str(v or "").strip()
    if not v or any(c in v for c in " \t\r\n;,'\"*"):
        return ""
    u = urlparse(v)
    if not re.fullmatch(r"[a-z][a-z0-9+.-]*", (u.scheme or "").lower()) or not u.netloc or u.path not in ("", "/") or u.query or u.fragment:
        return ""
    if not re.fullmatch(r"[A-Za-z0-9.-]+(:\d{1,5})?", u.netloc):
        return ""
    return f"{u.scheme.lower()}://{u.netloc.lower()}"


def clean_back(v):
    """连上后跳回应用的地址：只收应用自己的协议（如 obsidian://），不收网页地址。"""
    v = str(v or "").strip()
    m = re.match(r"([a-z][a-z0-9+.-]*):", v.lower())
    if not m or m.group(1) in ("http", "https", "javascript", "data", "file", "blob", "about", "vbscript") or len(v) > 500 \
            or any(c in v for c in " \t\r\n<>\"'"):
        return ""
    return v


def clean_icon(v):
    """应用图标：http / https 图片链接、本机图片的绝对路径，或一两个字、一个 emoji。认不出返回空。"""
    v = str(v or "").strip()
    if not v or len(v) > 2000 or re.search(r"[\x00-\x1f]", v):
        return ""
    if re.match(r"https?://", v, re.I):
        return v if not re.search(r"\s", v) else ""
    if v.startswith(("/", "~")):
        return v if re.search(r"\.(png|jpe?g|gif|webp)$", v, re.I) else ""
    return v if len(v) <= (8 if not v.isascii() else 2) and " " not in v else ""


def clean_color(v):
    v = str(v or "").strip()
    return v if re.fullmatch(r"#[0-9a-fA-F]{6}", v) else ""


def device_name(agent):
    """连接页开在哪种设备的浏览器里：应用没给设备名时用。"""
    ua = str(agent or "")
    for key, name in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "安卓手机" if "Mobile" in ua else "安卓平板"),
                      ("Macintosh", "Mac"), ("Windows", "Windows 电脑"), ("Linux", "Linux 电脑")):
        if key in ua:
            return name
    return ""


# ---------- 应用里默认关的功能（#982） ----------
# 以后加的功能，只要会改变应用开的对话的行为（像中英翻译那样），就在这里登记名字，做的地方用 wants 判断：
# 应用在 temp.app.features（嵌入页是 init 的 features）里写了才生效。网页里的新入口登记在 web.html 的 APP_FEATURES，名字别重复。
FEATURES = {                                  # 名字 → 一句说明；docs/应用接入.md「新功能默认关」里也要写
    "ship_card": "开了 PR 后对话里出上线确认卡片（#1073）",
    "auto_compact": "长对话按「设置 → 对话」里的设置自动压缩，空闲时也压缩（#686）",
}


def clean_features(v):
    return [f for f in dict.fromkeys(v) if isinstance(f, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,39}", f)][:50] if isinstance(v, list) else []


def owner(chats, cid):
    """这个对话是哪个应用开的：返回记着应用的那条对话记录，不是应用开的返回 None。
    按对话算，从网页里接着聊也一样；它里面 @ 的成员、侧边对话、分叉、派出去的任务跟着它。"""
    for _ in range(8):
        m = chats.get(cid)
        if not isinstance(m, dict):
            return None
        if app_in(m) or m.get("bg_task") or m.get("app_run"):   # app_run：应用建的定时任务
            return m
        cid = next((m[k] for k in ("mention_of", "side_of", "shown_in", "parent", "dispatched_from") if m.get(k)), None)
    return None


def app_in(m):
    return (m.get("temp") or {}).get("app") or m.get("app")


def wants(chats, cid, name):
    """新功能在这个对话里开不开：不是应用开的照常开；应用开的，应用声明了要才开。"""
    if name not in FEATURES:
        raise KeyError(f"先在 appconn.FEATURES 里登记：{name}")
    m = owner(chats, cid)
    app = app_in(m) if m else None
    return m is None or isinstance(app, dict) and name in (app.get("features") or [])


# ---------- 登记（本机） ----------

def _public(a):
    return {k: v for k, v in a.items() if k != "key"} if a else a


def listing():
    return sorted((_public(a) for a in _read().values()), key=lambda a: a.get("at") or 0)


def get(app_id):
    return _public(_read().get(clean_id(app_id)))


def by_key(key):
    """带这个凭据的是哪个应用（编号），对不上返回 None。"""
    key = str(key or "")
    if not key:
        return None
    for a in _read().values():
        if a.get("key") and secrets.compare_digest(str(a["key"]), key):
            return a["id"]
    return None


def origins():
    return sorted({a["origin"] for a in _read().values() if a.get("origin")})


def connect(app_id, name, origin, icon=None, color=None):
    """登记应用，返回 (登记信息, 凭据)。重新登记时凭据不变，免得同一个应用开着的别的窗口失效。
    icon、color 没给或认不出时留着原来的（不报这两样的旧应用照常）。"""
    aid, nm, org = clean_id(app_id), clean_name(name), clean_origin(origin)
    if not aid:
        raise Problem("缺少应用编号。")
    if not org:
        raise Problem("应用的来源不对，从应用里重新发起连接。")
    with _lock:
        d = _read()
        old = d.get(aid) or {}
        d[aid] = {"id": aid, "name": nm or old.get("name") or aid, "origin": org, "at": old.get("at") or time.time(),
                  "seen": old.get("seen"), "key": old.get("key") or secrets.token_urlsafe(24)}
        for k, v in (("icon", clean_icon(icon) or old.get("icon")), ("color", clean_color(color) or old.get("color"))):
            if v:
                d[aid][k] = v
        _write(d)
    return _public(d[aid]), d[aid]["key"]


def update(app_id, name=None, icon=None, color=None):
    """应用报了自己现在的名字、图标、底色（#1015）：和登记的不一样就更新。没登记过的不管；没给、认不出的不动。"""
    aid = clean_id(app_id)
    new = {k: v for k, v in (("name", clean_name(name)), ("icon", clean_icon(icon)), ("color", clean_color(color))) if v}
    if new.get("name") == aid:                # 嵌入页没给名字时拿编号顶上，不算改名
        new.pop("name")
    with _lock:
        d = _read()
        if aid not in d or all(d[aid].get(k) == v for k, v in new.items()):
            return False
        d[aid].update(new)
        _write(d)
    return True


def identity(app):
    """按编号或名字找已连接的应用，返回 {id, name, icon, color}（icon、color 没报过是 None）；找不到返回 None。"""
    key = str(app or "").strip()
    if not key:
        return None
    d = _read()
    a = d.get(clean_id(key)) if clean_id(key) == key else None
    a = a or next((x for x in d.values() if isinstance(x, dict) and str(x.get("name") or "").lower() == key.lower()), None)
    if not isinstance(a, dict) or not a.get("id"):
        return None
    return {"id": a["id"], "name": a.get("name") or a["id"], "icon": a.get("icon"), "color": a.get("color")}


def disconnect(app_id):
    aid = clean_id(app_id)
    with _lock:
        d = _read()
        if d.pop(aid, None) is None:
            raise Problem("没有这个应用。")
        _write(d)
    return aid


def touch(app_id):
    aid = clean_id(app_id)
    with _lock:
        d = _read()
        if aid in d and time.time() - (d[aid].get("seen") or 0) > 60:   # 一分钟记一次就够
            d[aid]["seen"] = time.time()
            _write(d)


# ---------- 应用开着时提供的工具 ----------

def clean_tools(tools):
    if not isinstance(tools, list):
        raise Problem("tools 要是列表。")
    out, names = [], set()
    for t in tools[:MAX_TOOLS]:
        if not isinstance(t, dict):
            continue
        name = str(t.get("name") or "")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name) or name in names:
            continue
        schema = t.get("input_schema") if isinstance(t.get("input_schema"), dict) else {"type": "object", "properties": {}}
        if len(json.dumps(schema, ensure_ascii=False)) > SCHEMA_MAX:
            continue
        names.add(name)
        out.append({"name": name, "description": str(t.get("description") or "")[:1000], "input_schema": schema})
    return out


class Live:
    """在线的应用：应用编号 → {name, client, tools, seen}。一个应用同时只认最近登记的那个嵌入页。"""

    def __init__(self, publish):
        self.publish = publish
        self.on_change = None                 # 应用上线、下线时调（应用编号），平台用它让网页刷新（#1048）
        self.apps = {}
        self.calls = {}                       # 调用编号 → (Future, 应用, 嵌入页)
        self.lock = threading.Lock()

    def register(self, app_id, name, client, tools):
        aid, cl = clean_id(app_id), str(client or "")[:64]
        if not aid or not cl:
            raise Problem("缺少应用或页面编号。")
        with self.lock:
            fresh = aid not in self.online_ids()
            self.apps[aid] = {"name": clean_name(name) or aid, "client": cl, "tools": clean_tools(tools), "seen": time.time()}
            n = len(self.apps[aid]["tools"])
        if fresh and self.on_change:
            self.on_change(aid)
        return {"tools": n}

    def online_ids(self):
        now = time.time()
        return {k for k, v in self.apps.items() if now - v["seen"] <= ONLINE}

    def ping(self, app_id, client):
        aid = clean_id(app_id)
        with self.lock:
            a = self.apps.get(aid)
            if not a or a["client"] != str(client or ""):
                return {"ok": False}           # 平台重启过、被别的页面顶掉了：页面重新登记
            fresh = aid not in self.online_ids()
            a["seen"] = time.time()
        if fresh and self.on_change:           # 隔了很久才报（电脑睡眠醒来）：中间已经当它关了，和重新登记一样通知（#1048）
            self.on_change(aid)
        return {"ok": True}

    def bye(self, app_id, client):
        gone = False
        with self.lock:
            a = self.apps.get(clean_id(app_id))
            if a and a["client"] == str(client or ""):
                self.apps.pop(clean_id(app_id), None)
                gone = True
        if gone and self.on_change:
            self.on_change(clean_id(app_id))
        return {}

    def drop(self, app_id):
        with self.lock:
            self.apps.pop(clean_id(app_id), None)

    def online(self):
        now = time.time()
        with self.lock:
            return {k: dict(v) for k, v in self.apps.items() if now - v["seen"] <= ONLINE}

    def find(self, app):
        """按编号或名字找在线的应用。"""
        on = self.online()
        key = str(app or "").strip()
        if key in on:
            return key, on[key]
        for k, v in on.items():
            if v["name"] == key or v["name"].lower() == key.lower():
                return k, v
        return None, None

    def call(self, app, tool, args, timeout=CALL_TIMEOUT):
        """交给应用执行，等结果（阻塞，放在线程里调）。返回 (成功, 文字)。"""
        aid, a = self.find(app)
        if not a:
            return False, f"应用「{app}」现在没开着。用 app_tools 看哪些应用在线。"
        if tool not in {t["name"] for t in a["tools"]}:
            return False, f"「{a['name']}」没有 {tool} 这个工具。用 app_tools 看它有哪些。"
        cid = secrets.token_hex(8)
        fut = Future()
        with self.lock:
            self.calls[cid] = (fut, aid, a["client"])
        try:
            self.publish({"type": "app_call", "app": aid, "client": a["client"], "call": cid, "tool": tool,
                          "args": args if isinstance(args, dict) else {}})
            try:
                ok, out = fut.result(timeout)
            except Exception:
                return False, f"「{a['name']}」{timeout} 秒内没有回应。"
            return ok, out
        finally:
            with self.lock:
                self.calls.pop(cid, None)

    def result(self, call_id, ok, value):
        with self.lock:
            c = self.calls.get(str(call_id or ""))
        if not c:
            return {"ok": False}
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False)
        if not c[0].done():
            c[0].set_result((bool(ok), value[:200000]))
        return {"ok": True}
