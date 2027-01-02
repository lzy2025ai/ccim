"""上线完成后对话里的说明（#1208）：哪些需求、有没有生效、各进程的情况。
网页画成折叠卡片（web.html 的 liveCard），别的渠道和旧网页用 text() 的文字。
需求的名字从推送记录（devpanel.load_notes）里找：上线、重启两边只传编号，重启后的新进程也读得到；找不到就只写编号。"""
import re

LABEL = "上线 "


def tags(label):
    """重启说明的 label（「上线 #1、撤回 #2」）里的编号；不是上线的返回 []。"""
    return [t for t in label[len(LABEL):].split("、") if t] if (label or "").startswith(LABEL) else []


def build(tags, later=None, procs=None):
    """later：还没生效时写什么时候生效；procs：[{name, ok, text}]。"""
    from . import devpanel
    known = {devpanel._tag(x): x for x in (devpanel.load_notes() or {}).get("items") or []}
    items = []
    for t in tags:
        tag = "#" + t.split("#")[-1]
        x = known.get(tag) or {}
        url = x.get("url") or ""
        if x.get("issue"):
            url = re.sub(r"/pull/\d+$", f"/issues/{x['issue']}", url)
        title = re.sub(r"\s*\(?#\d+\)?", "", x.get("title") or "").strip()
        items.append({"tag": tag, "title": title, "url": url, "revert": t.startswith("撤回")})
    return {"items": items, "later": later or "", "procs": procs or []}


def text(live):
    def one(x):
        return " ".join(s for s in ("撤回" if x["revert"] else "", x["tag"], x["title"]) if s)
    items = live["items"]
    out = f"已上线 {one(items[0])}" if len(items) == 1 and not items[0]["revert"] else "已上线：\n" + "\n".join(f"- {one(x)}" for x in items)
    if live["later"]:
        out += "\n\n" + live["later"] + "。"
    if live["procs"]:
        out += "\n\n" + "\n".join(f"- {x['name']}{x['text']}" for x in live["procs"])
    return out
