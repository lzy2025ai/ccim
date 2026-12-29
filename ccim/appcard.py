"""对话里的应用卡片（#943）：Agent 把独立应用里的内容和入口发成一张卡片。

字段说明见 docs/应用接入.md。图标、封面在发的时候取一份存下来：应用多半只在本机开着，手机上、应用关了以后也要看得到。
"""
import os, re, urllib.request, uuid
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

MAX_STATS, MAX_ITEMS, MAX_BUTTONS = 4, 6, 3
IMAGE_LIMIT, IMAGE_TIMEOUT = 8 << 20, 8


class Problem(Exception):
    pass


def link(v, what):
    """http / https 的完整链接，别的抛 Problem。"""
    v = str(v or "").strip()
    try:
        u = urlsplit(v)
        ok = u.scheme.lower() in ("http", "https") and u.hostname and (u.port or True)
    except ValueError:
        ok = False
    if not ok or re.search(r"[\s\x00-\x1f\\]", v) or len(v) > 2000:
        raise Problem(f"{what}要写完整的 http 或 https 链接。")
    return v


def is_local(url):
    """只有应用所在的那台电脑打得开的地址（网页里 cardLocal 同一口径）。"""
    h = (urlsplit(url).hostname or "").lower()
    return h == "localhost" or h.endswith(".localhost") or h in ("::1", "0.0.0.0") or bool(re.fullmatch(r"127(\.\d+){3}", h))


def _text(v, limit):
    s = re.sub(r"\s+", " ", str(v if v is not None else "")).strip()
    return s if len(s) <= limit else s[:limit - 1].rstrip() + "…"


def _rows(args, key, limit, what):
    v = args.get(key) or []
    if not isinstance(v, list) or any(not isinstance(x, dict) for x in v):
        raise Problem(f"{key} 要是列表，每一项是一个对象。")
    if len(v) > limit:
        raise Problem(f"{what}最多 {limit} 个，挑最要紧的放。")
    return v


def clean(args, lookup=None):
    """整理工具参数。icon、cover 先原样留着（链接、本机路径或一两个字），由 store_images 换成存好的图片。
    app 写的是已连接应用的编号或名字时（#1015），名字、图标、底色用连接登记里的（lookup，默认 appconn.identity），不用 Agent 填的。"""
    reg = (lookup or _identity)(args.get("app"))
    if reg:
        args = {**{k: v for k, v in args.items() if k not in ("icon", "color")}, "app": reg["name"],
                **{k: reg[k] for k in ("icon", "color") if reg.get(k)}}
    card = {"name": _text(args.get("app"), 30), "title": _text(args.get("title"), 80)}
    if not card["name"] or not card["title"]:
        raise Problem("app（应用名）和 title（标题）都要写。")
    if args.get("desc"):
        card["desc"] = _text(args["desc"], 200)
    icon = str(args.get("icon") or "").strip()
    if icon:
        card["icon"] = icon
        if reg and reg.get("icon"):
            card["icon_reg"] = True           # 应用自己登记的图标：本机路径不受项目目录的限制
    color = str(args.get("color") or "").strip()
    if color:
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            raise Problem("color 写成 #RRGGBB，比如 #E4572E。")
        card["color"] = color
    stats = []
    for x in _rows(args, "stats", MAX_STATS, "数字"):
        s = {"label": _text(x.get("label"), 12), "value": _text(x.get("value"), 10)}
        if not s["label"] or not s["value"]:
            raise Problem("stats 里每一项要写 label（名称）和 value（数字）。")
        stats.append(s)
    items = []
    for x in _rows(args, "items", MAX_ITEMS, "条目"):
        it = {"title": _text(x.get("title"), 120)}
        if not it["title"]:
            raise Problem("items 里每一条要写 title。")
        if x.get("sub"):
            it["sub"] = _text(x["sub"], 80)
        if x.get("url"):
            it["url"] = link(x["url"], "条目的 url ")
        if x.get("cover"):
            it["cover"] = str(x["cover"]).strip()
        items.append(it)
    buttons = [{"text": _text(x.get("text"), 16), "url": link(x.get("url"), "按钮的 url ")}
               for x in _rows(args, "buttons", MAX_BUTTONS, "按钮")]
    if not buttons or any(not b["text"] for b in buttons):
        raise Problem("buttons 要有 1 到 3 个，每个写 text（按钮上的字）和 url。")
    card.update({k: v for k, v in (("stats", stats), ("items", items), ("buttons", buttons)) if v})
    return card


def _identity(app):
    from . import appconn
    return appconn.identity(app)


def _kind(data):
    """按内容认图片，返回扩展名；不是常见的图片返回 None。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def _fetch(src):
    if re.match(r"https?://", src, re.I):
        # 本机地址不走系统代理
        op = urllib.request.build_opener(*([urllib.request.ProxyHandler({})] if is_local(src) else []))
        with op.open(urllib.request.Request(src, headers={"User-Agent": "Mozilla/5.0"}), timeout=IMAGE_TIMEOUT) as r:
            return r.read(IMAGE_LIMIT + 1)
    with open(src, "rb") as f:
        return f.read(IMAGE_LIMIT + 1)


def _is_image_src(v):
    return bool(re.match(r"https?://", v, re.I)) or v.startswith(("/", "~", "./")) or bool(re.search(r"\.(png|jpe?g|gif|webp)$", v, re.I))


def store_images(card, folder, sendable):
    """取图标、封面存进 folder。sendable(路径) → (绝对路径, 不能发的原因)，本机文件和 send_file 同一套限制。
    返回 (卡片, 没取到的图片说明)。"""
    card = dict(card, items=[dict(x) for x in card.get("items") or []])
    if not card["items"]:
        card.pop("items")
    jobs = []
    icon, trusted = card.pop("icon", ""), card.pop("icon_reg", False)
    if icon and _is_image_src(icon):
        jobs.append((card, "icon_img", icon, "图标", trusted))
    elif icon:
        card["icon"] = icon[:8] if len(icon) <= 8 and not icon.isascii() else icon[:2]   # 一个 emoji 可能由好几个字符组成
    for it in card.get("items") or []:
        src = it.pop("cover", None)
        if src:
            jobs.append((it, "cover", src, f"「{it['title'][:20]}」的封面", False))

    def one(job):
        to, key, src, what, trusted = job
        try:
            if trusted and not re.match(r"https?://", src, re.I):
                src = os.path.expanduser(src)
            elif not re.match(r"https?://", src, re.I):
                src, bad = sendable(src)
                if bad:
                    return f"{what}：{bad}"
            data = _fetch(src)
            ext = _kind(data)
            if not ext or len(data) > IMAGE_LIMIT:
                return f"{what}：" + ("图片太大" if ext else "不是 PNG、JPEG、GIF、WebP 图片")
            os.makedirs(folder, exist_ok=True)
            dest = os.path.join(folder, f"{uuid.uuid4().hex[:10]}-card{ext}")
            with open(dest, "wb") as f:
                f.write(data)
            to[key] = dest
        except Exception as e:              # 应用没开、超时、地址写错：卡片照发，那里显示占位
            return f"{what}：取不到（{e}）"

    with ThreadPoolExecutor(8) as ex:
        missed = [m for m in ex.map(one, jobs) if m]
    return card, missed


def as_text(card):
    """文字版：飞书、微信里发的，也给群里别的 Agent 看。"""
    out = [f"**{card['name']} · {card['title']}**"]
    if card.get("desc"):
        out.append(card["desc"])
    if card.get("stats"):
        out.append("　".join(f"{s['label']} {s['value']}" for s in card["stats"]))
    if card.get("items"):
        out.append("\n".join("- " + it["title"] + (f"（{it['sub']}）" if it.get("sub") else "") for it in card["items"]))
    out.append("\n".join(f"{b['text']}{'（在电脑上打开）' if is_local(b['url']) else ''}：{b['url']}" for b in card.get("buttons") or []))
    return "\n\n".join(out)


def paths(rec):
    """这张卡片用到的图片（/api/file 放行用）。"""
    return [p for p in [rec.get("icon_img")] + [x.get("cover") for x in rec.get("items") or []] if p]


FIELDS = ("name", "icon", "icon_img", "color", "title", "desc", "stats", "items", "buttons", "text")
