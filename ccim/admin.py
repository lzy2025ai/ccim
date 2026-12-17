"""用管理员权限执行命令（#12）：Agent 调 run_as_admin 工具，用户确认后执行。

网页（只在本机）：渠道的 ask_secret 弹一张卡片，用户输开机密码点「执行」，密码直接从标准输入交给 sudo -S，
不进对话记录、不进日志，也不回给 Claude。
飞书、微信（消息要经过它们的服务器）：不收密码，用 osascript 的 with administrator privileges
在 Mac 上弹系统自己的授权窗口。
Linux（#522，多是服务器）：不收密码，所有渠道（网页、总控转来的、飞书、微信）都弹审批卡片，用户点「执行」后用 sudo -n 执行
（join.sh 给 ccim 建的用户默认免密 sudo）。Agent 在 Bash 里直接 sudo 由 session 的 _pre_bash 拦下。
"""
import asyncio, logging, re, shutil, sys

log = logging.getLogger("ccim.admin")

# Linux 上 ccim 的用户多半有免密 sudo（#522）：Bash 里直接提权一律拦下，改用 run_as_admin（用户在聊天里批准后才执行）。
# 只认命令开头的位置（行首、; & | ( ` 引号、$( 之后，前面可以有 VAR=值、env、command、exec、nohup、time、绝对路径）
SUDO_CMD = re.compile(
    r"(?:^|[;&|(`'\"\n]|\$\()\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*(?:(?:env|command|exec|nohup|time|xargs)\s+(?:-\S+\s+)*(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*)*"
    r"(?:\S*/)?(?:sudo|su|pkexec|doas|run0|sudoedit)(?=$|[\s;&|)`'\"])")

TIMEOUT = 600                                 # 等用户确认
RUN_TIMEOUT = 600                             # 命令本身最多跑这么久
OUTPUT_LIMIT = 20000
SUDO = "/usr/bin/sudo"
DIALOG = object()                             # 用户在另一台电脑上看：改成在这台 Mac 上弹系统授权窗口


def _cut(text):
    return text if len(text) <= OUTPUT_LIMIT else text[:OUTPUT_LIMIT] + "\n…（后面太长没显示）"


async def _sudo(command, password):
    p = await asyncio.create_subprocess_exec(SUDO, "-S", "-k", "-p", "", "--", "/bin/sh", "-c", command,
                                             stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(p.communicate((password + "\n").encode()), RUN_TIMEOUT)
    except asyncio.TimeoutError:
        p.kill()
        return False, "命令跑了太久，已经停掉。"
    finally:
        password = None
    err = err.decode(errors="replace")
    if p.returncode != 0 and ("incorrect password" in err or "Sorry, try again" in err or "no password was provided" in err):
        return False, "密码不对，命令没有执行。可以再调用一次让用户重新输入。"
    return p.returncode == 0, _cut(f"退出码 {p.returncode}\n{out.decode(errors='replace')}{err}")


def _applescript(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


async def _dialog(command, reason):
    script = f"do shell script {_applescript(command)} with prompt {_applescript('ccim：' + reason)} with administrator privileges"
    p = await asyncio.create_subprocess_exec("/usr/bin/osascript", "-e", script, stdin=asyncio.subprocess.DEVNULL,
                                             stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(p.communicate(), TIMEOUT + RUN_TIMEOUT)
    except asyncio.TimeoutError:
        p.kill()
        return False, "等了太久没有确认，命令没有执行。"
    err = err.decode(errors="replace")
    if p.returncode != 0 and "-128" in err:
        return False, "用户在授权窗口里取消了，命令没有执行。"
    return p.returncode == 0, _cut(f"退出码 {p.returncode}\n{out.decode(errors='replace')}{err}")


NO_SUDO = ("这台电脑上的 ccim 用户不能免密使用 sudo，命令没有执行。告诉用户：用管理员在这台电脑上运行 "
           "`echo '{user} ALL=(ALL) NOPASSWD: ALL' | sudo tee /etc/sudoers.d/ccim-{user} && sudo chmod 440 /etc/sudoers.d/ccim-{user}`，"
           "之后在聊天里批准就能执行。")


def _user():
    import pwd
    return pwd.getpwuid(__import__("os").getuid()).pw_name


async def _sudo_n(command):
    """Linux：用户在卡片上同意后，用免密 sudo 执行。"""
    sudo = shutil.which("sudo") or (SUDO if __import__("os").path.exists(SUDO) else None)
    if not sudo:
        return False, "这台电脑上没有 sudo，命令没有执行。"
    p = await asyncio.create_subprocess_exec(sudo, "-n", "--", "/bin/sh", "-c", command, stdin=asyncio.subprocess.DEVNULL,
                                             stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(p.communicate(), RUN_TIMEOUT)
    except asyncio.TimeoutError:
        p.kill()
        return False, "命令跑了太久，已经停掉。"
    err = err.decode(errors="replace")
    if p.returncode != 0 and ("password is required" in err or "a terminal is required" in err):
        return False, NO_SUDO.format(user=_user())
    return p.returncode == 0, _cut(f"退出码 {p.returncode}\n{out.decode(errors='replace')}{err}")


async def _approve(chat, command, reason):
    """Linux：在对话里弹审批卡片（网页、飞书、微信一样），返回用户同意没有。"""
    from claude_agent_sdk import PermissionResultAllow
    r = await chat.b.approvals.ask(chat.chat_id, "run_as_admin", {"command": command, "reason": reason}, None)
    return isinstance(r, PermissionResultAllow)


async def run(chat, command, reason):
    """返回 (成功与否, 给 Claude 看的结果)。"""
    if sys.platform != "darwin":
        if not await _approve(chat, command, reason):
            return False, "用户没有同意（或者超时了），命令没有执行。用户拒绝了就不要换个说法再试。"
        return await _sudo_n(command)
    ch = chat.b.channel
    ask = getattr(ch, "ask_secret", None)
    if ask:
        pw = await ask(chat.chat_id, command, reason, TIMEOUT)
        if pw is None:
            return False, "用户没有同意（或者超时了），命令没有执行。"
        if pw is DIALOG:
            return await _dialog(command, reason)
        try:
            return await _sudo(command, pw)
        finally:
            pw = None
    await ch.send_text(chat.chat_id, f"要用管理员权限执行命令（{reason}），Mac 上弹出了授权窗口，请在电脑上确认。")
    return await _dialog(command, reason)
