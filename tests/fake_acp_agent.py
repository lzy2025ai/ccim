"""测试用的 ACP Agent（tests/test_acp.py 起它）：按消息内容做不同的事。

- 含 ask：先发一个要执行命令的 tool_call，再请求权限，把审批结果写进回复
- 含 narrate：先说一句「先看看。」，再照其他几条做
- 含 slow：一直等，直到收到 session/cancel，回 stopReason cancelled
- 含 warn：像 agy 那样把报错当回复发：一段 ⚠ 开头的话
- 含 login：session/new 报 Authentication required
- 其他：回一句 echo: <消息>
会话编号固定为 s-1；session/load 时回放一句旧话（ccim 不该把它当成这一轮的回复）。
"""
import json, sys, threading

state = {"cancel": threading.Event(), "need_login": False, "next": 100}
lock = threading.Lock()
waiting = {}


def send(msg):
    with lock:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()


def update(u):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "s-1", "update": u}})


def say(text):
    update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}})


def ask_client(method, params):
    state["next"] += 1
    i = state["next"]
    ev = threading.Event()
    waiting[i] = [ev, None]
    send({"jsonrpc": "2.0", "id": i, "method": method, "params": params})
    ev.wait(60)
    return waiting.pop(i)[1]


def prompt(rid, params):
    text = "".join(b.get("text", "") for b in params.get("prompt") or [])
    if "narrate" in text:
        say("先看看。")
    if "ask" in text:
        update({"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "Shell", "kind": "execute",
                "rawInput": {"command": "rm -rf build"}, "status": "pending"})
        r = ask_client("session/request_permission", {
            "sessionId": "s-1", "toolCall": {"toolCallId": "t1", "title": "Shell", "kind": "execute", "rawInput": {"command": "rm -rf build"}},
            "options": [{"optionId": "yes", "name": "Allow", "kind": "allow_once"},
                        {"optionId": "no", "name": "Reject", "kind": "reject_once"}]})
        out = ((r or {}).get("result") or {}).get("outcome") or {}
        update({"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "completed"})
        say(f"outcome={out.get('outcome')} option={out.get('optionId')}")
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
    elif "warn" in text:
        say("\u26a0 request failed (code 429): RESOURCE_EXHAUSTED")
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
    elif "slow" in text:
        say("working")
        state["cancel"].wait(60)
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "cancelled"}})
    else:
        say("echo: ")
        say(text.splitlines()[-1])
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})


def main():
    for line in sys.stdin:
        msg = json.loads(line)
        if "method" not in msg:
            w = waiting.get(msg.get("id"))
            if w:
                w[1] = msg
                w[0].set()
            continue
        m, rid, p = msg["method"], msg.get("id"), msg.get("params") or {}
        if m == "initialize":
            send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": True},
                                                          "authMethods": [{"id": "login", "name": "Login"}]}})
        elif m == "session/new":
            if any(s.get("name") == "ccim" for s in p.get("mcpServers") or []) and "login" in p.get("cwd", ""):
                send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "Authentication required"}})
            else:
                send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "s-1"}})
        elif m == "session/load":
            say("old answer from history")
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif m == "session/prompt":
            threading.Thread(target=prompt, args=(rid, p), daemon=True).start()
        elif m == "session/cancel":
            state["cancel"].set()


if __name__ == "__main__":
    main()
