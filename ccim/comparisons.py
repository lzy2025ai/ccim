"""群聊独立比稿。一个问题下的各份结果复用 mention 的进度、停止、恢复和交付。"""
import asyncio
import os
import shutil
import tempfile
import uuid

from . import agents, projects, registry, share


def _group(pf, cid, account):
    m = pf.meta(cid)
    if account or m.get("account") or share.chat_owner(pf, cid) or m.get("people") or not m.get("members") or any(
            m.get(k) for k in ("side_of", "mention_of", "company", "staff")):
        raise ValueError("请在只有你和 Agent 的普通群聊里发起比稿。")
    return m


def _members(m, to):
    allowed = [m.get("agent"), *m["members"]]
    if any(not isinstance(a, str) or a not in allowed or not (agent := agents.get(a)) or agent.get("account")
           for a in to):
        raise ValueError("只能选群所在电脑上的群成员，请重新选择。")


def _discard(root, repo, trees):
    for path in trees:
        projects._git(repo, "worktree", "remove", "--force", path, check=False)
    shutil.rmtree(root, ignore_errors=True)


def _prepare(repo, revision, files, count):
    if repo:
        if not projects.is_git(repo):
            raise ValueError("群目录不是 Git 仓库，请取消勾选代码副本。")
        revision = revision or projects._git(repo, "rev-parse", "--verify", "HEAD").stdout.strip()
        prefix = projects._git(repo, "rev-parse", "--show-prefix").stdout.rstrip("\n")
    parent = os.path.join(registry.HOME, "worktrees", "comparisons")
    os.makedirs(parent, exist_ok=True)
    root = tempfile.mkdtemp(dir=parent)
    trees, copies = [], []
    try:
        for i in range(count):
            path = os.path.join(root, str(i + 1))
            if repo:
                projects._git(repo, "worktree", "add", "--detach", path, revision)
                trees.append(path)
                path = os.path.join(path, prefix) if prefix else path
                if not os.path.isdir(path):
                    raise ValueError("这个子目录尚未提交，无法从所选版本创建副本。")
            else:
                os.mkdir(path)
            shown = []
            if files:
                folder = tempfile.mkdtemp(prefix="inputs-", dir=path)
                for n, f in enumerate(files, 1):
                    target = os.path.join(folder, str(n) + "-" + os.path.basename(f["name"]))
                    shutil.copyfile(f["key"], target)
                    shown.append({"name": f["name"], "path": target, "size": f.get("size")})
            copies.append((path, shown))
        return revision, copies, root, trees
    except Exception:
        _discard(root, repo, trees)
        raise


def _result(pf, cid, rid):
    rows = pf.channel.logs.read(cid)
    r = next((r for r in rows if r.get("type") == "mention" and r.get("compare") and r["id"] == rid), None)
    if not r:
        raise ValueError("找不到这份比稿。")
    return r, next(x for x in rows if x.get("type") == "user" and x.get("id") == r["msg"])


def prefer(pf, cid, rid, account):
    _group(pf, cid, account)
    r, user = _result(pf, cid, rid)
    if r["state"] != "done":
        raise ValueError("请等这份结果完成。")
    chats = pf.chats()
    picks = chats[cid].setdefault("compare_picks", {})
    if picks.get(user["id"]) == rid:
        picks.pop(user["id"])
    else:
        picks[user["id"]] = rid
    pf.store.write(chats)
    pf.channel.events.publish({"type": "group", "chat": cid})
    return {"pick": picks.get(user["id"])}


async def start(pf, cid, text, to, files, code, account, retry=None):
    from .platform import check_message
    m = _group(pf, cid, account)
    log, mentions = pf.channel.logs, pf.mentions
    revision = None
    if retry:
        previous, user = _result(pf, cid, retry)
        if previous["state"] == "done" or retry in mentions.running:
            raise ValueError("这份结果已完成或正在执行。")
        to, text, mid = [previous["agent"]], user["text"], user["id"]
        files = [dict(f, key=f["path"]) for f in user.get("files", [])]
        revision = user.get("revision")
        code = bool(revision)
    else:
        if not isinstance(to, list) or not 2 <= len(to) <= 3 or not all(isinstance(a, str) for a in to) or len(set(to)) != len(to):
            raise ValueError("请选择 2 到 3 个不同的 Agent。")
        mid = "u-" + uuid.uuid4().hex[:12]
    _members(m, to)
    check_message(pf, text, files)
    repo = pf.chat_dir(cid) if code else None
    try:
        revision, copies, root, trees = await asyncio.to_thread(_prepare, repo, revision, files, len(to))
    except OSError as e:
        raise ValueError(f"创建比稿副本失败：{e}") from e
    # 准备副本期间可以退群、删对话或从另一台设备点重试。
    try:
        _members(_group(pf, cid, account), to)
        if retry and (retry in mentions.running or _result(pf, cid, retry)[0]["chat"] != previous["chat"]):
            raise ValueError("已经重新发起了这一份。")
    except Exception:
        await asyncio.to_thread(_discard, root, repo, trees)
        raise
    now = registry.now()
    chats = pf.chats()
    chats[cid]["last_active"] = now
    jobs = []
    for aid, (path, shown) in zip(to, copies):
        sub = f"m-{cid}-cmp-{uuid.uuid4().hex[:12]}"
        chats[sub] = {"type": "p2p", "agent": aid, "mention_of": cid, "compare": mid, "cwd": path,
                      "title": "比稿 · " + (text or "附件")[:32], "title_set": True, "created": now, "last_active": now}
        jobs.append((aid, sub, shown))
    pf.store.write(chats)
    if not retry:
        original = [{"name": f["name"], "path": os.path.realpath(f["key"]), "size": f.get("size")} for f in files]
        user = log.append(cid, {"type": "user", "id": mid, "compare": True, "revision": revision,
                                "text": text, "files": original, "to": to})
        pf.channel._emit(cid, user)
    for aid, sub, shown in jobs:
        rid = f"{mid}:{aid}"
        prompt = ("【独立比稿】请独立完成下面的完整任务。只在本次工作目录中制作成果，"
                  "不查看其他会话或稿件，不派活、不发布或合并。请在回答里给出结果，文件用 send_file 交付。\n\n"
                  + text + "".join(f"\n（附件副本：{f['path']}）" for f in shown))
        mentions.running.add(rid)
        mentions.where[rid] = (cid, aid, sub)
        pf.channel._emit(cid, log.append(cid, {"type": "mention", "compare": True, "id": rid, "msg": mid,
                                              "agent": aid, "chat": sub, "state": "queued", "text": "",
                                              "limit": None, "done_at": None, "steps": [], "said": None, "elapsed": None}))
        pf.bg(mentions._run(cid, rid, sub, prompt, user["at"], text, files=shown))
    return {"id": mid}
