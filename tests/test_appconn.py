"""应用接入底座第三部分（#616）：应用连接登记、首页只许连接过的应用嵌、应用开着时提供的工具和调用往返、
服务器总控上的连接令牌换登录。临时目录里跑，不碰真实登记表。"""
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from ccim import agents, appconn, hubserver, registry
from ccim.peers import OWNER


class TmpHome(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for p in (patch.object(registry, "HOME", self.tmp.name),
                  patch.object(registry, "REG", os.path.join(self.tmp.name, "registry.json"))):
            p.start()
            self.addCleanup(p.stop)


class ConnectTests(TmpHome):
    def test_origin_clean(self):
        self.assertEqual(appconn.clean_origin("app://obsidian.md"), "app://obsidian.md")
        self.assertEqual(appconn.clean_origin("HTTP://LocalHost:3000/"), "http://localhost:3000")
        for bad in ("", "null", "*", "obsidian.md", "https://a.com/x", "https://a.com?x=1", "https://a.com 'self'",
                    "https://a.com;b", "javascript:alert(1)"):
            self.assertEqual(appconn.clean_origin(bad), "", bad)

    def test_back_only_app_scheme(self):
        self.assertEqual(appconn.clean_back("obsidian://ccim-connect"), "obsidian://ccim-connect")
        for bad in ("https://evil.example/cb", "http://x", "javascript:alert(1)", "data:text/html,x", "noscheme"):
            self.assertEqual(appconn.clean_back(bad), "", bad)

    def test_connect_disconnect(self):
        appconn.connect("obsidian", "Obsidian", "app://obsidian.md")
        self.assertEqual(appconn.get("obsidian")["origin"], "app://obsidian.md")
        self.assertEqual(appconn.origins(), ["app://obsidian.md"])
        with self.assertRaises(appconn.Problem):
            appconn.connect("x", "X", "not an origin")
        appconn.disconnect("obsidian")
        self.assertIsNone(appconn.get("obsidian"))
        self.assertEqual(appconn.origins(), [])

    def test_app_key(self):
        """登记时发凭据（#724）：重新登记不变，列表和 info 里不给，断开后作废。"""
        a, key = appconn.connect("obsidian", "Obsidian", "app://obsidian.md")
        self.assertTrue(key and "key" not in a)
        self.assertEqual(appconn.connect("obsidian", "Obsidian", "app://obsidian.md")[1], key)
        self.assertEqual(appconn.by_key(key), "obsidian")
        self.assertIsNone(appconn.by_key("wrong"))
        self.assertIsNone(appconn.by_key(""))
        self.assertNotIn("key", appconn.get("obsidian"))
        self.assertNotIn("key", appconn.listing()[0])
        from ccim import platform
        self.assertNotIn("key", platform.appconn_info("obsidian"))
        self.assertEqual(platform.appconn_connect({"id": "obsidian", "origin": "app://obsidian.md"})["key"], key)
        appconn.disconnect("obsidian")
        self.assertIsNone(appconn.by_key(key))
        self.assertNotEqual(appconn.connect("obsidian", "Obsidian", "app://obsidian.md")[1], key)

    def test_frame_headers(self):
        from ccim.platform import frame_headers
        h = frame_headers(["app://obsidian.md"])
        self.assertEqual(h["Content-Security-Policy"], "frame-ancestors 'self' app://obsidian.md")
        self.assertEqual(h["X-Frame-Options"], "SAMEORIGIN")


class LiveTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.live = appconn.Live(self.events.append)

    def test_register_and_call(self):
        self.live.register("obsidian", "Obsidian", "c1", [
            {"name": "open_note", "description": "打开笔记", "input_schema": {"type": "object"}},
            {"name": "bad name!"}, {"name": "open_note"}])
        on = self.live.online()
        self.assertEqual([t["name"] for t in on["obsidian"]["tools"]], ["open_note"])

        def answer():
            for _ in range(100):
                if self.events:
                    ev = self.events[0]
                    self.assertEqual((ev["type"], ev["client"], ev["tool"], ev["args"]), ("app_call", "c1", "open_note", {"path": "a.md"}))
                    self.live.result(ev["call"], True, {"opened": True})
                    return
                time.sleep(0.02)
        threading.Thread(target=answer, daemon=True).start()
        ok, out = self.live.call("Obsidian", "open_note", {"path": "a.md"}, timeout=5)
        self.assertTrue(ok)
        self.assertEqual(json.loads(out), {"opened": True})

    def test_errors(self):
        ok, out = self.live.call("obsidian", "x", {})
        self.assertFalse(ok)
        self.assertIn("没开着", out)
        self.live.register("obsidian", "Obsidian", "c1", [{"name": "a"}])
        ok, out = self.live.call("obsidian", "b", {})
        self.assertIn("没有 b", out)
        ok, out = self.live.call("obsidian", "a", {}, timeout=0.2)
        self.assertFalse(ok)
        self.assertIn("没有回应", out)
        self.assertEqual(self.live.calls, {})

    def test_ping_bye_and_stale(self):
        self.live.register("obsidian", "Obsidian", "c1", [{"name": "a"}])
        self.assertFalse(self.live.ping("obsidian", "other")["ok"])
        self.assertTrue(self.live.ping("obsidian", "c1")["ok"])
        self.live.apps["obsidian"]["seen"] -= appconn.ONLINE + 1
        self.assertEqual(self.live.online(), {})
        self.live.bye("obsidian", "c1")
        self.assertFalse(self.live.ping("obsidian", "c1")["ok"])


class AgentAppTagTests(TmpHome):
    def test_app_tag(self):
        a = agents.create(name="笔记助手", app={"id": "obsidian", "name": "Obsidian"})
        self.assertEqual(agents.get(a["id"])["app"], {"id": "obsidian", "name": "Obsidian"})
        self.assertIsNone(agents.clean({"app": {"id": "!!"}})["app"])


class HubAppTests(TmpHome):
    def setUp(self):
        super().setUp()
        self.hub = hubserver.Hub("https://hub.example")
        hubserver._save("accounts.json", {OWNER: {"name": "admin", "password": {"x": 1}}})

    def test_token_login_and_revoke(self):
        tok, a = self.hub.app_connect(OWNER, "obsidian", "Obsidian", "app://obsidian.md", "d1")
        self.assertEqual(a["origin"], "app://obsidian.md")
        self.assertNotIn("tok", a)
        self.assertNotIn(tok, json.dumps(hubserver._load("apps.json", {})))   # 只存摘要
        self.assertEqual(self.hub.app_origins(), ["app://obsidian.md"])
        with self.assertRaises(PermissionError):
            self.hub.app_login("obsidian", "wrong")
        with self.assertRaises(PermissionError):
            self.hub.app_login("other", tok)
        s = self.hub.app_login("obsidian", tok)
        self.assertEqual(self.hub.app_session(s), (OWNER, "obsidian"))
        tok2, _ = self.hub.app_connect(OWNER, "obsidian", "Obsidian", "app://obsidian.md", "d1")   # 同一台设备重新连接：旧的令牌和登录都作废
        self.assertEqual(self.hub.app_session(s), (None, None))
        with self.assertRaises(PermissionError):
            self.hub.app_login("obsidian", tok)
        s2 = self.hub.app_login("obsidian", tok2)
        self.hub.app_disconnect(OWNER, "obsidian")
        self.assertEqual(self.hub.app_session(s2), (None, None))
        self.assertEqual(self.hub.app_origins(), [])

    def test_http(self):
        sess = self.hub.new_session(OWNER)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), hubserver._handler(self.hub))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def req(method, path, body=None, cookie=None):
            c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
            h = {"X-CCIM": "1", "Host": "127.0.0.1", **({"Cookie": cookie} if cookie else {})}
            c.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=h)
            r = c.getresponse()
            data = r.read()
            c.close()
            return r.status, dict(r.getheaders()), data

        st, _, d = req("POST", "/api/appconn/connect", {"id": "obsidian", "name": "Obsidian", "origin": "app://obsidian.md",
                                                        "back": "https://evil.example/"}, f"ccim_hub={sess}")
        r = json.loads(d)
        self.assertEqual(st, 200)
        self.assertIsNone(r["back"])
        tok = r["token"]
        st, h, _ = req("GET", "/?embed=app&app=obsidian")       # 没登录也给页面，只许连接过的来源嵌
        self.assertEqual(st, 200)
        self.assertIn("app://obsidian.md", h["Content-Security-Policy"])
        st, h, _ = req("GET", "/")                               # 普通首页没登录还是登录页，不许别人嵌
        self.assertEqual(h["Content-Security-Policy"], "frame-ancestors 'self'")
        self.assertEqual(req("GET", "/api/appconn/info?app=obsidian")[0], 401)
        st, h, _ = req("POST", "/auth/app", {"app": "obsidian", "token": tok})
        self.assertEqual(st, 200)
        cookie = h["Set-Cookie"].split(";")[0]
        self.assertTrue(cookie.startswith("ccim_app="))
        st, _, d = req("GET", "/api/appconn/info?app=obsidian", cookie=cookie)
        self.assertEqual(json.loads(d), {"connected": True, "name": "Obsidian", "origin": "app://obsidian.md"})
        self.assertEqual(req("POST", "/api/appconn/connect", {"id": "x", "origin": "app://x"}, cookie)[0], 403)   # 应用换来的登录不能连接别的应用
        st, _, d = req("GET", "/api/appconn", cookie=f"ccim_hub={sess}")
        self.assertEqual([a["id"] for a in json.loads(d)["apps"]], ["obsidian"])
        req("POST", "/api/appconn/disconnect", {"id": "obsidian"}, f"ccim_hub={sess}")
        self.assertEqual(req("GET", "/api/appconn/info?app=obsidian", cookie=cookie)[0], 401)


if __name__ == "__main__":
    unittest.main()


class PlatformApiTests(TmpHome):
    def test_tools_need_connect(self):
        from ccim import platform
        pf = type("P", (), {})()
        pf.live = appconn.Live(lambda ev: None)
        with self.assertRaises(platform.Problem):
            platform.appconn_tools(pf, {"app": "obsidian", "client": "c1", "tools": []}, {})
        self.assertEqual(platform.appconn_tools(pf, {"app": "obsidian", "client": "c1", "tools": [{"name": "a"}]},
                                                {"X-From-Peer": "1"}), {"tools": 1})   # 经总控来的由总控管连接
        appconn.connect("obsidian", "Obsidian", "app://obsidian.md")
        platform.appconn_tools(pf, {"app": "obsidian", "client": "c2", "tools": []}, {})
        self.assertEqual(platform.appconn_info("obsidian")["origin"], "app://obsidian.md")
        self.assertEqual(platform.appconn_info("obsidian")["api"], platform.APPCONN_API)   # 应用先问版本再加载对话页
        with self.assertRaises(platform.Problem):
            platform.appconn_info("obsidian", acct="guest")
        rows = platform.appconn_list(pf)["apps"]
        self.assertEqual((rows[0]["id"], rows[0]["online"]), ("obsidian", True))
        with patch.object(registry, "set_global") as sg, patch.object(registry, "global_config", return_value={"app_agents": {"obsidian": "a1"}}):
            platform.appconn_disconnect(pf, "obsidian")
            sg.assert_called_with(app_agents=None)
        self.assertEqual(pf.live.online(), {})


class BaseListTests(unittest.TestCase):
    """/api/appagent 的 base_list（#616 第三轮）：装了的底座按顺序列出，带说明、能不能用、模型和思考档位，自己画界面的应用照它画。"""
    def test_base_list(self):
        from ccim import platform
        st = {"claude": {"installed": True, "ready": True, "need": None},
              "codex": {"installed": True, "ready": False, "need": "login"},
              "dsh": {"installed": False, "ready": False, "need": "install"},
              "kimi": {"installed": True, "ready": True, "need": None}}
        mods = {"claude": [["opus", "Opus", "复杂任务", "x", "more"]], "codex": []}
        rows = platform.base_list(st, mods)
        self.assertEqual([r["id"] for r in rows], ["claude", "codex", "kimi"])   # 没装的不列，ACP 底座也在
        c, x, k = rows
        self.assertEqual((c["name"], c["models"], c["efforts"][0]), ("Claude Code", [["opus", "Opus", "复杂任务"]], "low"))
        self.assertEqual((x["ready"], x["need"], x["efforts"][0]), (False, "login", "minimal"))
        self.assertEqual((k["name"], k["models"], k["efforts"]), ("Kimi Code", [], []))
        self.assertTrue(k["desc"])


class AppInfoDefaultsTests(unittest.TestCase):
    """/api/appagent 补默认模型、思考深度和 Agent 在不在干活（#717），自己画界面的应用不用再取整体状态。"""
    def test_base_defaults(self):
        from ccim import platform
        st = {"claude": {"installed": True, "ready": True}, "codex": {"installed": True, "ready": True},
              "kimi": {"installed": True, "ready": True}}
        g = {"effort": "high", "codex_model": "gpt-x"}
        with patch.object(platform.registry, "global_config", return_value=g), \
                patch.object(platform, "_defaults", side_effect=lambda b, p: ("sonnet", "medium") if b == "claude" else ("gpt-def", "low")):
            rows = {r["id"]: r for r in platform.base_list(st, {})}
        self.assertEqual((rows["claude"]["default_model"], rows["claude"]["default_effort"]), ("sonnet", "high"))   # 全局设了的优先
        self.assertEqual((rows["codex"]["default_model"], rows["codex"]["default_effort"]), ("gpt-x", "low"))
        self.assertEqual((rows["kimi"]["default_model"], rows["kimi"]["default_effort"]), (None, None))

    def test_agent_busy(self):
        from ccim import platform
        ags = {"a1": {"id": "a1", "name": "甲"}, "a2": {"id": "a2", "name": "乙"}, "a3": {"id": "a3", "name": "丙"}}

        class PF:
            def chats(self):
                return {"w-1": {"agent": "a1", "busy": True}, "w-2": {"agent": "a2", "last_active": "2026-01-02 10:00:00"},
                        "w-3": {"agent": "a2", "last_active": "2026-01-01 10:00:00"},
                        # 不是用户自己和它聊的，都不算最近用过（#972）
                        "w-4": {"agent": "a3", "last_active": "2026-01-03 10:00:00", "schedule": "s1"},
                        "w-5": {"agent": "a3", "last_active": "2026-01-03 10:00:00", "bg_task": True},
                        "w-6": {"agent": "a3", "last_active": "2026-01-03 10:00:00", "mention_of": "w-1"},
                        "w-7": {"agent": "a3", "last_active": "2026-01-03 10:00:00", "dispatched_from": "w-1"},
                        "w-8": {"agent": "a3", "last_active": "2026-01-03 10:00:00", "app": {"id": "x"}}}

            def _blank_app(self, t):
                return bool(t[2].get("app"))
        with patch.object(platform.agents, "all_agents", return_value=list(ags)), \
                patch.object(platform.agents, "get", side_effect=ags.get), \
                patch.object(platform, "_busy_of", side_effect=lambda a: [{"busy": True}] if a["id"] == "a3" else []), \
                patch.object(platform, "app_bound", return_value=None), \
                patch.object(platform.bases, "status", return_value={}), \
                patch.object(platform, "models_now", return_value={}):
            r = platform.app_info("obsidian", None, PF(), others=False)
        self.assertEqual({x["id"]: x["busy"] for x in r["agents"]}, {"a1": True, "a2": False, "a3": True})   # 网页对话或飞书、微信里在干活都算
        self.assertEqual({x["id"]: x["used_at"] for x in r["agents"]}, {"a1": None, "a2": "2026-01-02 10:00:00", "a3": None})


class OtherMachinesTests(unittest.TestCase):
    """/api/appagent 的 other_machines（#1081）：别的电脑上的 Agent 按电脑分组，桌面助理这类应用照它列出来。"""
    def test_groups(self):
        from ccim import platform
        ms = [{"id": "me", "name": "本机", "me": True, "online": True}, {"id": "m2", "name": "书房", "me": False, "online": True},
              {"id": "m3", "name": "公司", "me": False, "online": False}, {"id": "m4", "name": "别人的", "me": False, "online": True, "shared": True},
              {"id": "m5", "name": "空的", "me": False, "online": True}]
        view = {"machines": ms, "agents": [
            {"id": "a0", "name": "本机的", "machine": "me"},
            {"id": "a1", "name": "甲", "machine": "m2", "busy": True, "cwd": "/x"},
            {"id": "a2", "name": "乙", "machine": "m3", "busy": True},                   # 离线电脑上的不算在干活
            {"id": "a3", "name": "访客的", "machine": "m2", "account": "guest"},
            {"id": "a4", "name": "共享来的", "machine": "m4"}]}

        class Peers:
            def machines(self):
                return ms

        class PF:
            peers = Peers()
        with patch.object(platform, "shared_state", lambda pf, acct, local: view):
            r = platform._other_machines(PF())
        self.assertEqual([(g["id"], g["name"], g["online"], [(a["id"], a["busy"]) for a in g["agents"]]) for g in r],
                         [("m2", "书房", True, [("a1", True)]), ("m3", "公司", False, [("a2", False)])])
        self.assertNotIn("cwd", r[0]["agents"][0])

    def test_uses_last_state_without_waiting(self):
        """用上次汇总的，不等重算；放久了在后台再算，同时只算一份（#1093）。"""
        import threading
        import time
        from ccim import platform
        go, calls = threading.Event(), []

        class PF:
            merged_last, recent_lock = (time.time(), {"n": 1}), threading.Lock()

        def slow(pf, acct, local):
            calls.append(1)
            go.wait(5)
        with patch.object(platform, "shared_state", slow):
            self.assertEqual(platform._recent_state(PF), {"n": 1})
            self.assertEqual(calls, [])                       # 刚汇总过的不重算
            PF.merged_last = time.time() - platform.RECENT_STATE - 1, {"n": 2}
            self.assertEqual([platform._recent_state(PF) for _ in range(3)], [{"n": 2}] * 3)
            go.set()
            for _ in range(200):
                if not PF.recent_lock.locked():
                    break
                time.sleep(0.01)
        self.assertEqual(calls, [1])
        self.assertFalse(PF.recent_lock.locked())

    def test_single_machine(self):
        from ccim import platform

        class PF:
            class peers:
                @staticmethod
                def machines():
                    return [{"id": "me", "me": True}]
        with patch.object(platform, "shared_state", side_effect=AssertionError("只有一台不用汇总")):
            self.assertEqual(platform._other_machines(PF()), [])
