"""对话页的档案面板（#989）：Agent 记住了什么（记忆、项目说明）、做出过哪些文件（成果）、工作目录的近况。

记忆就是 Claude Code 按目录记的那些 md（platform.claude_memory_dir），项目说明是工作目录里的 CLAUDE.md / AGENTS.md。
成果从对话记录里汇总：发给用户的文件（type=file）和每轮回答改过的文件（answer.changed），同一个文件合成一条、记着出现过几次。
读记录时先按字面筛掉不相干的行再解析，同一个对话没变就用上次的结果。
"""
import json, os, re, subprocess, threading

from . import workspace

INSTR = {"claude": ["CLAUDE.md", "CLAUDE.local.md", os.path.join(".claude", "CLAUDE.md")], "codex": ["AGENTS.md"]}
INDEX = "MEMORY.md"
MAX_TEXT = 512 << 10
OUT_MAX = 400
IMAGES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".heic", ".bmp"}
CODE = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".vue", ".svelte", ".html", ".htm", ".css", ".scss", ".less",
        ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".sh", ".zsh", ".bash", ".go", ".rs", ".java", ".kt", ".swift",
        ".c", ".cc", ".cpp", ".h", ".hpp", ".m", ".rb", ".php", ".sql", ".lua", ".dart", ".gradle", ".xml", ".lock", ".env"}


class Problem(Exception):
    pass


# ---------------- 记忆 ----------------

def _front(text):
    """md 开头的 --- 块：取 name、description、type（也认 metadata 下面缩进的 type）。返回 (字段, 正文)。"""
    m = re.match(r"---\s*\n(.*?)\n---\s*\n?", text, re.S)
    if not m:
        return {}, text
    out = {}
    for line in m.group(1).splitlines():
        k = re.match(r"\s*(name|description|type)\s*:\s*(.*)$", line)
        if k and k.group(1) not in out:
            out[k.group(1)] = k.group(2).strip().strip("\"'")
    return out, text[m.end():]


def _read(p):
    with open(p, encoding="utf-8", errors="replace") as f:
        return f.read(MAX_TEXT + 1)


def _instr_files(root, base):
    rows = []
    for rel in INSTR.get(base, INSTR["claude"]):
        p = os.path.join(root, rel)
        if os.path.isfile(p):
            rows.append({"name": rel, "mtime": os.path.getmtime(p)})
    return rows


def _index_titles(memdir):
    """MEMORY.md 里每条的标题：- [标题](文件.md) — 说明。文件里的 name 常是英文代号，给人看用这个。"""
    try:
        text = _read(os.path.join(memdir, INDEX))
    except OSError:
        return {}
    return {m.group(2): m.group(1).strip() for m in re.finditer(r"\[([^\]]+)\]\(([^)\s/]+\.md)\)", text)}


def memory(root, memdir, base):
    """记忆清单：每条的名字、一句话说明、类型、改动时间；加上工作目录里的项目说明文件。Codex 没有自动记忆。"""
    mems = []
    titles = _index_titles(memdir) if base == "claude" else {}
    if base == "claude" and os.path.isdir(memdir):
        for n in os.listdir(memdir):
            p = os.path.join(memdir, n)
            if not n.endswith(".md") or n == INDEX or n.startswith(".") or not os.path.isfile(p):
                continue
            try:
                fm, body = _front(_read(p)[:4000])
            except OSError:
                continue
            first = next((x.strip("# ").strip() for x in body.splitlines() if x.strip()), "")
            mems.append({"name": n, "title": titles.get(n) or fm.get("name") or n[:-3], "desc": fm.get("description") or first[:120],
                         "type": fm.get("type") or "", "mtime": os.path.getmtime(p)})
    mems.sort(key=lambda r: -r["mtime"])
    return {"memory": mems, "docs": _instr_files(root, base), "auto": base == "claude"}


def _target(root, memdir, base, kind, name):
    name = name or ""
    if kind == "mem":
        if base != "claude" or not name.endswith(".md") or name == INDEX or os.path.basename(name) != name or name.startswith("."):
            raise Problem("找不到这条记忆。")
        return os.path.join(memdir, name)
    if kind == "doc" and name in INSTR.get(base, INSTR["claude"]):
        return os.path.join(root, name)
    raise Problem("找不到这个文件。")


def mem_read(root, memdir, base, kind, name):
    p = _target(root, memdir, base, kind, name)
    if not os.path.isfile(p):
        raise Problem("找不到这个文件，可能已经删掉了。")
    text = _read(p)
    if len(text) > MAX_TEXT:
        raise Problem("文件太大，在这里打不开。")
    fm, body = _front(text) if kind == "mem" else ({}, text)
    title = (_index_titles(memdir).get(name) or fm.get("name") or "") if kind == "mem" else ""
    return {"name": name, "text": text, "body": body, "title": title, "type": fm.get("type") or "",
            "mtime": os.path.getmtime(p)}


def mem_save(root, memdir, base, kind, name, text, mtime):
    """记忆传来的是正文，项目说明是整个文件。"""
    p = _target(root, memdir, base, kind, name)
    if not os.path.isfile(p):
        raise Problem("找不到这个文件，可能已经删掉了。")
    if mtime and abs(os.path.getmtime(p) - float(mtime)) > 1e-3:
        raise Problem("这个文件在你打开之后又被改过，关掉重新打开再改。")
    if len(text or "") > MAX_TEXT:
        raise Problem("内容太长了。")
    if kind == "mem":                     # 记忆只改正文：开头的 --- 块原样留着
        m = re.match(r"---\s*\n.*?\n---\s*\n?", _read(p), re.S)
        if m:
            text = m.group(0).rstrip("\n") + "\n\n" + (text or "").lstrip("\n")
    tmp = p + ".ccim-tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text or "")
    os.replace(tmp, p)
    return mem_read(root, memdir, base, kind, name)


def mem_delete(root, memdir, base, name):
    """删一条记忆：文件进废纸篓，MEMORY.md 里指向它的那行一起去掉。"""
    p = _target(root, memdir, base, "mem", name)
    if not os.path.isfile(p):
        raise Problem("找不到这条记忆，可能已经删掉了。")
    if workspace.HAS_TRASH:
        workspace.trash(memdir, name)
    else:
        os.remove(p)
    idx = os.path.join(memdir, INDEX)
    try:
        lines = _read(idx).splitlines(keepends=True)
    except OSError:
        return {"ok": True}
    keep = [x for x in lines if f"]({name})" not in x and f"]({name} " not in x]
    if len(keep) != len(lines):
        tmp = idx + ".ccim-tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("".join(keep))
        os.replace(tmp, idx)
    return {"ok": True}


# ---------------- 成果 ----------------

_cache = {}
_lock = threading.Lock()


def kind_of(path):
    ext = os.path.splitext(path)[1].lower()
    return "image" if ext in IMAGES else "code" if ext in CODE else "doc"


def _scan(logfile):
    """一个对话记录里和文件有关的条目：发出的文件、回答改过的文件。按文件的大小和修改时间缓存。"""
    try:
        st = os.stat(logfile)
    except OSError:
        return []
    key = (st.st_size, st.st_mtime)
    with _lock:
        hit = _cache.get(logfile)
        if hit and hit[0] == key:
            return hit[1]
    rows = []
    try:
        with open(logfile, encoding="utf-8") as f:
            for line in f:
                if '"type": "file"' not in line and '"changed": [' not in line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                at = r.get("at") or 0
                if r.get("type") == "file" and r.get("path"):
                    orig = r.get("orig") or r["path"]
                    rows.append({"key": os.path.realpath(orig), "path": r["path"], "orig": orig, "name": r.get("name") or os.path.basename(orig),
                                 "at": at, "sent": True, "snap": r.get("snap") or "", "size": r.get("size")})
                elif r.get("type") == "answer":
                    for c in r.get("changed") or []:
                        p = c.get("path") if isinstance(c, dict) else c
                        if not p or isinstance(c, dict) and c.get("deleted"):
                            continue
                        rows.append({"key": os.path.realpath(p), "path": p, "orig": p, "name": os.path.basename(p), "at": at,
                                     "sent": False, "new": bool(isinstance(c, dict) and c.get("new")), "rid": r.get("id") or ""})
    except OSError:
        return []
    with _lock:
        _cache[logfile] = (key, rows)
    return rows


def outputs(chats, logfile_of, title_of):
    """这些对话里做出的文件，同一个文件合成一条（最新那次在前），记着出现过几次、最后是哪个对话。"""
    merged = {}
    for cid in chats:
        for r in _scan(logfile_of(cid)):
            m = merged.get(r["key"])
            if not m:
                merged[r["key"]] = m = {"path": r["orig"], "name": r["name"], "kind": kind_of(r["orig"]), "times": 0, "sent": False,
                                        "at": 0, "chat": cid, "first": r["at"]}
            m["times"] += 1
            m["sent"] = m["sent"] or r["sent"]
            m["first"] = min(m["first"], r["at"])
            if r["at"] >= m["at"]:
                m.update(at=r["at"], chat=cid, show=r["path"], snap=r.get("snap") or "", rid=r.get("rid") or "")
    rows = sorted(merged.values(), key=lambda m: -m["at"])[:OUT_MAX]
    for m in rows:
        m["exists"] = os.path.exists(m["show"]) or os.path.exists(m["path"])
        m["chat_title"] = title_of(m["chat"])
    return rows


# ---------------- 工作区 ----------------

def ws_summary(root, recent_rows):
    """工作目录、当前分支、最近改过的文件（只算还在、在目录里的）。"""
    root = os.path.realpath(root)
    branch = ""
    try:
        r = subprocess.run(["git", "-C", root, "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True, timeout=3)
        if r.returncode == 0:
            branch = r.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    recent = []
    for m in recent_rows:
        p = os.path.realpath(m["path"])
        if (p == root or p.startswith(root + os.sep)) and os.path.isfile(p):
            recent.append({"path": p, "rel": os.path.relpath(p, root), "at": m["at"]})
        if len(recent) >= 8:
            break
    return {"root": root, "branch": "" if branch == "HEAD" else branch, "recent": recent}
