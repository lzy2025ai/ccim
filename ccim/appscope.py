"""应用连服务器总控时能用哪些接口（#979）：嵌入的对话页要用的都在这张表里，不在表里的一律不放行。

新加接口默认不放行。嵌入页要用到新接口时在这里加一行，tests/test_app_scope.py 会核对表里的接口都还在。
只管应用拿连接令牌换来的登录；用户自己在网页上登录的、本机直接连接的应用不经过这里。
"""

DENIED = "这个操作要在 ccim 网页上做。"

GET = {
    # 对话和列表
    "/api/state", "/api/events", "/api/chats", "/api/chat", "/api/chat/sig", "/api/chat/turn_diff",
    "/api/tasks",                             # 在干活的、等你处理的（#1028）
    # 选 Agent、底座、模型、工作目录，输入框里的 / 命令
    "/api/agent", "/api/agent/recent", "/api/appagent", "/api/models", "/api/slash", "/api/dirs", "/api/kb",
    # 附件和文件
    "/api/file", "/api/doc",
    "/api/space",                             # 只给待办：对话里的待办卡片要用
    "/api/appconn/info",
}
POST = {
    "/api/chat/new", "/api/chat/send", "/api/chat/continue", "/api/chat/stop", "/api/chat/skip", "/api/chat/action", "/api/chat/secret",
    "/api/chat/set", "/api/chat/seen", "/api/chat/mark", "/api/chat/delete",
    "/api/chat/mention", "/api/chat/mention/stop", "/api/chat/multi", "/api/chat/members", "/api/chat/note",
    "/api/chat/fork", "/api/chat/rewind_preview", "/api/chat/rewind", "/api/chat/turn_revert", "/api/chat/translate",
    "/api/chat/kbs", "/api/chat/kb_dir",
    "/api/upload", "/api/ws/paths", "/api/doc/save",
    "/api/voice/prepare", "/api/voice/chunk", "/api/voice/transcribe", "/api/voice/polish",
    "/api/text",                              # 处理一小段文字（#983）
    "/api/space/todo/cmd", "/api/space/todo/add", "/api/space/todo/del", "/api/chat/todo_card",   # 发 /todo、回答转成待办、撤销
    "/api/agent/save",                        # 只能新建
    "/api/appagent/bind", "/api/appconn/tools", "/api/appconn/ping", "/api/appconn/bye", "/api/appconn/result",   # 只能管自己这个应用
    "/api/perf",
}
RAW = {"/api/upload", "/api/voice/chunk", "/api/voice/transcribe"}                  # 请求体是文件、录音，不是 JSON
OWN_APP = {"/api/appagent/bind", "/api/appconn/tools", "/api/appconn/ping", "/api/appconn/bye"}
AGENT_FIELDS = {"name", "role", "base", "model", "effort", "dir", "confirmed", "seal", "color", "avatar", "app"}   # 嵌入页「新建 Agent」表单里的


def allowed(app, method, path, q, body=None):
    """应用 app 能不能发这个请求。q 是地址参数，body 是解析好的 JSON（RAW 里的不用给）。"""
    if path not in (GET if method == "GET" else POST if method == "POST" else ()):
        return False
    b = body if isinstance(body, dict) else {}
    # @ 开头的不是对话，是设备管理、文件传输助手借用对话编号取文件
    if any(str(v).startswith("@") for v in (q.get("chat"), q.get("id"), b.get("chat"), b.get("id")) if v):
        return False
    if path == "/api/space":
        return q.get("todos") == "1" and not q.get("inbox") and not q.get("transfer")
    if path == "/api/upload":
        return not q.get("transfer")
    if path == "/api/appconn/info":
        return q.get("app") == app
    if path in OWN_APP:
        return b.get("app") == app
    if path == "/api/agent/save":
        f = b.get("fields")
        return not b.get("id") and isinstance(f, dict) and set(f) <= AGENT_FIELDS
    return True


def sees(ev):
    """这条推送给不给应用：新电脑接入的进度只给网页。"""
    return ev.get("type") != "pairing"
