"""定时任务的结果写进笔记（#847）：应用（Obsidian 插件）建的定时任务带 dest，跑完由 ccim 写，Obsidian 关着也能写。
认结果、块的格式、写在任务行下面的规则和插件（ccim-obsidian 的 src/collab.ts：resultOf、asCallout、placement）一致，改的话两边一起改。"""
import datetime as dt
import os
import re
import tempfile
import threading
import uuid

KINDS = ("below", "daily", "append", "folder")
UNREAD = "|new"
TASK_ID = re.compile(r"\s\^(t-[a-z0-9]{4,})(?=\s|$)")
BLOCK = re.compile(r"t-[a-z0-9]{4,}")
TITLE = re.compile(r"^\s*(?:\*\*)?标题[:：]")
LIST = re.compile(r"^\s*([-*+]|\d+[.)])\s")
_lock = threading.Lock()


class WriteError(Exception):
    pass


def _rel(p, what):
    """仓库里的相对路径：统一成 /，不能是绝对路径、不能用 .. 出仓库。"""
    if not isinstance(p, str):
        raise ValueError(what)
    p = p.replace("\\", "/").strip().strip("/")
    parts = [x for x in p.split("/") if x not in ("", ".")]
    if any(x == ".." for x in parts):
        raise ValueError(what)
    return "/".join(parts)


def clean_dest(d):
    """校验 dest，返回干净的一份；不对抛 ValueError（说明给用户看）。"""
    if not isinstance(d, dict) or d.get("kind") not in KINDS:
        raise ValueError("写入位置不对。")
    vault = d.get("vault")
    if not isinstance(vault, str) or not os.path.isabs(vault):
        raise ValueError("写入位置的仓库路径不对。")
    out = {"kind": d["kind"], "vault": os.path.normpath(vault)}
    if d["kind"] == "daily":
        day = d.get("daily") if isinstance(d.get("daily"), dict) else {}
        fmt = day.get("format") or "YYYY-MM-DD"
        if not isinstance(fmt, str) or ".." in fmt:
            raise ValueError("日记的日期格式不对。")
        out["daily"] = {"folder": _rel(day.get("folder") or "", "日记文件夹不对。"), "format": fmt}
        if day.get("template"):               # 日记模板：新建当天日记时用
            t = _rel(day["template"], "日记模板的路径不对。")
            if t:
                out["daily"]["template"] = t if t.endswith(".md") else t + ".md"
        return out
    path = _rel(d.get("path"), "写入位置的路径不对。")
    if not path:
        raise ValueError("写入位置的路径不对。")
    if d["kind"] in ("below", "append") and not path.endswith(".md"):
        path += ".md"
    out["path"] = path
    if d["kind"] == "below":
        b = (d.get("block") or "").lstrip("^")
        if not BLOCK.fullmatch(b):
            raise ValueError("写入位置要带任务行的编号。")
        out["block"] = b
    return out


def clean_origin(o):
    if not isinstance(o, dict):
        raise ValueError("建任务的笔记不对。")
    vault = o.get("vault")
    if not isinstance(vault, str) or not os.path.isabs(vault):
        raise ValueError("建任务的笔记不对。")
    out = {"vault": os.path.normpath(vault), "path": _rel(o.get("path") or "", "建任务的笔记不对。")}
    b = (o.get("block") or "").lstrip("^")
    if b:
        if not BLOCK.fullmatch(b):
            raise ValueError("建任务的笔记不对。")
        out["block"] = b
    return out


def day_name(fmt, when):
    """按 Obsidian（moment）的日期格式出文件名：认 YYYY YY MM M DD D HH mm ss，[ ] 里的原样保留。"""
    out, i = [], 0
    toks = (("YYYY", "%Y"), ("YY", "%y"), ("MM", "%m"), ("DD", "%d"), ("HH", "%H"), ("mm", "%M"), ("ss", "%S"))
    while i < len(fmt):
        if fmt[i] == "[":
            j = fmt.find("]", i)
            if j > 0:
                out.append(fmt[i + 1:j])
                i = j + 1
                continue
        for t, code in toks:
            if fmt.startswith(t, i):
                out.append(when.strftime(code))
                i += len(t)
                break
        else:
            if fmt[i] == "M":
                out.append(str(when.month))
            elif fmt[i] == "D":
                out.append(str(when.day))
            else:
                out.append(fmt[i])
            i += 1
    return "".join(out)


def result_of(text):
    """回答里从「标题：」那行起是结果；没有这行（「等后台…」之类）返回 None。"""
    lines = (text or "").split("\n")
    i = next((k for k, l in enumerate(lines) if TITLE.match(l)), -1)
    return None if i < 0 else "\n".join(lines[i:]).strip()


def callout(agent, body, task):
    lines = body.split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    title = ""
    m = re.match(r"^\s*(?:\*\*)?标题[:：]\s*(.+?)(?:\*\*)?\s*$", lines[0] if lines else "")
    if m:
        title = m.group(1)
        lines.pop(0)
    elif lines and re.match(r"^\s*#{1,6}\s+", lines[0]):
        title = re.sub(r"^\s*#{1,6}\s+", "", lines.pop(0))
    meta = re.sub(r"[|\]\n\r]", "", agent or "") or "Agent"
    if not title:
        title = " ".join((task or "").split())[:24] or meta
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join([f"> [!agent|{meta}{UNREAD}]- {title}"] + ["> " + l if l.strip() else ">" for l in lines])


def _ind(l):
    return len(re.match(r"^[ \t]*", l).group(0).replace("\t", "    "))


def placement(doc, block, body):
    """写在任务行（连同它下面缩进的子项）之后：(from, to, insert, found)。任务是列表项就用空格缩进成它的子项；
    下面已有同一个 Agent 的块就整块换掉。找不到任务行放到末尾，found 为 False。"""
    lines = doc.split("\n")

    def off(n):
        return len("\n".join(lines[:n])) + (1 if n > 0 else 0)

    i = next((k for k, l in enumerate(lines) if (TASK_ID.search(l) or [None, None])[1] == block), -1)
    if i < 0:
        return len(doc), len(doc), ("\n" if doc.endswith("\n") else "\n\n") + body + "\n", False
    own = _ind(lines[i])
    m = re.match(r"^([ \t]*)([-*+]|\d+[.)])(\s+)", lines[i]) if LIST.match(lines[i]) else None
    is_list = bool(m)
    pre = m.group(1) + " " * (len(m.group(2)) + min(len(m.group(3).replace("\t", "    ")), 4)) if m else ""
    text = "\n".join(pre + l if l.strip() else "" for l in body.split("\n"))
    name = re.match(r"^> \[!agent\|([^\]]*?)(?:\|new)?\]", body).group(1)

    def same(l):
        return l.startswith(f"> [!agent|{name}]") or l.startswith(f"> [!agent|{name}{UNREAD}]")

    end = i
    for j in range(i + 1, len(lines)):
        if not lines[j].strip():
            if j + 1 < len(lines) and lines[j + 1].strip() and _ind(lines[j + 1]) > own:
                continue
            break
        if _ind(lines[j]) <= own:
            break
        end = j

    def head(h):
        return h < len(lines) and lines[h].strip().startswith("> [!agent|") and (not is_list or _ind(lines[h]) > own)

    def tail(h):
        k = h
        while k + 1 < len(lines) and lines[k + 1].strip().startswith(">") and not lines[k + 1].strip().startswith("> [!agent|") \
                and (not is_list or _ind(lines[k + 1]) > own):
            k += 1
        return k

    blocks = []
    if is_list:
        h = i + 1
        while h <= end:
            if head(h):
                k = tail(h)
                blocks.append((h, k, same(lines[h].strip())))
                h = k
            h += 1
    else:
        j = i + 1
        while True:
            h = j
            if h < len(lines) and not lines[h].strip():
                h += 1
            if not head(h):
                break
            k = tail(h)
            blocks.append((h, k, same(lines[h].strip())))
            j = k + 1
    hit = next((b for b in blocks if b[2]), None)
    if hit:
        return off(hit[0]), off(hit[1]) + len(lines[hit[1]]), text, True
    if blocks and not is_list:
        k = blocks[-1][1]
        at = off(k) + len(lines[k])
        nxt = lines[k + 1] if k + 1 < len(lines) else ""
        return at, at, "\n\n" + text + ("\n" if nxt.strip() else ""), True
    at = off(end) + len(lines[end])
    nxt = lines[end + 1] if end + 1 < len(lines) else ""
    if is_list:
        return at, at, ("\n\n" if lines[end].strip().startswith(">") else "\n") + text, True
    return at, at, "\n" + text + ("\n" if nxt.strip() else ""), True


def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _save(path, text):
    """整个文件一次写入：先写临时文件再换上去，不会只写一半。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".ccim-", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _inside(vault, rel):
    p = os.path.realpath(os.path.join(vault, rel))
    if os.path.commonpath([p, os.path.realpath(vault)]) != os.path.realpath(vault):
        raise WriteError("写入位置不在仓库里。")
    return p


def fill_template(text, title, fmt, now):
    """Obsidian 核心「模板」插件的变量：{{date}}（用日记的格式）、{{time}}（HH:mm）、{{title}}、{{date:格式}}、{{time:格式}}。
    别的（Templater 的 <% %> 等）原样留着。"""
    def sub(m):
        name, f = m.group(1).lower(), m.group(2)
        if name == "title":
            return title
        if f is not None:
            return day_name(f.strip(), now)
        return day_name(fmt if name == "date" else "HH:mm", now)
    return re.sub(r"\{\{\s*(date|time|title)\s*(?::([^}]*))?\}\}", sub, text, flags=re.I)


def _safe_name(s):
    s = re.sub(r'[\\/:*?"<>|#^\[\]\n\r\t]', " ", s or "")
    return " ".join(s.split())[:40] or "定时任务"


def write(dest, agent, body, task, now=None):
    """把结果（result_of 取出来的）写进笔记：{path, block, note}。path 是仓库里的相对路径；
    block 是能跳过去的块编号（below 是任务行的 t-，其余是这次新加的 r-）；note 是要告诉用户的话（比如没找到任务行）。"""
    now = now or dt.datetime.now()
    if not os.path.isdir(dest["vault"]):
        raise WriteError("找不到仓库文件夹。")
    block = callout(agent, body, task)
    kind = dest["kind"]
    with _lock:
        if kind == "below":
            rel = dest["path"]
            path = _inside(dest["vault"], rel)
            doc = _read(path)
            if doc is None:
                raise WriteError("找不到这篇笔记，可能改名或删了。")
            a, b, ins, found = placement(doc, dest["block"], block)
            _save(path, doc[:a] + ins + doc[b:])
            return {"path": rel, "block": dest["block"] if found else None,
                    "note": None if found else "没找到任务行，写在了笔记末尾"}
        rid = "r-" + uuid.uuid4().hex[:6]
        piece = block + "\n\n^" + rid + "\n"
        if kind == "folder":
            folder = _inside(dest["vault"], dest["path"])
            base = f"{_safe_name(task)} {now.strftime('%Y-%m-%d %H%M')}"
            name, n = base + ".md", 2
            while os.path.exists(os.path.join(folder, name)):
                name, n = f"{base} {n}.md", n + 1
            rel = (dest["path"] + "/" if dest["path"] else "") + name
            _save(os.path.join(folder, name), piece)
            return {"path": rel, "block": rid, "note": None}
        if kind == "daily":
            d = dest["daily"]
            rel = _rel((d["folder"] + "/" if d["folder"] else "") + day_name(d["format"], now) + ".md", "日记路径不对。")
        else:
            rel = dest["path"]
        path = _inside(dest["vault"], rel)
        doc, note = _read(path), None
        if doc is None and kind == "daily" and d.get("template"):     # 新建当天日记：按日记模板建
            tpl = _read(_inside(dest["vault"], d["template"]))
            if tpl is None:
                note = "找不到日记模板，建了空白日记"
            else:
                doc = fill_template(tpl, os.path.basename(rel)[:-3], d["format"], now)
        doc = doc or ""
        sep = "" if not doc.strip() or doc.endswith("\n\n") else "\n" if doc.endswith("\n") else "\n\n"
        _save(path, (doc if doc.strip() else "") + sep + piece)
        return {"path": rel, "block": rid, "note": note}
