"""安卓手机接入总控（#1086）：配对、手机不算电脑、只能取活和交结果、断开自己移除；phone 工具的参数和结果整理。
用 Python 照手机 App 的做法（签名、长轮询、交结果）走一遍协议，不碰真实主目录。"""
import base64
import gzip
import hashlib
import hmac
import http.client
import json
import os
import secrets
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

from ccim import peers, phone, registry
from ccim.platform import Events


def _read(p):
    with open(p, "rb") as f:
        return f.read()


def fake_pf():
    return types.SimpleNamespace(channel=types.SimpleNamespace(events=Events()))


class FakePhone:
    """照 android/ 里的做法：key 按字符串的 UTF-8 字节做 HMAC，回应也要验签。"""

    def __init__(self, port):
        self.port, self.id, self.key = port, "p" + secrets.token_hex(6), None

    def _post(self, path, body=b"", headers=None, signed=True):
        h = {"Content-Type": "application/json", **(headers or {})}
        nonce = secrets.token_hex(8)
        if signed:
            ts = str(int(time.time()))
            sig = hmac.new(self.key.encode(), "\n".join(["POST", path, ts, nonce, hashlib.sha256(body).hexdigest()]).encode(),
                           hashlib.sha256).hexdigest()
            h.update({"X-Node": self.id, "X-Ts": ts, "X-Nonce": nonce, "X-Sig": sig})
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=40)
        try:
            c.request("POST", path, body=body, headers=h)
            r = c.getresponse()
            data = r.read()
            if signed and r.status != 401:
                want = hmac.new(self.key.encode(), "\n".join(["resp", nonce, str(r.status), hashlib.sha256(data).hexdigest()]).encode(),
                                hashlib.sha256).hexdigest()
                assert hmac.compare_digest(r.getheader("X-Sig") or "", want), "回应签名不对"
            return r.status, json.loads(data or b"{}")
        finally:
            c.close()

    def pair(self, code):
        status, r = self._post("/peer/pair", json.dumps({"code": code, "id": self.id, "name": "Redmi K70", "kind": "phone"}).encode(),
                               signed=False)
        assert status == 200, r
        self.key = r["key"]
        return r

    def poll(self):
        return self._post("/peer/poll", json.dumps({"name": "Redmi K70", "protocol": 1}).encode())

    def reply(self, rid, obj):
        data = json.dumps(obj).encode()
        h = {"X-Rid": rid, "X-Status": "200", "X-Ctype": "application/json"}
        if len(data) > 4096:
            data, h["X-Enc"] = gzip.compress(data), "gzip"
        return self._post("/peer/reply", data, h)


class PhoneLinkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for p in (patch.object(registry, "HOME", self.tmp.name),
                  patch.object(registry, "REG", os.path.join(self.tmp.name, "registry.json")),
                  patch.object(peers, "POLL_WAIT", 1)):
            p.start()
            self.addCleanup(p.stop)
        self.hub = peers.Peers(fake_pf(), server=True)
        self.srv = peers.Server(("127.0.0.1", 0), peers._handler(self.hub))
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.phone = FakePhone(self.srv.server_address[1])
        with patch.object(peers.Peers, "serve", lambda self: None):
            self.phone.pair(self.hub.new_code()["code"])

    def test_phone_is_not_a_machine(self):
        self.assertEqual(self.hub.nodes[self.phone.id]["kind"], "phone")
        self.assertEqual(self.hub.machines(), [])
        self.assertEqual([p["name"] for p in self.hub.phones()], ["Redmi K70"])
        self.assertFalse(self.hub.phones()[0]["online"])
        status, r = self.phone.poll()
        self.assertEqual(status, 200)
        self.assertNotIn("machines", r)                  # 手机不用知道别的设备
        self.assertTrue(self.hub.phones()[0]["online"])
        self.assertEqual(self.hub.merged_state({"agents": [], "chats": [], "schedules": []})["phones"][0]["id"], self.phone.id)

    def test_forward_to_phone(self):
        got = {}
        self.phone.poll()                                # 来过轮询才算在线

        def call():
            got["r"] = self.hub.forward(self.phone.id, "POST", phone.ACT, json.dumps({"action": "look"}).encode(),
                                        {"Content-Type": "application/json"})
        t = threading.Thread(target=call)
        t.start()
        for _ in range(5):
            status, r = self.phone.poll()
            reqs = [m for m in r.get("msgs") or [] if m["kind"] == "req"]
            if reqs:
                break
        self.assertEqual(reqs[0]["path"], phone.ACT)
        self.assertEqual(json.loads(base64.b64decode(reqs[0]["body"]))["action"], "look")
        big = {"app": "com.example", "elements": [{"i": n, "text": "x" * 40} for n in range(200)]}   # 大的走 gzip
        self.assertEqual(self.phone.reply(reqs[0]["rid"], big)[0], 200)
        t.join(5)
        status, ctype, data = got["r"]
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data), big)

    def test_phone_only_polls_and_replies(self):
        for path in ("/peer/call", "/peer/push", "/peer/diary"):
            status, _ = self.phone._post(path, b"[]", {"X-Target": "x", "X-Path": "/api/state"})
            self.assertEqual(status, 403, path)

    def test_leave_removes_itself(self):
        self.assertEqual(self.phone._post("/peer/leave")[0], 200)
        self.assertEqual(self.hub.phones(), [])
        self.assertEqual(self.phone.poll()[0], 401)

    def test_no_pushes_to_phone(self):
        self.phone.poll()
        self.hub.stopping = False
        t = threading.Thread(target=self.hub._fanout_loop, daemon=True)
        t.start()
        time.sleep(0.2)
        self.hub.pf.channel.events.publish({"type": "machines"})
        time.sleep(0.3)
        self.hub.stopping = True
        self.assertTrue(self.hub._box(self.phone.id).empty())

    def test_computers_learn_about_phones(self):
        key = "k" * 64
        self.hub.nodes["node-1"] = {"name": "那台电脑", "key": key}
        node = peers.Peers(fake_pf())
        node.me = {"id": "node-1", "name": "那台电脑"}
        node.hub = {"url": f"http://127.0.0.1:{self.srv.server_address[1]}", "key": key, "hub_id": self.hub.me["id"], "hub_name": "总控"}
        self.addCleanup(lambda: [c.close() for c, _ in node.pool])
        _, _, data = node._hub_request("/peer/poll", json.dumps({"name": "那台电脑"}).encode(), {}, 10)
        msg = json.loads(data)
        self.assertEqual([p["id"] for p in msg["phones"]], [self.phone.id])
        self.assertEqual([m["id"] for m in msg["machines"]], ["node-1"])
        node.phones_from_hub = msg["phones"]
        self.assertTrue(node.is_phone(self.phone.id))
        self.assertEqual(node.phones()[0]["name"], "Redmi K70")

    def test_id_taken_by_a_computer(self):
        self.hub.nodes["m1"] = {"name": "电脑", "key": "x"}
        with patch.object(peers.Peers, "serve", lambda self: None):
            code = self.hub.new_code()["code"]
        with self.assertRaises(PermissionError):
            self.hub.pair({"code": code, "id": "m1", "kind": "phone"})


class PhoneToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = patch.object(registry, "HOME", self.tmp.name)
        p.start()
        self.addCleanup(p.stop)

    def test_find(self):
        none = types.SimpleNamespace(phones=lambda: [])
        self.assertIn("手机接入", phone.find(none, "")[1])
        one = types.SimpleNamespace(phones=lambda: [{"id": "p1", "name": "Redmi K70"}])
        self.assertEqual(phone.find(one, "")[0]["id"], "p1")
        two = types.SimpleNamespace(phones=lambda: [{"id": "p1", "name": "Redmi K70"}, {"id": "p2", "name": "小米 14"}])
        self.assertIsNone(phone.find(two, "")[0])
        self.assertEqual(phone.find(two, "14")[0]["id"], "p2")
        self.assertIn("Redmi K70", phone.find(two, "iPhone")[1])

    def test_body(self):
        with self.assertRaises(phone.Problem):
            phone.body({"action": "rm"})
        self.assertEqual(phone.body({"action": "tap", "i": 3, "phone": "Redmi", "text": ""}), {"action": "tap", "i": 3})
        f = os.path.join(self.tmp.name, "a.apk")
        with open(f, "wb") as fh:
            fh.write(b"PK apk")
        b = phone.body({"action": "install", "apk": f})
        self.assertEqual((b["name"], base64.b64decode(b["data"])), ("a.apk", b"PK apk"))
        b = phone.body({"action": "push", "upload": [f], "to": "Download"})
        self.assertEqual((b["files"][0]["name"], b["to"]), ("a.apk", "Download"))
        with self.assertRaises(phone.Problem):
            phone.body({"action": "install", "apk": f + ".nope"})
        with self.assertRaises(phone.Problem):
            phone.body({"action": "push"})

    def test_report_look(self):
        img = base64.b64encode(b"\xff\xd8jpeg").decode()
        text = phone.report("Redmi K70", "look", {"app": "com.tencent.mm", "label": "微信", "w": 720, "h": 1600, "image": img,
                                                  "elements": [{"i": 0, "text": "发现", "cls": "android.widget.TextView",
                                                                "bounds": [10, 20, 110, 80], "click": True},
                                                               {"i": 1, "desc": "搜索", "edit": True}]})
        self.assertIn("微信（com.tencent.mm）", text)
        self.assertIn("[0] 发现 (TextView) @10,20-110,80 可点", text)
        self.assertIn("[1] 搜索 可输入", text)
        shot = [w for w in text.split() if w.endswith(".jpg，720×1600")][0].split("：")[-1].split("，")[0]
        self.assertEqual(_read(shot), b"\xff\xd8jpeg")
        self.assertIn("锁屏", phone.report("R", "look", {"locked": True}))

    def test_report_pull_and_other(self):
        text = phone.report("R", "pull", {"files": [{"path": "/sdcard/a.txt", "name": "a.txt", "data": base64.b64encode(b"hi").decode()},
                                                    {"path": "/sdcard/b", "error": "没有这个文件"}]})
        local = text.split("→ ")[1].split("\n")[0]
        self.assertEqual(_read(local), b"hi")
        self.assertIn("没有这个文件", text)
        with patch.object(phone, "TEXT_LIMIT", 50):
            self.assertIn("还有", phone.report("R", "apps", {"apps": [{"name": "x" * 100}]}))


if __name__ == "__main__":
    unittest.main()
