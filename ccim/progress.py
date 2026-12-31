"""把 Claude 的工具调用写成一行人话，用在「工作中」卡片上。"""
import json, os


def short(s, n):
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[:n - 1] + "…"


def describe_tool(name, inp):
    """返回 None 表示不值得显示。"""
    inp = inp or {}
    base = lambda p: os.path.basename(str(p or "").rstrip("/"))
    if name == "Read":
        return f"读取 {base(inp.get('file_path'))}"
    if name in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
        return f"修改 {base(inp.get('file_path') or inp.get('notebook_path'))}"
    if name == "Bash":
        return "运行：" + short(inp.get("description") or inp.get("command"), 80)
    if name == "Skill":
        return f"使用 skill：{inp.get('skill', '')}"
    if name in ("Glob", "Grep"):
        return f"查找 {short(inp.get('pattern'), 50)}"
    if name in ("Agent", "Task"):
        return "派出子任务：" + short(inp.get("description") or inp.get("prompt"), 50)
    if name == "WebFetch":
        return "查资料：" + short(inp.get("url"), 60)
    if name == "WebSearch":
        return "搜索：" + short(inp.get("query"), 50)
    if name in ("TodoWrite", "ToolSearch", "BashOutput", "SendUserFile"):   # SendUserFile：ccim 里没有，调了也不算一步（#190）
        return None
    if name.startswith("mcp__ccim__run_as_admin"):
        return "用管理员权限执行：" + short(inp.get("command"), 60)
    if name.startswith("mcp__ccim__run_on_machine"):   # #546
        if not inp.get("command"):
            return f"传文件到「{inp.get('machine', '')}」：" + short("、".join(base(x) for x in inp.get("upload") or []), 60)
        return f"在「{inp.get('machine', '')}」上{'后台' if inp.get('background') else ''}{'用管理员权限' if inp.get('admin') else ''}执行：" + short(inp.get("command"), 60)
    if name.startswith("mcp__ccim__phone"):           # #1086
        act = inp.get("action") or ""
        what = {"look": "看屏幕", "tap": "点" + short(inp.get("text") or "", 30), "long_press": "长按", "swipe": "滑动",
                "type": "输入：" + short(inp.get("text"), 40), "key": "按键 " + str(inp.get("key") or ""),
                "open_app": "打开 " + str(inp.get("name") or inp.get("package") or ""), "install": "安装 " + base(inp.get("apk") or ""),
                "uninstall": "卸载 " + str(inp.get("package") or ""), "delete": "删除文件", "push": "传文件过去", "pull": "取文件",
                "notifications": "看通知", "big_files": "找大文件", "storage": "看存储空间", "apps": "看装了哪些 App"}.get(act, act)
        return f"手机{('「' + inp['phone'] + '」') if inp.get('phone') else ''}：{what}"
    if name.startswith("mcp__ccim__machine_job"):     # #552
        return f"{'停掉' if inp.get('stop') else '查看'}「{inp.get('machine', '')}」上的后台任务 {inp.get('job', '')}"
    if name.startswith("mcp__ccim__ask_agent"):
        to = inp.get("to") or []
        return "请 " + "、".join("@" + str(x) for x in ([to] if isinstance(to, str) else to)) + " 帮忙：" + short(inp.get("text"), 40)
    if name.startswith("mcp__ccim__search_chats"):
        return "翻以前的对话：" + short(inp.get("query"), 40)
    if "diary_read" in name:                    # #363（Codex 里没有 mcp__ccim__ 前缀）
        return ("看日记 " + " ~ ".join(dict.fromkeys(x for x in (inp.get("start"), inp.get("end")) if x))).strip()
    if "diary_search" in name:
        return "翻日记：" + short(inp.get("query"), 40)
    if "add_todo" in name:                      # #746（Codex 里没有 mcp__ccim__ 前缀）
        return "加到待办：" + short(inp.get("text"), 40)
    if name.startswith("mcp__ccim__open_chat"):
        return "读以前的对话"
    if "mark_done" in name:                     # #692
        ids = inp.get("ids") or []
        n = 1 if isinstance(ids, str) else len(ids)
        return f"把 {n} 个对话{'移回对话列表' if inp.get('undo') else '标为已完成'}"
    if "review_material" in name:             # #364（Codex 里没有 mcp__ccim__ 前缀）
        a, b = str(inp.get("start") or ""), str(inp.get("end") or "")
        return "翻这段时间的对话：" + (a if not b or a == b else f"{a} 到 {b}")
    if name.endswith("overview"):              # #426（Codex 里没有 mcp__ccim__ 前缀）
        return "看全局：谁在干活、哪些等你处理"
    if name.startswith("mcp__ccim__platform_agents"):
        return "查看平台上的 Agent"
    if "share_skill_to_platform" in name:      # #276（Codex 里没有 mcp__ccim__ 前缀）
        return f"把 Skill 交到平台 {short(inp.get('path'), 50)}".strip()
    if name.startswith("mcp__ccim__skill_"):     # Skill 助手（#116）
        what = {"skill_list": "看 Skill 列表", "skill_files": "看 Skill 里的文件", "skill_read": "读", "skill_write": "改",
                "skill_install": "安装 Skill", "skill_enable": "启用 / 停用 Skill", "skill_delete": "删除 Skill"}.get(name.split("__")[-1], "处理 Skill")
        target = "/".join(x for x in (inp.get("name"), inp.get("path")) if x) or inp.get("source") or ""
        return f"{what} {short(target, 50)}".strip()
    if name.startswith("mcp__ccim__send_chatlog"):
        return f"发送聊天记录 {short(inp.get('title'), 40)}".strip()
    if name.endswith("send_app_card"):
        return f"发送应用卡片 {short(inp.get('title'), 40)}".strip()
    if name.startswith("mcp__ccim__send_file"):
        return f"发送文件 {base(inp.get('path'))}"
    if name.startswith("mcp__"):
        return "调用工具 " + name.split("__")[-1]
    return name


def describe_request(name, inp):
    """审批卡片上「要做什么」那一段：比工作中卡片写得完整一些。"""
    inp = inp or {}
    if name == "Bash":
        desc = inp.get("description")
        return (f"{desc}\n" if desc else "") + f"```\n{short(inp.get('command'), 600)}\n```"
    if name in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
        return f"修改文件 `{inp.get('file_path') or inp.get('notebook_path')}`"
    if name == "WebFetch":
        return f"访问网页 {inp.get('url')}"
    if name == "run_as_admin":                 # Linux 上用管理员权限执行（#522）
        return (f"用管理员权限（root）执行：{inp.get('reason')}\n" if inp.get("reason") else "用管理员权限（root）执行：\n") + \
            f"```\n{short(inp.get('command'), 1500)}\n```"
    if name.endswith("__phone") or name == "phone":   # #1086
        detail = {k: inp[k] for k in ("text", "paths", "package", "name", "url", "apk", "upload", "to", "key", "dir", "i") if inp.get(k) not in (None, "", [])}
        return f"在手机{('「' + inp['phone'] + '」') if inp.get('phone') else ''}上 {inp.get('action')}" + \
            (f"：\n```\n{short(json.dumps(detail, ensure_ascii=False), 1500)}\n```" if detail else "")
    if name.endswith("run_on_machine"):        # #546
        files, ups = inp.get("files") or [], inp.get("upload") or []
        up = (f"把本机的 {'、'.join(map(str, ups))} 传到「{inp.get('machine')}」" + (f"的 `{inp.get('upload_to')}`" if inp.get("upload_to") else "")
              + ("（覆盖同名文件）" if inp.get("overwrite") else "")) if ups else ""
        if not inp.get("command"):
            return up
        up = up + "\n" if up else ""
        return up + f"在「{inp.get('machine')}」上{'放到后台' if inp.get('background') else ''}{'用管理员权限（root）' if inp.get('admin') else ''}执行" + (f"（工作目录 `{inp.get('cwd')}`）" if inp.get("cwd") else "") + \
            f"：\n```\n{short(inp.get('command'), 1500)}\n```" + (f"\n取回文件：{'、'.join(map(str, files))}" if files else "")
    if name.endswith("skill_delete"):
        return f"删除平台 Skill「{inp.get('name')}」，所有电脑上都删掉"
    if name.endswith("share_skill_to_platform"):
        if inp.get("others"):                 # 替换的这个还有别的 Agent 在用（#843）
            return f"用 `{inp.get('path')}` 替换平台 Skill「{inp.get('name')}」，在用它的其他 Agent 也会换成这一份"
        return (f"把「{inp.get('name')}」共享到平台 Skill 库，所有电脑上的 Agent 都会加载它"
                + ("（平台上同名的会被替换）" if inp.get("replace") else "") + f"\n来源：`{inp.get('path')}`")
    return f"{name}\n```\n{short(inp, 600)}\n```"


def clock(sec):
    sec = int(max(0, sec))
    return f"{sec // 60}:{sec % 60:02d}"
