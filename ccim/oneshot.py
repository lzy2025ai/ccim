"""问一次模型就走：给要求和一段文字，拿回结果，不留对话记录，不给工具。
中英翻译（translate.py）、整理语音文字（voice.py）、应用的 /api/text（textapi.py）共用。

- `claude`：另起一次 Claude Code。走用户已经登录的账号，起一次进程要一两秒。
- `deepseek`：这台电脑填了 DeepSeek 的 Key（和 DeepSeek 底座共用一个）才能用，没有启动的开销。
- `fast`：DeepSeek 连着失败几次就先停用一会儿，不每次白等。
"""
import asyncio
import http.client
import json
import os
import time

HOST = "api.deepseek.com"


class Refused(Exception):
    """DeepSeek 没给 200，只带状态码。"""


class NotReady(RuntimeError):
    """这台电脑上的 Claude Code 没装或没登录。"""


def wrap(text, tag="text"):
    return f"<{tag}>\n{text}\n</{tag}>"


def unwrap(out, tag="out"):
    """标签里的结果；没按格式给、没写完（没有结尾的标签）都是 None。"""
    a, b = out.find(f"<{tag}>"), out.rfind(f"</{tag}>")
    return out[a + len(tag) + 2:b].strip() if 0 <= a < b else None


async def claude(prompt, model, env=None, **more):
    """返回回答的全文。more 是 ClaudeAgentOptions 的其他选项。没登录、额度用完：报错是当回答发回来的，这里抛出来。"""
    from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, CLINotFoundError, TextBlock, query
    from .session import CLI
    opts = ClaudeAgentOptions(**{
        "model": model, "max_turns": 1, "setting_sources": [], "cwd": os.path.expanduser("~"), "cli_path": CLI,
        "env": {"CLAUDE_CODE_DISABLE_ATTACHMENTS": "1", **(env or {})},      # 文字里的 @路径 就是文字，不当成附件
        "extra_args": {"no-session-persistence": None}, **more})             # 不留对话记录（#67）
    out = ""
    try:
        async for m in query(prompt=prompt, options=opts):
            if isinstance(m, AssistantMessage):
                if getattr(m, "error", None):
                    raise (NotReady if m.error == "authentication_failed" else RuntimeError)(str(m.error))
                out += "".join(b.text for b in m.content if isinstance(b, TextBlock))
    except CLINotFoundError:
        raise NotReady("没装 Claude Code")
    return out


def deepseek(key, system, user, wait, model):
    """在线程里跑，返回回答的全文。等结果时对方会不断发空行，单靠 socket 的超时停不下来，所以边读边看时间。"""
    import ssl
    try:
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        ctx = ssl.create_default_context()
    end = time.monotonic() + wait
    c = http.client.HTTPSConnection(HOST, timeout=wait, context=ctx)
    try:
        c.request("POST", "/chat/completions", headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                  body=json.dumps({"model": model, "thinking": {"type": "disabled"}, "stream": False, "messages": [
                      {"role": "system", "content": system}, {"role": "user", "content": user}]}))
        r = c.getresponse()
        if r.status != 200:
            raise Refused(r.status)
        got = b""
        while chunk := r.read1(65536):
            got += chunk
            if time.monotonic() > end:
                raise TimeoutError
        return json.loads(got)["choices"][0]["message"]["content"] or ""
    finally:
        c.close()


async def fast(state, call, good, wait, fails, rest, log, what):
    """用 DeepSeek 做一次：call(key) 在线程里跑，good(结果) 合格才返回，不然 None。没填 Key、停用中、没做成都返回 None。
    state 记着连续失败几次：{"key", "fails", "until"}，连着 fails 次没做成就停用 rest 秒。
    报错只记状态码或类型：原文里可能带着 Key。"""
    from . import dsh
    key = dsh.read_key()
    if not key:
        return None
    if key != state["key"]:                       # 换了 Key 马上重新试
        state.update(key=key, fails=0, until=0)
    if time.monotonic() < state["until"]:
        return None
    out = None
    try:
        out = good(await asyncio.wait_for(asyncio.to_thread(call, key), wait))
    except Refused as e:
        log.warning("DeepSeek %s出错：HTTP %s", what, e.args[0])
    except Exception as e:
        log.warning("DeepSeek %s出错：%s", what, type(e).__name__)
    if key != state["key"]:
        return out
    if out:
        state.update(fails=0, until=0)
    else:
        state["fails"] += 1
        if state["fails"] >= fails:
            state["until"] = time.monotonic() + rest
    return out
