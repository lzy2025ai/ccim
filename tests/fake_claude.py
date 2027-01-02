"""假的 Claude Code（#1151 的测试）：按 stream-json 协议说话，不联网。收到的消息里「脚本：」后面是一串要做的步骤。"""
import json, os, sys, threading, time, uuid

waits, lock = {}, threading.Lock()
halt = threading.Event()                      # 平台叫停了
SID = "11111111-2222-4333-8444-555555555555"


def out(m):
    with lock:
        sys.stdout.write(json.dumps(m, ensure_ascii=False, separators=(",", ":")) + "\n")
        sys.stdout.flush()


def ask(req):
    rid = uuid.uuid4().hex
    ev = waits[rid] = [threading.Event(), None]
    out({"type": "control_request", "request_id": rid, "request": req})
    ev[0].wait()
    return ev[1]


def msg(kind, content, **kw):
    out({"type": kind, "message": {"role": kind, "model": "fake", "content": content}, "parent_tool_use_id": None,
         "session_id": SID, "uuid": str(uuid.uuid4()), **kw})


def mcp(method, params=None, n=None):
    m = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if n is not None:
        m["id"] = n
    return (ask({"subtype": "mcp_message", "server_name": "ccim", "message": m}).get("response") or {}).get("mcp_response")


def run(text):
    out({"type": "system", "subtype": "init", "session_id": SID, "model": "fake", "skills": [], "slash_commands": [], "uuid": str(uuid.uuid4())})
    msg("user", text)
    if text == "/compact":                    # 压缩（#686）：目录里有 slow 就一直压不完，等着被打断
        while os.path.exists("slow") and not halt.is_set():
            time.sleep(0.02)
        if not halt.is_set():
            out({"type": "system", "subtype": "compact_boundary", "session_id": SID, "uuid": str(uuid.uuid4()),
                 "compact_metadata": {"trigger": "manual", "pre_tokens": 300000}})
        halt.clear()
        return out({"type": "result", "subtype": "success", "duration_ms": 1, "duration_api_ms": 1, "is_error": False, "num_turns": 1,
                    "session_id": SID, "result": "", "uuid": str(uuid.uuid4())})
    steps = json.loads(text.split("脚本：", 1)[1]) if "脚本：" in text else [["done", "收到：" + text]]
    for i, s in enumerate(steps):
        op, tid = s[0], f"t-{uuid.uuid4().hex[:8]}"
        if op == "wait":
            while not os.path.exists(s[1]) and not halt.is_set():
                time.sleep(0.02)
            if halt.is_set():
                halt.clear()
                return out({"type": "result", "subtype": "error_during_execution", "duration_ms": 1, "duration_api_ms": 1, "is_error": True,
                            "num_turns": 1, "session_id": SID, "uuid": str(uuid.uuid4())})
        elif op == "touch":
            open(s[1], "w").close()
        elif op == "say":
            for c in s[1]:
                out({"type": "stream_event", "uuid": "x", "session_id": SID, "parent_tool_use_id": None,
                     "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": c}}})
            msg("assistant", [{"type": "text", "text": s[1]}])
        elif op == "bash":
            inp = {"command": s[1]}
            msg("assistant", [{"type": "tool_use", "id": tid, "name": "Bash", "input": inp}])
            ask({"subtype": "hook_callback", "callback_id": "hook_0", "tool_use_id": tid,
                 "input": {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": inp}})
            msg("user", [{"type": "tool_result", "tool_use_id": tid, "content": "ok"}])
        elif op == "perm":
            r = ask({"subtype": "can_use_tool", "tool_name": "Bash", "input": {"command": s[1]}})
            msg("assistant", [{"type": "text", "text": "批准结果：" + r["response"]["behavior"]}])
        elif op == "tool":
            msg("assistant", [{"type": "tool_use", "id": tid, "name": "mcp__ccim__" + s[1], "input": s[2]}])
            r = mcp("tools/call", {"name": s[1], "arguments": s[2]}, 100 + i) or {}
            got = (r.get("result") or {}).get("content") or [{"text": json.dumps(r.get("error"), ensure_ascii=False)}]
            msg("user", [{"type": "tool_result", "tool_use_id": tid, "content": got[0]["text"]}])
            msg("assistant", [{"type": "text", "text": "工具说：" + got[0]["text"]}])
        elif op == "bg":
            out({"type": "system", "subtype": "task_started", "task_id": "bg1", "description": s[1], "uuid": "u", "session_id": SID})
        elif op == "squeeze":
            out({"type": "system", "subtype": "status", "status": "compacting", "session_id": SID, "uuid": "u"})
        elif op == "done":
            msg("assistant", [{"type": "text", "text": s[1]}])
            out({"type": "result", "subtype": "success", "duration_ms": 1, "duration_api_ms": 1, "is_error": False, "num_turns": 1,
                 "session_id": SID, "result": s[1], "uuid": str(uuid.uuid4())})
        elif op == "limit" and not os.path.exists(s[1]):   # 额度用完，那个文件有了就算刷新了
            return out({"type": "result", "subtype": "success", "duration_ms": 1, "duration_api_ms": 1, "is_error": True, "num_turns": 1,
                        "session_id": SID, "result": "You've hit your 5-hour limit · resets 1:20am", "uuid": str(uuid.uuid4())})
        elif op == "fail":
            return out({"type": "result", "subtype": "error_during_execution", "duration_ms": 1, "duration_api_ms": 1, "is_error": True,
                        "num_turns": 1, "session_id": SID, "result": s[1], "uuid": str(uuid.uuid4())})
        elif op == "exit":
            os._exit(s[1])


def hello(rid):
    out({"type": "control_response", "response": {"subtype": "success", "request_id": rid, "response": {"commands": []}}})
    mcp("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fake", "version": "1"}}, 0)
    mcp("notifications/initialized")


queue = []
ready = threading.Event()


def worker():
    while True:
        ready.wait()
        if not queue:
            ready.clear()
            continue
        run(queue.pop(0))


threading.Thread(target=worker, daemon=True).start()
for line in sys.stdin:
    m = json.loads(line)
    if m["type"] == "control_response":
        r = m["response"]
        w = waits.pop(r["request_id"], None)
        if w:
            w[1] = r
            w[0].set()
    elif m["type"] == "control_request":
        if m["request"]["subtype"] == "initialize":
            threading.Thread(target=hello, args=(m["request_id"],), daemon=True).start()
        else:
            out({"type": "control_response", "response": {"subtype": "success", "request_id": m["request_id"], "response": {}}})
            if m["request"]["subtype"] == "interrupt":
                halt.set()
    elif m["type"] == "user":
        queue.append(m["message"]["content"])
        ready.set()
