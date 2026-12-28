"""应用连服务器总控（#979）：令牌只能用对话要用的接口、每台设备一个令牌、以前的令牌照样能用。临时目录里跑，不碰真实登记表。"""
import hashlib
import http.client
import json
import re
import shutil
import subprocess
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from ccim import appconn, appscope, hubserver
from ccim.peers import OWNER
from tests.test_appconn import TmpHome

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "https://appassets.androidplatform.net"


class HubCase(TmpHome):
    def setUp(self):
        super().setUp()
        self.hub = hubserver.Hub("https://hub.example")
        hubserver._save("accounts.json", {OWNER: {"name": "admin", "password": {"x": 1}}})
        hubserver._save("settings.json", {"accounts": True})
        self.sent = []

        def forward(mid, method, path, body=b"", headers=None):
            self.sent.append((method, path))
            return 200, "application/json", b'{"ok": true}'
        self.hub.peers.nodes["mac"] = {"name": "Mac", "key": "k"}
        self.hub.peers.seen["mac"] = time.time() + 3600
        self.hub.peers.forward = forward
        srv = ThreadingHTTPServer(("127.0.0.1", 0), hubserver._handler(self.hub))
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.port = srv.server_address[1]
        self.web = "ccim_hub=" + self.hub.new_session(OWNER)

    def req(self, method, path, body=None, cookie=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(c.close)
        c.request(method, path, body=json.dumps(body).encode() if body is not None else None,
                  headers={"X-CCIM": "1", "Host": "127.0.0.1", **({"Cookie": cookie} if cookie else {}), **headers})
        r = c.getresponse()
        return r.status, dict(r.getheaders()), r.read()

    def connect(self, **kw):
        st, _, d = self.req("POST", "/api/appconn/connect", {"id": "notes", "name": "笔记", "origin": ORIGIN, **kw}, self.web)
        self.assertEqual(st, 200, d)
        return json.loads(d)["token"]

    def login(self, token):
        st, h, _ = self.req("POST", "/auth/app", {"app": "notes", "token": token})
        return h["Set-Cookie"].split(";")[0] if st == 200 else None

    def info(self, cookie):
        st, _, d = self.req("GET", "/api/appconn/info?app=notes", cookie=cookie)
        return json.loads(d) if st == 200 else st

    def devices(self):
        apps = json.loads(self.req("GET", "/api/appconn", cookie=self.web)[2])["apps"]
        return apps[0]["devices"] if apps else []


class ScopeTests(HubCase):
    def test_listed_paths_exist(self):
        src = "".join((ROOT / "ccim" / f).read_text(encoding="utf-8") for f in ("platform.py", "hubserver.py"))
        for p in appscope.GET | appscope.POST:
            self.assertIn(f'"{p}"', src, p)

    def test_only_listed_paths_reach_the_computer(self):
        """平台、总控的接口逐个试：表里没有的都拦下，不转给电脑。"""
        ck = self.login(self.connect())
        src = "".join((ROOT / "ccim" / f).read_text(encoding="utf-8") for f in ("platform.py", "hubserver.py"))
        every = set(re.findall(r'"(/api/[a-z_/]*[a-z_])"', src)) | {"/api/brand_new"}
        self.assertGreater(len(every), 150)
        for p in sorted(every):
            for method, table in (("GET", appscope.GET), ("POST", appscope.POST)):
                if p in table:
                    continue
                self.sent.clear()
                st, _, d = self.req(method, p, {} if method == "POST" else None, ck)
                self.assertEqual((st, self.sent), (403, []), f"{method} {p}")
                self.assertEqual(json.loads(d)["error"], appscope.DENIED)

    def test_account_and_pairing(self):
        ck = self.login(self.connect())
        before = self.hub.accounts()
        for p, b in (("/api/accounts/save", {"fields": {"name": "x"}}), ("/api/accounts/save", {"id": OWNER, "fields": {"password": "123456789"}}),
                     ("/api/peers/code", {}), ("/api/peers/remove", {"id": "mac"}), ("/api/appconn/connect", {"id": "x", "origin": "app://x"}),
                     ("/api/appconn/disconnect", {"id": "notes"}), ("/api/global", {"model": "x"}), ("/api/remote/exec", {"command": "id"})):
            self.assertEqual(self.req("POST", p, b, ck)[0], 403, p)
        self.assertEqual(self.req("GET", "/api/accounts", cookie=ck)[0], 403)
        self.assertEqual(self.hub.accounts(), before)
        self.assertEqual(self.req("GET", "/api/accounts", cookie=self.web)[0], 200)      # 网页上照常

    def test_conditions(self):
        ok = lambda m, p, b=None, **q: appscope.allowed("notes", m, p, q, b)
        self.assertTrue(ok("POST", "/api/agent/save", {"fields": {"name": "新", "role": "", "app": {"id": "notes"}}}))
        self.assertFalse(ok("POST", "/api/agent/save", {"id": "a1", "fields": {"name": "改"}}))
        self.assertFalse(ok("POST", "/api/agent/save", {"fields": {"name": "新", "from_chat": "w-1"}}))
        self.assertTrue(ok("POST", "/api/appagent/bind", {"app": "notes", "agent": None}))
        self.assertFalse(ok("POST", "/api/appagent/bind", {"app": "other", "agent": None}))
        self.assertTrue(ok("GET", "/api/file", chat="w-1", path="/a.png"))
        self.assertFalse(ok("GET", "/api/file", chat="@fs", path="/a.png"))
        self.assertFalse(ok("GET", "/api/doc", chat="@fs", path="/a.md"))
        self.assertFalse(ok("POST", "/api/doc/save", {"chat": "@fs", "path": "/a.md"}))
        self.assertTrue(ok("GET", "/api/space", todos="1"))
        self.assertFalse(ok("GET", "/api/space"))
        self.assertFalse(ok("GET", "/api/space", todos="1", inbox="1"))
        self.assertTrue(ok("POST", "/api/upload"))
        self.assertFalse(ok("POST", "/api/upload", transfer="1"))
        self.assertFalse(ok("PUT", "/api/chats"))
        self.assertFalse(appscope.sees({"type": "pairing"}))

    def test_chat_reaches_the_computer(self):
        ck = self.login(self.connect())
        for m, p, b in (("GET", "/api/chats?app=notes", None), ("POST", "/api/chat/new", {"temp": {}}), ("POST", "/api/chat/send", {"id": "w-1", "text": "你好"}),
                        ("POST", "/api/appagent/bind", {"app": "notes", "agent": "a1"}), ("GET", "/api/dirs?path=", None)):
            self.sent.clear()
            self.assertEqual(self.req(m, p, b, ck)[0], 200, p)
            self.assertEqual(self.sent, [(m, p)])
        self.sent.clear()                                         # 录音不是 JSON，照样转过去
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", "/api/voice/chunk?sid=s&seq=0", body=b"\x00\xff" * 50, headers={"X-CCIM": "1", "Host": "127.0.0.1", "Cookie": ck})
        self.assertEqual(c.getresponse().status, 200)
        c.close()
        self.assertEqual(len(self.sent), 1)


class DeviceTests(HubCase):
    def test_two_devices(self):
        t1, t2 = self.connect(device="p1", device_name="手机"), self.connect(device="p2", device_name="平板", origin="http://localhost")
        c1, c2 = self.login(t1), self.login(t2)
        self.assertEqual([d["name"] for d in self.devices()], ["手机", "平板"])
        self.assertTrue(all(d["seen"] and "tok" not in d for d in self.devices()))
        self.assertEqual((self.info(c1)["origin"], self.info(c2)["origin"]), (ORIGIN, "http://localhost"))   # 各按自己登记的来源核对
        self.assertEqual(self.hub.app_origins(), ["http://localhost", ORIGIN])
        self.assertEqual(self.req("POST", "/api/appconn/disconnect", {"id": "notes", "device": "p1"}, self.web)[0], 200)
        self.assertEqual((self.info(c1), self.login(t1)), (401, None))
        self.assertTrue(self.info(c2)["connected"])
        self.assertIsNotNone(self.login(t2))
        self.req("POST", "/api/appconn/disconnect", {"id": "notes", "device": "p2"}, self.web)      # 最后一台断开，应用也去掉
        self.assertEqual((self.info(c2), self.devices(), self.hub.app_origins()), (401, [], []))

    def test_same_device_again(self):
        t1, other = self.connect(device="p1"), self.connect(device="p2")
        c1, co = self.login(t1), self.login(other)
        t2 = self.connect(device="p1")
        self.assertEqual((self.info(c1), self.login(t1)), (401, None))
        self.assertTrue(self.login(t2) and self.info(co)["connected"])
        self.assertEqual(len(self.devices()), 2)

    def test_old_token_keeps_working(self):
        """分设备之前连的：令牌、换来的登录都不作废，列成一台，能单独断开。"""
        h = hashlib.sha256(b"old-token").hexdigest()
        hubserver._save("apps.json", {OWNER: {"notes": {"id": "notes", "name": "笔记", "origin": "app://old", "at": 1, "seen": 2, "tok": h}}})
        hubserver._save("app_sessions.json", {hashlib.sha256(b"sess").hexdigest(): {"exp": time.time() + 99, "acct": OWNER, "app": "notes", "tok": h}})
        self.assertEqual(self.info("ccim_app=sess")["origin"], "app://old")
        new = self.connect(device="p1")
        self.assertEqual(self.info("ccim_app=sess")["origin"], "app://old")
        self.assertIsNotNone(self.login("old-token"))
        self.assertEqual([d["id"] for d in self.devices()], ["old", "p1"])
        self.req("POST", "/api/appconn/disconnect", {"id": "notes", "device": "old"}, self.web)
        self.assertEqual((self.info("ccim_app=sess"), self.login("old-token")), (401, None))
        self.assertIsNotNone(self.login(new))

    def test_push_stops_when_disconnected(self):
        streams = []
        for d in ("p1", "p2"):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            self.addCleanup(c.close)
            c.request("GET", "/api/events", headers={"Host": "127.0.0.1", "Cookie": self.login(self.connect(device=d))})
            r = c.getresponse()
            self.assertEqual(r.read(6), b": hi\n\n")
            streams.append(r)
        self.req("POST", "/api/appconn/disconnect", {"id": "notes", "device": "p1"}, self.web)
        self.hub.channel.events.publish({"type": "pairing", "_acct": OWNER})
        self.hub.channel.events.publish({"type": "idle", "chat": "w-1"})
        self.assertEqual(streams[0].read(), b"")                  # 断开的停了
        self.assertIn(b"machines", streams[1].readline())
        streams[1].readline()
        self.assertIn(b"idle", streams[1].readline())             # 另一台照常收，看不到新电脑接入的进度

    def test_device_name(self):
        ua = "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 Chrome/130.0 Mobile Safari/537.36"
        self.assertEqual(appconn.device_name(ua), "安卓手机")
        self.assertEqual(appconn.device_name("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)"), "iPhone")
        self.req("POST", "/api/appconn/connect", {"id": "notes", "origin": ORIGIN}, self.web, **{"User-Agent": ua})
        self.assertEqual(self.devices()[0]["name"], "安卓手机")

    def test_too_many(self):
        for i in range(hubserver.MAX_DEVICES):
            self.connect(device=f"p{i}")
        self.assertEqual(self.req("POST", "/api/appconn/connect", {"id": "notes", "origin": ORIGIN, "device": "one-more"}, self.web)[0], 400)
        self.connect(device="p0")


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class ConnectPageTests(unittest.TestCase):
    def test_phone_shows_content(self):
        html = (ROOT / "ccim/web.html").read_text(encoding="utf-8")

        def block(a, b):
            i = html.index(a)
            return html[i:html.index(b, i)]
        code = block("const onConnectApp =", "// 列表收起时的气泡") + block("const CA_DEV =", "async function renderAppConns(")
        script = r"""
const assert = require("node:assert/strict"), store = {};
const localStorage = {getItem: k => store[k] ?? null, setItem: (k, v) => { store[k] = v; }};
const EMBED = false, current = {}, cls = new Set(["cards"]), els = {"#main": {}, "#ca-ok": {}}, sent = [];
const document = {querySelector: () => ({classList: {add: c => cls.add(c), remove: c => cls.delete(c)}})}, window = {}; window.top = window;
const $ = s => els[s], esc = s => s, narrow = () => true, act = f => f();
const api = async (p, b) => { sent.push(b); return {token: "T", url: "https://hub", back: b.back}; };
let location = {hash: "#/connect-app?id=notes&name=笔记&origin=https://a.b&back=notes://ok&device_name=小米"};
""" + code + r"""
(async () => {
  assert.equal(phoneMain(), true); renderConnectApp();
  assert.ok(cls.has("phone-main") && !cls.has("cards")); assert.match(els["#main"].innerHTML, /允许「笔记」连接/);
  await els["#ca-ok"].onclick();
  assert.equal(location.href, "notes://ok?app=notes&token=T&url=https%3A%2F%2Fhub"); assert.match(els["#main"].innerHTML, /打开「笔记」/);
  assert.equal(sent[0].device_name, "小米"); assert.match(sent[0].device, /^b[0-9a-f]{16}$/);
  await els["#ca-ok"].onclick(); assert.equal(sent[1].device, sent[0].device);
  location = {hash: "#/chats"}; assert.equal(phoneMain(), false);
})().catch(e => { console.error(e); process.exit(1); });
"""
        p = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)


if __name__ == "__main__":
    unittest.main()
