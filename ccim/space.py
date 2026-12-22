"""个人空间（#542）：用户自己的待办、笔记。头像点进去看。

待办的来源：自己记的、对话里某条回答「转成待办」、对话列表里「加到待办」（#554，来源只有对话、没有那条回答）、
动态里某条结果「加到待办」（来源是 feed + run）。对话列表上的待办标识就看这个对话有没有没做完的待办，不另外存。

存在这台电脑 ~/.ccim/space/<账号>.json（主人是 owner.json），访客各看各的。几台电脑的时候，网页只找本机（S.me）那台存取。
#554 起不再有收藏：文件里老的 favs 原样留着，不读不删。
"""
import json, os, re, secrets, threading, time

from . import registry

MAX_TEXT = 20000           # 收藏的回答、笔记正文最多存多少字
MAX_TODO = 500
MAX_STAR = 500
_lock = threading.Lock()


class Problem(Exception):
    pass


def _file(acct):
    name = "owner" if not acct else "a-" + re.sub(r"[^A-Za-z0-9_-]", "_", str(acct))[:80]
    return os.path.join(registry.HOME, "space", name + ".json")


def _read(acct):
    try:
        with open(_file(acct), encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    for k in ("todos", "favs", "notes"):
        if not isinstance(d.get(k), list):
            d[k] = []
    return d


def _write(acct, d):
    p = _file(acct)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(tmp, p)


def _id():
    return secrets.token_hex(5)


def _src(src):
    """来源：哪个对话（的哪条回答），或动态里哪个任务的哪次运行。只留认识的字段。"""
    if not isinstance(src, dict):
        return None
    out = {k: str(src[k])[:200] for k in ("chat", "title", "agent", "machine", "feed", "run", "name", "branch", "via") if isinstance(src.get(k), str) and src[k]}
    m = src.get("msg")
    if out.get("chat") and isinstance(m, (int, float, str)) and m != "":
        out["msg"] = m if not isinstance(m, str) else m[:80]
    if out.get("chat"):
        out.pop("feed", None); out.pop("run", None)
        return out
    return out if out.get("feed") and out.get("run") else None


def _text(t, n):
    t = (t if isinstance(t, str) else "").strip()
    return t[:n]


# ---------- 读 ----------

TODO_CMD = re.compile(r"/todo(?=\s|$)\s*")


_POS = r"(?:放|排|挪|移|加|追加)(?:在|到)?"
_SEP = r"[，,；;、。！!\s]*"
TODO_FIRST = re.compile(_SEP + r"(?:" + _POS + r"(?:最前面|最前头|最前|前面|第一个|第一条|第一位|第一|最上面|最上|顶上)|置顶)" + _SEP)
TODO_LAST = re.compile(_SEP + _POS + r"(?:最后面|最后一个|最后一条|最后|末尾)" + _SEP)


def todo_parse(body):
    """/todo 后面的文字（#746）：默认放最前；说了「放最后」「追加到最后」才排到最后。位置说法从标题里去掉。返回 (标题, 是否放最前)。"""
    body = body or ""
    first = not TODO_LAST.search(body)
    body = TODO_LAST.sub(" ", TODO_FIRST.sub(" ", body))
    return re.sub(r"\s+", " ", body).strip(" ，,；;、。"), first


def todo_cmd(acct, text, src=None):
    """/todo 内容：直接加到待办，不经过 Agent。不是 /todo 返回 None。
    网页的引用拼在最前面（> 开头的行）：没写内容时用引用的那段当标题。"""
    text = text or ""
    head = re.match(r"(?:>[^\n]*\n)*\s*", text).end()
    m = TODO_CMD.match(text[head:])
    if not m:
        return None
    if acct:                                  # 待办是主人的
        raise Problem("这里不能加待办。")
    body, first = todo_parse(text[head + m.end():])
    if not body and head:
        body = " ".join(ln.lstrip(">").strip() for ln in text[:head].splitlines()).strip()
    if not body:
        raise Problem("在 /todo 后面写上要加的事。")
    s = dict(src) if isinstance(src, dict) else None
    if s:
        s["via"] = "cmd"
    return {**todo_add(acct, body, s, None, first, card=bool(s)), "first": first}


def view(acct, notes=True):
    """整个个人空间。"""
    d = _read(acct)
    if not notes:
        return {"todos": d["todos"]}
    return {"todos": d["todos"], "notes": sorted(d["notes"], key=lambda n: -(n.get("updated") or n.get("at") or 0))}


# ---------- 待办 ----------

def _add(d, text, src, quote=None, first=True, card=False):
    open_ = [t for t in d["todos"] if not t.get("done")]
    if len(open_) >= MAX_TODO:
        raise Problem("待办太多了，先勾掉一些。")
    item = {"id": _id(), "text": text, "done": False, "at": time.time()}
    if card and isinstance(src, dict) and src.get("chat"):
        src = dict(src, msg=card_id(item["id"]))     # /todo 在对话里留的那张卡片：「打开对话」滚到它
    if first and open_:                   # 放最前（#746）：队列按 q（没有就用 at）从早到晚排，比所有没做完的都早一点
        item["q"] = min(t.get("q") or t.get("at") or 0 for t in open_) - 1
    s = _src(src)
    if s:
        item["src"] = s
        q = _text(quote, QUOTE_MAX)
        if q:
            item["quote"] = q             # 加的时候那条回答 / 动态的原话（#588），待办里看得到当时说了什么
    d["todos"].insert(0, item)
    return item


QUOTE_MAX = 400


def card_id(tid):
    """/todo 在对话里留的待办卡片的记录编号（#746）。"""
    return "t-" + tid


def todo_add(acct, text, src=None, quote=None, first=True, card=False):
    """first：放在所有没做完的前面，新加的默认都这样（#746）；/todo 里说了「放最后」才传 False 追加到最后。"""
    text = _text(text, 500)
    if not text:
        raise Problem("先写点什么。")
    with _lock:
        d = _read(acct)
        item = _add(d, text, src, quote, first, card)
        _write(acct, d)
    return {"item": item}


def todo_chat(acct, chat, on, src=None, text=None):
    """对话列表里的「加到待办」/「完成待办」（#554）。
    加：这个对话已经有没做完的待办就不再加；没有就加一条，内容是对话标题。
    完成：这个对话名下没做完的待办（包括从某条回答转来的）全部勾掉，返回勾掉的编号，好撤销。"""
    if not isinstance(chat, str) or not chat:
        raise Problem("找不到这个对话。")
    with _lock:
        d = _read(acct)
        # /todo、Agent 用 add_todo 记的（带 via）只是顺手在这个对话里记下的另一件事，不算「这个对话本身的待办」，对话完成时不跟着勾掉
        mine = [t for t in d["todos"] if not t.get("done") and (t.get("src") or {}).get("chat") == chat
                and not (t.get("src") or {}).get("via")]
        if on:
            if mine:
                return {"item": mine[0]}
            s = dict(src) if isinstance(src, dict) else {}
            s["chat"] = chat
            s.pop("msg", None)
            item = _add(d, _text(text, 500) or _text(s.get("title"), 500) or "对话", s)
            _write(acct, d)
            return {"item": item}
        now = time.time()
        for t in mine:
            t["done"], t["done_at"] = True, now
        if mine:
            _write(acct, d)
        return {"ids": [t["id"] for t in mine]}


def todo_set(acct, tid, done=None, text=None, defer=None, branch=None):
    """defer：延后到最后（#667，待办按 q 从早到晚一件件处理，延后就把 q 改成现在、记一次 defer）；
    branch：回复时从原话分出来接着聊的对话（#667），之后打开这条待办就是它。"""
    with _lock:
        d = _read(acct)
        t = next((x for x in d["todos"] if x.get("id") == tid), None)
        if not t:
            raise Problem("这条待办已经不在了。")
        if done is not None:
            t["done"] = bool(done)
            if t["done"]:
                t["done_at"] = time.time()
            else:
                t.pop("done_at", None)
        if defer == -1:                   # 撤销延后：放回原来的位置
            if "q_prev" in t:
                q = t.pop("q_prev")
                t.pop("q", None) if q is None else t.update(q=q)
            t["defer"] = max(0, int(t.get("defer") or 0) - 1)
        elif defer:
            t["q_prev"] = t.get("q")
            t["q"] = time.time()
            t["defer"] = int(t.get("defer") or 0) + 1
        if isinstance(branch, str) and branch and t.get("src"):
            t["src"]["branch"] = branch[:200]
        if text is not None:
            text = _text(text, 500)
            if not text:
                raise Problem("待办不能是空的。")
            t["text"] = text
        _write(acct, d)
    return {"item": t}


def todo_del(acct, tid):
    with _lock:
        d = _read(acct)
        d["todos"] = [x for x in d["todos"] if x.get("id") != tid]
        _write(acct, d)
    return {}


def todo_restore(acct, item):
    """撤销删除：原样放回去。"""
    if not isinstance(item, dict) or not item.get("id") or not _text(item.get("text"), 500):
        raise Problem("没法撤销了。")
    with _lock:
        d = _read(acct)
        if not any(x.get("id") == item["id"] for x in d["todos"]):
            keep = {"id": str(item["id"])[:20], "text": _text(item["text"], 500), "done": bool(item.get("done")),
                    "at": item.get("at") if isinstance(item.get("at"), (int, float)) else time.time()}
            for k in ("q", "defer", "q_prev"):
                if isinstance(item.get(k), (int, float)):
                    keep[k] = item[k]
            if keep["done"]:
                keep["done_at"] = item.get("done_at") if isinstance(item.get("done_at"), (int, float)) else time.time()
            s = _src(item.get("src"))
            if s:
                keep["src"] = s
                q = _text(item.get("quote"), QUOTE_MAX)
                if q:
                    keep["quote"] = q
            d["todos"].append(keep)
            d["todos"].sort(key=lambda x: -(x.get("at") or 0))
            _write(acct, d)
    return {}


# ---------- 笔记 ----------

def note_save(acct, nid, title, body):
    title, body = _text(title, 200), (body if isinstance(body, str) else "")[:MAX_TEXT]
    now = time.time()
    with _lock:
        d = _read(acct)
        n = next((x for x in d["notes"] if x.get("id") == nid), None) if nid else None
        if nid and not n:
            raise Problem("这篇笔记已经删掉了。")
        if not n:
            n = {"id": _id(), "at": now}
            d["notes"].insert(0, n)
        n.update(title=title, body=body, updated=now)
        _write(acct, d)
    return {"item": n}


def note_del(acct, nid):
    with _lock:
        d = _read(acct)
        d["notes"] = [x for x in d["notes"] if x.get("id") != nid]
        _write(acct, d)
    return {}


def transfers(acct, upload=None):
    """文件传输助手只接收上传处理器刚写完的文件，不经过 Agent。"""
    with _lock:
        d = _read(acct)
        rows = d.setdefault("transfers", [])
        if upload is not None:
            rows.append({"name": upload["name"], "size": upload["size"],
                         "path": upload["key"], "at": int(time.time())})
            _write(acct, d)
        return {"files": rows}


def transfer_ok(acct, path, directory):
    return (os.path.dirname(os.path.realpath(path)) == os.path.realpath(directory)
            and os.path.isfile(path) and not os.path.islink(path)
            and any(row["path"] == path for row in transfers(acct)["files"]))


def me(acct):
    """「我的」（#898）：头像、昵称、给员工的说明、收藏。存在这台，换设备打开都一样。"""
    d = _read(acct)
    return {"avatar": d.get("avatar", ""), "nick": d.get("nick", ""), "ai": d.get("ai") or {}, "stars": d.get("stars") or []}


def set_me(acct, nick=None, ai=None):
    with _lock:
        d = _read(acct)
        if isinstance(nick, str):
            d["nick"] = " ".join(nick.split())[:32]
        if isinstance(ai, dict):
            d["ai"] = clean_ai(ai)
        _write(acct, d)
    return me(acct)


def clean_ai(ai):
    return {k: ai[k].strip()[:600] for k in ("call", "work", "style") if isinstance(ai.get(k), str) and ai[k].strip()}


def ai_note(ai):
    """用户在「我的 → AI 个性化」写的，接在单聊的话后面交给员工，不进聊天记录。"""
    ai = clean_ai(ai) if isinstance(ai, dict) else {}
    rows = [name + "：" + ai[k] for k, name in (("call", "怎么称呼用户"), ("work", "用户的工作背景"), ("style", "用户喜欢的回答方式")) if k in ai]
    return "（用户的个人偏好，这个对话里都照着做，不用复述：\n" + "\n".join(rows) + "）" if rows else ""


def star(acct, item, on):
    """收藏一条回答：留文字副本，原对话删了也还在。item：{key, chat, machine, msg, title, text}。"""
    if not isinstance(item, dict) or not isinstance(item.get("key"), str) or not item["key"]:
        raise Problem("找不到这条回答。")
    key = item["key"][:300]
    with _lock:
        d = _read(acct)
        rows = [x for x in d.get("stars") or [] if x.get("key") != key]
        if on:
            text = item.get("text")
            if not isinstance(text, str) or not text.strip():
                raise Problem("这条回答没有文字，收藏不了。")
            if len(rows) >= MAX_STAR:
                raise Problem(f"最多收藏 {MAX_STAR} 条，先取消几条。")
            row = {"key": key, "text": text[:MAX_TEXT], "at": int(time.time())}
            row.update({k: str(item[k])[:200] for k in ("chat", "machine", "msg", "title") if item.get(k)})
            rows.insert(0, row)
        d["stars"] = rows
        _write(acct, d)
    return {"stars": rows}


def set_avatar(acct, data):
    """只存浏览器生成的 JPEG 缩略图。空字符串表示恢复默认。"""
    import base64
    if not isinstance(data, str) or len(data) > 96 * 1024:
        raise Problem("请选择较小的头像图片。")
    if data:
        try:
            raw = base64.b64decode(data, validate=True)
        except ValueError:
            raise Problem("头像图片格式不正确。") from None
        if not raw.startswith(b"\xff\xd8\xff") or not raw.endswith(b"\xff\xd9"):
            raise Problem("头像图片格式不正确。")
    with _lock:
        d = _read(acct)
        if data:
            d["avatar"] = data
        else:
            d.pop("avatar", None)
        _write(acct, d)
    return {"avatar": data}
