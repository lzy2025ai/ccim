"""应用卡片（#943）：字段检查、图标封面存一份、记录和文件放行、群里带回、网页里能不能点。"""
import asyncio
import http.server
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from ccim import appcard
from ccim.channels.base import Channel
from ccim.platform import Logs, Platform, WebChannel

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20
OK = {"app": "收藏", "title": "新增 62 条", "buttons": [{"text": "去看", "url": "http://127.0.0.1:9/new"}]}


class Srv(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = PNG if self.path.startswith("/ok") else b"<svg onload=alert(1)>"
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class CleanTests(unittest.TestCase):
    def test_links_must_be_http(self):
        for bad in ("javascript:alert(1)", "file:///etc/passwd", "/new", "http://", "http://a b", "data:text/html,x", "http://a:99999/"):
            with self.assertRaises(appcard.Problem, msg=bad):
                appcard.clean({**OK, "buttons": [{"text": "x", "url": bad}]})
            with self.assertRaises(appcard.Problem, msg=bad):
                appcard.clean({**OK, "items": [{"title": "x", "url": bad}]})

    def test_required_and_limits(self):
        for bad in ({"app": ""}, {"title": ""}, {"buttons": []}, {"buttons": OK["buttons"] * 4}, {"items": [{"title": "x"}] * 7},
                    {"stats": [{"label": "a", "value": 1}] * 5}, {"stats": "61"}, {"color": "red;x"}, {"items": [{"sub": "x"}]}):
            with self.assertRaises(appcard.Problem, msg=bad):
                appcard.clean({**OK, **bad})
        c = appcard.clean({**OK, "stats": [{"label": "抖音", "value": 0}], "desc": "字" * 500})
        self.assertEqual(c["stats"], [{"label": "抖音", "value": "0"}])       # 0 也是数字，不当成没写
        self.assertEqual(len(c["desc"]), 200)

    def test_local(self):
        for u, want in (("http://127.0.0.1:1/", True), ("http://localhost/x", True), ("http://[::1]:3/", True), ("https://a.com/", False),
                        ("http://127.0.0.1.a.com/", False), ("http://192.168.1.2/", False)):
            self.assertEqual(appcard.is_local(u), want, u)


class PostTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Srv)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        self.pf = object.__new__(Platform)
        self.ch = object.__new__(WebChannel)
        self.ch.logs, self.ch.platform, self.ch._emit = Logs(self.dir), self.pf, lambda *a: None
        self.pf.channel, self.pf.chats = self.ch, lambda: {"c": {}}
        self.pf.mentions = SimpleNamespace(_chat=lambda c: None)
        self.ch.shown_in = lambda c: c

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.dir)

    def test_images_are_kept(self):
        card = appcard.clean({**OK, "icon": self.url + "/ok", "items": [
            {"title": "一", "cover": self.url + "/ok?1"}, {"title": "二", "cover": self.url + "/svg"},
            {"title": "三", "cover": "http://127.0.0.1:1/x"}, {"title": "四", "cover": "/secret.png"}, {"title": "五"}]})
        missed = asyncio.run(self.ch.send_app_card("c", card, lambda p: (p, "只能发送项目里的文件。")))
        rec = self.ch.logs.read("c")[-1]
        self.assertEqual(rec["type"], "appcard")
        self.assertEqual(len(missed), 3)                                      # SVG、连不上的、不许发的
        self.assertEqual(["cover" in x for x in rec["items"]], [True, False, False, False, False])
        for p in appcard.paths(rec):
            self.assertEqual(Path(p).read_bytes(), PNG)
        self.assertEqual(len(appcard.paths(rec)), 2)
        self.assertNotIn(self.url + "/ok", json.dumps(rec))                    # 存下来的是本机那份
        self.assertIn("新增 62 条", rec["text"])

    def test_peer_result_carries_the_card(self):
        start = time.time()
        asyncio.run(self.ch.send_app_card("c", appcard.clean({**OK, "icon": "藏", "color": "#112233", "desc": "说明",
                                                              "stats": [{"label": "a", "value": 1}]}), None))
        self.pf.peer_results, self.pf.peer_runs = {"t": {"done": True}}, {"t": ("c", start)}
        self.ch.progress_of = {}
        x = self.pf.peer_result("t")["sent"][0]
        for k in ("name", "icon", "color", "title", "desc", "stats", "buttons", "text"):
            self.assertIn(k, x)

    def test_other_channels_send_text(self):
        got = []

        class C(Channel):
            def __init__(self):
                pass

            async def send_text(self, chat_id, markdown, reply_to=None, uid=None):
                got.append(markdown)
        self.assertEqual(asyncio.run(C().send_app_card("c", appcard.clean(OK), None)), [])
        self.assertIn("去看（在电脑上打开）：http://127.0.0.1:9/new", got[0])


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class PageTests(unittest.TestCase):
    def test_links_and_escaping(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        i = html.index("function cardUrl(")
        code = html[i:html.index("// ================= 任务面板（#48）", i)]
        script = """
const assert = require("node:assert/strict");
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => "&#" + c.charCodeAt(0) + ";"), q = s => esc(JSON.stringify(s));
const ICON = {devices: ""}, sentUrl = (r, p) => "/f?" + p, drawThread = () => {};
let ctxMachine = "mac", S = {me: "mac"}, coarse = false, location = {hostname: "127.0.0.1"};
const machineOf = id => ({mac: {name: "我的 Mac"}})[id], matchMedia = () => ({matches: coarse});
const store = {}, localStorage = {getItem: k => store[k] ?? null, setItem: (k, v) => { store[k] = v; }};
""" + code + """
const r = {name: "<b>收藏", title: "<img src=x onerror=1>", items: [{title: "一", url: "http://127.0.0.1:9/a", cover: "c.png"}, {title: "二", url: "javascript:alert(1)"}],
  buttons: [{text: "去看", url: "http://127.0.0.1:9/new"}, {text: "官网", url: "https://a.com/"}]};
const n = (h, re) => (h.match(re) || []).length;
let h = appCard(r);
assert.equal(n(h, /href="http:&#|href="http:\\/\\/127/g), 3);        // 标题、第一条、第一个按钮
assert.ok(!h.includes("javascript:") && !h.includes("<img src=x") && !h.includes("ac-at"));
// 手机上从服务器打开：本机地址不给点，公网的照常
S = {me: "hub", hub: {}}; location.hostname = "ccim.example.com"; coarse = true;
h = appCard(r);
assert.ok(!h.includes("127.0.0.1") && h.includes("https://a.com/") && h.includes("「去看」在「我的 Mac」上打开") && !h.includes("btn primary") && !h.includes("我就在"));
// 电脑上从服务器打开：说了就在这台，之后能点
coarse = false;
assert.ok(appCard(r).includes("我就在这台电脑上"));
setBrowserOn("mac");
h = appCard(r);
assert.ok(h.includes("127.0.0.1:9/new") && !h.includes("ac-at"));
// 本机网页上看别的电脑发的
S = {me: "mac"}; location.hostname = "localhost";
h = appCard({...r, mid: "other"});
assert.ok(!h.includes("127.0.0.1") && h.includes("在应用所在的电脑上打开") && !h.includes("我就在"));
"""
        p = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)


if __name__ == "__main__":
    unittest.main()
