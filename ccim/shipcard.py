"""上线确认卡片（#1073）：Agent 在网页对话里开了 ccim 的 PR（或更新了 PR 描述）后，对话里出一张卡片，
用户扫一眼就知道这次改了什么、有没有超出需求，直接试用、上线或打回。

内容从 PR 描述里约定的几个小节读（格式写在 CLAUDE.md 开发流程里）；读不到的老 PR 只显示标题和按钮。
卡片等这一轮做完再放（回答在前、卡片在最后，手机上不用往上翻）。状态不记在卡片里：开着的、正在上线、等重启、
已上线由开发页的缓存和推送记录给（`devpanel.Dev.pr_states`，跟着整体状态推到网页），打开对话时再补一个最终状态。
"""
import json, logging, re, threading, time, uuid

log = logging.getLogger("ccim.ship")

SECTIONS = {"你要的": "want", "我替你拍板的": "decided", "超出需求的改动": "extra", "验证": "verify"}
NONE = re.compile(r"^[\s\-*>]*(无|没有|暂无|none|n/?a)[。.！!]?\s*$", re.I)
GH_PR = re.compile(r"\bgh\s+pr\s+(create|edit)\b")
WAIT_TURN = 3600                              # 这一轮一直没做完：最多等这么久再放


def parse(body):
    """PR 描述 → {want, decided, extra, verify, extra_none}；一个小节都没有返回 {}。
    小节是「## 名字」（也认 ###、加粗、带冒号），内容到下一个同级以上的标题为止。"""
    out, cur, buf = {}, None, []
    head = re.compile(r"^\s*#{2,4}\s*\**\s*(.+?)\s*\**\s*[:：]?\s*$")

    def flush():
        if cur:
            out[cur] = "\n".join(buf).strip()
    for line in (body or "").replace("\r\n", "\n").split("\n"):
        m = head.match(line)
        if m:
            flush()
            name = re.sub(r"[（(].*$", "", m.group(1)).strip()
            cur, buf = SECTIONS.get(name), []
            continue
        if cur:
            buf.append(line)
    flush()
    if not out:
        return {}
    # 收尾的「Closes #编号」不算小节内容
    for k, v in out.items():
        out[k] = re.sub(r"(?im)^\s*(closes|fixes|resolves)\s+#\d+\s*$", "", v).strip()
    if "extra" in out:
        out["extra_none"] = not out["extra"] or bool(NONE.match(out["extra"]))
    return out


def pr_number(cmd, out, repo):
    """刚开、刚改的是这个仓库的哪个 PR：先看输出里的链接，再看命令里的编号（gh pr edit 123）。不是这个仓库的返回 None。"""
    m = re.search(r"github\.com/" + re.escape(repo) + r"/pull/(\d+)", out or "", re.I)
    if m:
        return int(m.group(1))
    if re.search(r"github\.com/[\w.-]+/[\w.-]+/pull/\d+", out or ""):
        return None                           # 别的仓库的 PR
    m = re.search(r"\bgh\s+pr\s+edit\s+(?:https://github\.com/" + re.escape(repo) + r"/pull/)?#?(\d+)", cmd or "", re.I)
    if m and not re.search(r"(?:--repo|-R)[=\s]+(?!" + re.escape(repo) + r"\b)\S+", cmd, re.I):
        return int(m.group(1))
    return None


def card(repo, info):
    """gh pr view 的结果 → 记进对话的那条记录。"""
    body = info.get("body") or ""
    issues = [i.get("number") for i in info.get("closingIssuesReferences") or [] if i.get("number")]
    if not issues:
        issues = [int(n) for n in re.findall(r"(?i)\b(?:closes|fixes|resolves)\s+#(\d+)", body)[:1]]
    from . import runtime
    rec = {"type": "ship", "id": f"ship-{info['number']}-{uuid.uuid4().hex[:6]}", "repo": repo, "pr": info["number"],
           "url": info.get("url") or f"https://github.com/{repo}/pull/{info['number']}",
           "title": runtime._change(info.get("title") or ""), "issue": issues[0] if issues else None}
    rec.update(parse(body))
    return rec


def on_bash(channel, chat_id, cmd, out, busy):
    """session._post_bash 调：开了、改了 ccim 的 PR，取 PR 描述，等这一轮做完放卡片。只在有开发页的平台上。
    busy()：这个对话这一轮还在不在做。"""
    if not GH_PR.search(cmd or ""):
        return
    pf = getattr(channel, "platform", None)
    if not pf or not getattr(pf, "dev", None):
        return
    from . import appconn, devpanel
    repo = devpanel._repo()
    if not repo:
        return
    n = pr_number(cmd, out, repo)
    if not n:
        return
    shown = channel.shown_in(chat_id)
    if not appconn.wants(pf.chats(), shown, "ship_card"):
        return

    def go():
        try:
            r = devpanel._gh(repo, ["pr", "view", str(n), "--json", "number,title,body,url,state,closingIssuesReferences"])
            if r.returncode != 0:
                log.warning("取不到 PR #%s：%s", n, (r.stderr or r.stdout).strip()[-200:])
                return
            info = json.loads(r.stdout or "{}")
            if info.get("state") != "OPEN":
                return
            rec = card(repo, info)
            end = time.time() + WAIT_TURN
            idle = 0
            while time.time() < end and idle < 2:   # 连着两次看到不在做了才放：回答已经记下
                idle = 0 if busy() else idle + 1
                time.sleep(1.5)
            pf.call(channel._post, shown, rec)
            pf.dev._refresh_soon(pf.dev.at)   # 开发页的缓存跟上，卡片才知道这个 PR 开着
        except Exception:
            log.warning("放上线确认卡片出错", exc_info=True)
    threading.Thread(target=go, daemon=True).start()


def back(pf, cid, mid, note=""):
    """打回：卡片记下打回的时间，往这个对话发一条消息让 Agent 去掉超出需求的部分、更新 PR 描述（会重新出卡片）。"""
    from . import platform as P
    rec = next((r for r in pf.channel.logs.read(cid) if r.get("type") == "ship" and r.get("id") == mid), None)
    if not rec:
        raise P.Problem("找不到这张卡片。")
    note = (note or "").strip()[:2000]
    pf.call(lambda: pf.channel._emit(cid, pf.channel.logs.append(cid, {"type": "ship", "id": mid, "back": time.time()})))
    text = f"打回 PR #{rec['pr']}：去掉超出需求的改动" + (f"\n{note}" if note else "")
    extra = rec.get("extra") if not rec.get("extra_none") else ""
    hidden = ("（上线确认卡片上点的「打回」）把这个 PR 里超出需求的改动去掉，只留需求里要的"
              + (f"。PR 描述里写的超出需求的改动：\n{extra}\n" if extra else "；")
              + "用户上面补充的话优先。改好推上去后用 gh pr edit 更新 PR 描述（「超出需求的改动」照实写，去干净了写「无」），"
              "会重新出卡片。哪一项确实拆不掉的，在回答里说明原因。")
    return P.send(pf, cid, text, [], hidden=hidden)
