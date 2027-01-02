"""假的 ACP 底座（故障测试用）：收到的每句都记进 got.log，过一会儿再回一句。"""
import json, os, sys, time


def send(m):
    sys.stdout.write(json.dumps(dict(m, jsonrpc="2.0")) + "\n")
    sys.stdout.flush()


for line in sys.stdin:
    m = json.loads(line)
    k, rid = m.get("method"), m.get("id")
    if k == "initialize":
        send({"id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}})
    elif k == "session/new":
        send({"id": rid, "result": {"sessionId": "s-1"}})
    elif k == "session/load":
        send({"id": rid, "result": {}})
    elif k == "session/prompt":
        text = "".join(b.get("text", "") for b in m["params"]["prompt"])
        with open(os.path.join(os.path.expanduser("~"), "got.log"), "a", encoding="utf-8") as f:
            f.write(json.dumps(text, ensure_ascii=False) + "\n")
        time.sleep(0.5)
        send({"method": "session/update", "params": {"sessionId": "s-1", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "好"}}}})
        send({"id": rid, "result": {"stopReason": "end_turn"}})
