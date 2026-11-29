"""服务器总控的账号（#154）：迁移老账号、账号名 + 密码、动态码可选、停用和到期，按电脑开权限，电脑按账号隔开；不读真实登记表。"""
import http.client
import json
import os
import secrets
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import unquote

from ccim import hubserver, peers, registry, vault


def code(secret, step=0):
    return hubserver.totp_at(secret, int(time.time()) // 30 + step)


class HubAccountTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for p in (patch.object(registry, "HOME", self.tmp.name),
                  patch.object(registry, "REG", os.path.join(self.tmp.name, "registry.json"))):
            p.start()
            self.addCleanup(p.stop)
        self.hub = hubserver.Hub("https://hub.example")
        hubserver._save("settings.json", {"accounts": True})

    def owner(self):
        t = self.hub.setup_token()
        d = self.hub.setup_begin(t)
        self.hub.setup_finish(t, "owner-password", code(d["secret"]))
        return d["secret"]

    def member(self, name, **f):
        r = self.hub.account_save(None, dict({"name": name}, **f))
        return r["id"], r["password"]

    def add_node(self, mid, account=None):
        self.hub.peers.nodes[mid] = dict({"name": mid, "key": "k"}, **({"account": account} if account else {}))

    def serve(self, aid):
        tok = self.hub.new_session(aid)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), hubserver._handler(self.hub))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def req(method, path, machine=None, body=None, extra=None):
            c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
            h = dict({"X-CCIM": "1", "Cookie": f"ccim_hub={tok}", "Host": "127.0.0.1"}, **(extra or {}))
            if machine:
                h["X-Machine"] = machine
            c.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=h)
            r = c.getresponse()
            out = r.status, json.loads(r.read() or b"{}")
            c.close()
            return out
        return req

    def test_vault_preferences_use_the_signed_in_account(self):
        self.owner()
        aid, _ = self.member("笔记用户")
        self.add_node("test-node")
        self.hub.peers.nodes["test-node"]["shares"] = {aid: {}}
        self.hub.peers.seen["test-node"] = time.time()
        self.hub.peers.guest_ok["test-node"] = True
        req = self.serve(aid)
        owner = self.serve(hubserver.OWNER)
        shared = os.path.join(self.tmp.name, "shared")
        os.mkdir(shared)

        def forward(mid, method, path, body, headers):
            self.assertEqual(mid, "test-node")
            self.assertEqual(headers["X-Account"], aid)
            if method == "GET":
                self.assertEqual(path, "/api/space")
                data = {"notes": []}
            else:
                self.assertEqual(path, vault.API)
                data = vault.device(aid, os.path.realpath(shared), json.loads(body))
            return 200, "application/json", json.dumps(data).encode()

        with patch.object(self.hub.peers, "forward", side_effect=forward):
            self.assertEqual(req("GET", vault.PREFS)[1]["recent"], [])
            st, result = req("POST", vault.SELECT, body={"machine": "test-node", "path": shared})
            self.assertEqual(st, 200)
            self.assertEqual(req("GET", vault.PREFS)[1]["recent"], result["recent"])
            self.assertEqual(owner("GET", vault.PREFS)[1]["recent"], [])
            self.assertEqual(req("POST", vault.API, body={"op": "register", "path": shared})[0], 403)

    def test_old_single_account_migrates_to_owner(self):
        salt, h = hubserver.hash_password("old-password")
        hubserver._save("auth.json", {"password": {"salt": salt, "hash": h}, "totp": "JBSWY3DPEHPK3PXP", "totp_last": 0})
        hubserver._save("sessions.json", {"x" * 64: time.time() + 100})
        self.assertEqual(self.hub.accounts()[hubserver.OWNER]["name"], "admin")
        self.assertIsNone(self.hub.setup_token())
        self.assertEqual(self.hub.session_account("unused"), None)
        with self.assertRaises(hubserver.NeedCode):            # 主人要动态码
            self.hub.login("1.1.1.1", "", "old-password", "")
        tok = self.hub.login("1.1.1.1", "", "old-password", code("JBSWY3DPEHPK3PXP"))   # 账号名留空也算主人
        self.assertEqual(self.hub.session_account(tok), hubserver.OWNER)

    def test_member_name_and_generated_password(self):
        osec = self.owner()
        aid, pw = self.member("家人")
        self.assertRegex(pw, r"^[A-Za-z2-9]{4}-[A-Za-z2-9]{4}-[A-Za-z2-9]{4}$")
        self.assertEqual(self.hub.session_account(self.hub.login("1.1.1.1", "家人", pw, "")), aid)
        self.assertEqual(self.hub.session_account(self.hub.login("1.1.1.2", "admin", "owner-password", code(osec, 1))),
                         hubserver.OWNER)
        with self.assertRaises(PermissionError):
            self.hub.login("1.1.1.3", "家人", "wrong-password", "")
        with self.assertRaises(ValueError):
            self.member("家人")
        _, pw2 = self.member("朋友", password="my-own-pass")
        self.assertEqual(pw2, "my-own-pass")
        with self.assertRaises(ValueError):
            self.member("太短", password="short")

    def test_remember_device(self):
        """记住这台设备（#421）：对得上的设备不用动态码；别的账号、改了密码、取消后都要重新输。"""
        osec = self.owner()
        aid, pw = self.member("家人")
        dev = self.hub.remember_device(hubserver.OWNER)
        tok = self.hub.login("1.1.1.1", "admin", "owner-password", "", dev)
        self.assertEqual(self.hub.session_account(tok), hubserver.OWNER)
        with self.assertRaises(hubserver.NeedCode):
            self.hub.login("1.1.1.1", "admin", "owner-password", "", "not-a-device")
        with self.assertRaises(PermissionError):                  # 记住了设备，密码照样要对
            self.hub.login("1.1.1.1", "admin", "wrong-password", "", dev)
        self.assertFalse(self.hub.device_ok(dev, aid))            # 别的账号用不了
        self.assertEqual(self.hub.account_list()["my_devices"], 1)
        self.hub.account_save(hubserver.OWNER, {"password": "owner-password-2"})
        with self.assertRaises(hubserver.NeedCode):
            self.hub.login("1.1.1.1", "admin", "owner-password-2", "", dev)
        dev = self.hub.remember_device(hubserver.OWNER)
        self.hub.account_save(hubserver.OWNER, {"forget_devices": True})
        self.assertFalse(self.hub.device_ok(dev, hubserver.OWNER))
        self.assertEqual(self.hub.account_list()["my_devices"], 0)

    def test_remember_device_cookie(self):
        """登录时勾了记住：发一个只给 /auth 用的 cookie，下次登录带上它就不用动态码。"""
        osec = self.owner()
        self.serve(hubserver.OWNER)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), hubserver._handler(self.hub))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def login(body, cookie=""):
            c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
            c.request("POST", "/auth/login", body=json.dumps(body).encode(),
                      headers={"X-CCIM": "1", "Host": "127.0.0.1", "Content-Type": "application/json", "Cookie": cookie})
            r = c.getresponse()
            out = r.status, r.headers.get_all("Set-Cookie") or []
            r.read()
            c.close()
            return out
        st, cookies = login({"name": "admin", "password": "owner-password", "code": code(osec, 1), "remember": True})
        self.assertEqual(st, 200)
        dev = next(x for x in cookies if x.startswith("ccim_dev="))
        self.assertIn("Path=/auth", dev)
        self.assertIn("HttpOnly", dev)
        st, _ = login({"name": "admin", "password": "owner-password"}, dev.split(";")[0])
        self.assertEqual(st, 200)
        st, _ = login({"name": "admin", "password": "owner-password"})
        self.assertEqual(st, 401)

    def test_resume_with_device(self):
        """浏览器丢了 cookie（#603）：网页本地存的设备令牌能直接登回去；退出、改密码后不行。"""
        osec = self.owner()
        self.serve(hubserver.OWNER)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), hubserver._handler(self.hub))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def post(path, body, cookie=""):
            c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
            c.request("POST", path, body=json.dumps(body).encode(),
                      headers={"X-CCIM": "1", "Host": "127.0.0.1", "Content-Type": "application/json", "Cookie": cookie})
            r = c.getresponse()
            out = r.status, json.loads(r.read() or b"{}"), r.headers.get_all("Set-Cookie") or []
            c.close()
            return out
        st, d, _ = post("/auth/login", {"name": "admin", "password": "owner-password", "code": code(osec, 1), "remember": True})
        self.assertEqual(st, 200)
        dev = d["device"]
        st, _, cookies = post("/auth/resume", {"device": dev})            # 没有任何 cookie 也能登回去
        self.assertEqual(st, 200)
        hub_ck = next(x for x in cookies if x.startswith("ccim_hub=")).split(";")[0]
        self.assertTrue(self.hub.session_ok(hub_ck.split("=", 1)[1]))
        st, _, _ = post("/auth/login", {"name": "admin", "password": "owner-password", "device": dev})   # 不用动态码
        self.assertEqual(st, 200)
        _, _, again = post("/auth/resume", {"device": dev})                # 同时来的几个请求共用一个登录
        self.assertEqual(next(x for x in again if x.startswith("ccim_hub=")).split(";")[0], hub_ck)
        self.assertEqual(post("/auth/resume", {"device": "nope"})[0], 401)
        self.assertEqual(post("/auth/resume", {})[0], 401)
        post("/auth/logout", {"device": dev}, hub_ck)                      # 主动退出：这台设备作废
        self.assertEqual(post("/auth/resume", {"device": dev})[0], 401)
        dev = self.hub.remember_device(hubserver.OWNER)
        self.hub.account_save(hubserver.OWNER, {"password": "owner-password-2"})
        self.assertEqual(post("/auth/resume", {"device": dev})[0], 401)   # 改了密码

    def test_disable_expire_and_reset(self):
        self.owner()
        aid, pw = self.member("朋友")
        tok = self.hub.login("1.1.1.1", "朋友", pw, "")
        self.hub.account_save(aid, {"disabled": True})
        self.assertIsNone(self.hub.session_account(tok))
        with self.assertRaisesRegex(PermissionError, "停用或到期"):
            self.hub.login("1.1.1.1", "朋友", pw, "")
        self.hub.account_save(aid, {"disabled": False, "expires": time.time() - 10})
        with self.assertRaises(PermissionError):
            self.hub.login("1.1.1.1", "朋友", pw, "")
        self.assertEqual(self.hub.account_list()["accounts"][0]["state"], "expired")
        self.hub.account_save(aid, {"expires": 0})
        tok = self.hub.login("1.1.1.1", "朋友", pw, "")
        r = self.hub.account_save(aid, {"password": "brand-new-pw"})   # 改了密码：已登录的要重新登录
        self.assertEqual(r["password"], "brand-new-pw")
        self.assertIsNone(self.hub.session_account(tok))

    def test_member_totp_optional(self):
        self.owner()
        aid, pw = self.member("家人")
        r = self.hub.account_save(aid, {"totp": True})
        token = r["bind"]["link"].split("token=")[1]
        d = self.hub.setup_begin(token)
        self.assertTrue(d["bind"])
        self.hub.setup_finish(token, "", code(d["secret"]))       # 只绑验证器，不改密码
        with self.assertRaises(hubserver.NeedCode):
            self.hub.login("1.1.1.1", "家人", pw, "")
        self.hub.login("1.1.1.1", "家人", pw, code(d["secret"], 1))
        self.hub.account_save(aid, {"totp": False})
        self.hub.login("1.1.1.1", "家人", pw, "")

    def test_machines_split_by_account(self):
        self.owner()
        aid, _ = self.member("家人")
        self.add_node("m-own")
        self.add_node("m-fam", aid)
        p = self.hub.peers
        self.assertEqual({m["id"] for m in p.machines(hubserver.OWNER)}, {"m-own"})
        self.assertEqual({m["id"] for m in p.machines(aid)}, {"m-fam"})
        self.assertFalse(p.same_account("m-own", "m-fam"))
        self.assertTrue(self.hub.visible(aid, {"_m": "m-fam"}))
        self.assertFalse(self.hub.visible(aid, {"_m": "m-own"}))
        self.assertFalse(self.hub.visible(hubserver.OWNER, {"_m": "m-fam"}))

    def test_pair_code_belongs_to_account(self):
        self.owner()
        aid, _ = self.member("家人")
        p = self.hub.peers
        with patch.object(p, "serve"):
            c = p.new_code(aid)["code"]
            p.pair({"code": c, "id": "m-new", "name": "新电脑"})
            self.assertEqual(p.owner_of("m-new"), aid)
            c2 = p.new_code(hubserver.OWNER)["code"]
            with self.assertRaises(PermissionError):           # 别的账号不能把它抢过去
                p.pair({"code": c2, "id": "m-new", "name": "新电脑"})
        self.hub.account_delete(aid)
        self.assertNotIn("m-new", p.nodes)

    def test_http_forward_only_to_own_machines(self):
        self.owner()
        aid, _ = self.member("家人")
        self.add_node("m-own")
        self.add_node("m-fam", aid)
        req = self.serve(aid)
        self.assertEqual(req("GET", "/api/chat?id=x", "m-own")[0], 404)       # 别人的电脑：没有这台
        self.assertEqual(req("GET", "/api/chat?id=x", "m-fam")[0], 503)       # 自己的：只是离线
        st = req("GET", "/api/state")[1]
        self.assertEqual([m["id"] for m in st["machines"]], ["m-fam"])
        self.assertFalse(st["account"]["owner"])
        self.assertEqual(req("GET", "/api/accounts")[0], 403)
        self.assertEqual(req("POST", "/api/accounts/save", body={"fields": {"name": "x"}})[0], 403)
        self.assertEqual(req("POST", "/api/peers/remove", body={"id": "m-own"})[0], 400)
        self.assertIn("m-own", self.hub.peers.nodes)

    def test_share_machine(self):
        self.owner()
        aid, _ = self.member("家人")
        self.add_node("m-own")
        self.add_node("m-other")
        p = self.hub.peers
        with self.assertRaises(ValueError):                  # 只能共享主人自己的电脑
            self.hub.account_save(aid, {"shares": {"m-nope": {"own": True}}})
        self.hub.account_save(aid, {"shares": {"m-own": {"agents": ["ag1"], "own": False, "codex": True, "dir": "~/x"}}})
        ms = p.machines(aid)
        self.assertEqual([(m["id"], m.get("shared")) for m in ms], [("m-own", True)])
        self.assertTrue(p.guest_of("m-own", aid))
        self.assertFalse(p.guest_of("m-own", hubserver.OWNER))
        self.assertEqual(p.machines(aid, own=True), [])
        self.assertEqual(self.hub.account_list()["accounts"][0]["shares"],
                         {"m-own": {"agents": ["ag1"], "own": False, "codex": True, "dir": "~/x"}})
        h = p.guest_headers(aid, "m-own")
        self.assertEqual(h["X-Account"], aid)
        self.assertEqual(json.loads(unquote(h["X-Account-Share"]))["agents"], ["ag1"])
        # 推送：访客只收自己的，主人收不到访客的
        self.assertTrue(self.hub.visible(aid, {"_m": "m-own", "_a": aid, "chat": "w-1"}))
        self.assertFalse(self.hub.visible(aid, {"_m": "m-own", "chat": "w-2"}))
        self.assertFalse(self.hub.visible(aid, {"_m": "m-own", "type": "schedule", "schedule": "s1"}))
        self.assertTrue(self.hub.visible(aid, {"_m": "m-own", "type": "skills", "chat": None}))
        self.assertFalse(self.hub.visible(hubserver.OWNER, {"_m": "m-own", "_a": aid, "chat": "w-1"}))
        self.assertTrue(self.hub.visible(hubserver.OWNER, {"_m": "m-own", "chat": "w-2"}))
        self.assertFalse(self.hub.visible(aid, {"_m": "m-other", "_a": aid}))
        # 转交时带上访客身份；那台电脑还是旧版本（不认访客）时不转
        seen, old = [], [True]

        def fwd(mid, method, path, body=b"", headers=None):
            seen.append(headers)
            st = {"agents": [{"id": "x"}]} if old[0] else {"agents": [], "guest": {}}
            return 200, "application/json", json.dumps(st if path.startswith("/api/state") else {}).encode()
        p.forward = fwd
        req = self.serve(aid)
        self.assertEqual(req("GET", "/api/chat?id=w-1", "m-own", extra={"X-Account": "owner"})[0], 409)
        p.online = lambda mid: True
        self.assertEqual(self.hub.state(aid)["agents"], [])  # 旧版本给的整份 state 也不显示
        old[0] = False
        p.guest_ok.clear()
        self.assertEqual(req("GET", "/api/chat?id=w-1", "m-own", extra={"X-Account": "owner"})[0], 200)
        self.assertEqual(seen[-1]["X-Account"], aid)
        self.hub.account_save(aid, {"shares": {"m-own": None}})
        self.assertEqual(p.machines(aid), [])
        self.hub.account_save(aid, {"shares": {"m-own": {"own": True}}})
        self.hub.account_delete(aid)
        self.assertNotIn("shares", p.nodes["m-own"])

    def test_owner_request_cannot_claim_account(self):
        """浏览器自己带的 X-Account 不往下传。"""
        self.owner()
        self.add_node("m-own")
        seen = []
        self.hub.peers.forward = lambda mid, method, path, body=b"", headers=None: (seen.append(headers), (200, "application/json", b"{}"))[1]
        req = self.serve(hubserver.OWNER)
        req("GET", "/api/chat?id=w-1", "m-own", extra={"X-Account": "a1", "X-Account-Share": "{}"})
        self.assertNotIn("X-Account", seen[-1])
        self.assertNotIn("X-Account-Share", seen[-1])


class AccountsOffTests(HubAccountTests):
    """多账号关着（默认）：和以前一样只有主人；账号管理、共享都没有。"""

    def test_off(self):
        osec = self.owner()
        aid, pw = self.member("家人")
        self.add_node("m-own")
        self.hub.account_save(aid, {"shares": {"m-own": {"own": True}}})
        member_tok = self.hub.login("1.1.1.1", "家人", pw, "")
        hubserver._save("settings.json", {})
        self.assertFalse(self.hub.accounts_on())
        self.assertIsNone(self.hub.session_account(member_tok))       # 已经登录的也不算了
        with self.assertRaises(PermissionError):
            self.hub.login("1.1.1.2", "家人", pw, "")
        tok = self.hub.login("1.1.1.3", "", "owner-password", code(osec, 1))
        self.assertEqual(self.hub.session_account(tok), hubserver.OWNER)
        self.assertFalse(self.hub.peers.guest_of("m-own", aid))
        self.assertNotIn("shares", self.hub.peers.machines(hubserver.OWNER)[0])
        req = self.serve(hubserver.OWNER)
        self.assertEqual(req("GET", "/api/accounts")[0], 403)
        self.assertEqual(req("POST", "/api/accounts/save", body={"fields": {"name": "x"}})[0], 403)
        self.hub.peers.online = lambda mid: False
        self.assertFalse(self.hub.state(hubserver.OWNER)["account"]["multi"])
        srv = ThreadingHTTPServer(("127.0.0.1", 0), hubserver._handler(self.hub))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        c.request("GET", "/", headers={"Host": "127.0.0.1"})
        page = c.getresponse().read().decode()
        c.close()
        self.assertIn('<div id="nmbox" hidden>', page)


class PeerCallTests(unittest.TestCase):
    """电脑之间经服务器调用：不同账号的电脑互相调不到。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for p in (patch.object(registry, "HOME", self.tmp.name),
                  patch.object(registry, "REG", os.path.join(self.tmp.name, "registry.json"))):
            p.start()
            self.addCleanup(p.stop)

    def test_call_across_accounts_refused(self):
        pf = type("PF", (), {})()
        from ccim.platform import Events
        pf.channel = type("C", (), {"events": Events()})()
        p = peers.Peers(pf, server=True)
        p.nodes = {"a": {"name": "a", "key": "ka"}, "b": {"name": "b", "key": "kb", "account": "a1"},
                   "c": {"name": "c", "key": "kc"}}
        srv = ThreadingHTTPServer(("127.0.0.1", 0), peers._handler(p))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        called = []
        p.forward = lambda *a, **k: (called.append(a[0]), (200, "application/json", b"{}"))[1]

        def call(src, key, target):
            ts, nonce, body = str(int(time.time())), secrets.token_hex(8), b""
            sig = peers._sign(key, "POST", "/peer/call", ts, nonce, peers._digest(body))
            c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
            c.request("POST", "/peer/call", body=body, headers={"X-Node": src, "X-Ts": ts, "X-Nonce": nonce, "X-Sig": sig,
                                                               "X-Target": target, "X-Method": "GET", "X-Path": "/api/state"})
            r = c.getresponse()
            r.read()
            c.close()
            return r.status

        self.assertEqual(call("a", "ka", "b"), 503)
        self.assertEqual(call("b", "kb", "a"), 503)
        self.assertEqual(call("a", "ka", "c"), 200)
        self.assertEqual(called, ["c"])
        self.assertEqual({m["id"] for m in p.machines(p.owner_of("b"))}, {"b"})


if __name__ == "__main__":
    unittest.main()
