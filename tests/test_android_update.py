"""安卓客户端的新版本（#1090）：总控和平台都能查最新版本、下载安装包；要登录，不转给电脑。"""
import hashlib
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from ccim import appupdate, hubserver, registry
from tests.contract_env import PlatformCase


def publish(code, data=b"apk-bytes" * 100, notes="修了一些问题"):
    d = appupdate.folder()
    os.makedirs(d, exist_ok=True)
    name = f"ccim-{code}.apk"
    with open(os.path.join(d, name), "wb") as f:
        f.write(data)
    with open(os.path.join(d, "latest.json"), "w", encoding="utf-8") as f:
        json.dump({"versionCode": code, "versionName": f"0.{code}", "notes": notes, "file": name,
                   "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}, f)
    return data


class LatestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = patch.object(registry, "HOME", self.tmp.name)
        p.start()
        self.addCleanup(p.stop)

    def test_nothing_published(self):
        self.assertEqual(appupdate.latest(), {"versionCode": 0})
        self.assertIsNone(appupdate.apk())

    def test_published(self):
        data = publish(7)
        d = appupdate.latest()
        self.assertEqual(d["versionCode"], 7)
        self.assertEqual(d["versionName"], "0.7")
        self.assertEqual(d["size"], len(data))
        self.assertEqual(d["sha256"], hashlib.sha256(data).hexdigest())
        self.assertNotIn("file", d)

    def test_missing_apk_counts_as_nothing(self):
        publish(3)
        os.remove(os.path.join(appupdate.folder(), "ccim-3.apk"))
        self.assertEqual(appupdate.latest(), {"versionCode": 0})

    def test_file_name_stays_in_folder(self):
        publish(4)
        outside = os.path.join(self.tmp.name, "x.apk")
        Path(outside).write_bytes(b"x")
        p = Path(appupdate.folder(), "latest.json")
        d = json.loads(p.read_text())
        d["file"] = "../x.apk"
        p.write_text(json.dumps(d))
        self.assertIsNone(appupdate.apk())

    def test_broken_json(self):
        os.makedirs(appupdate.folder())
        Path(appupdate.folder(), "latest.json").write_text("{")
        self.assertEqual(appupdate.latest(), {"versionCode": 0})


class HubTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for p in (patch.object(registry, "HOME", self.tmp.name),
                  patch.object(registry, "REG", os.path.join(self.tmp.name, "registry.json"))):
            p.start()
            self.addCleanup(p.stop)
        self.hub = hubserver.Hub("https://hub.example")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), hubserver._handler(self.hub))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.port = srv.server_address[1]
        t = self.hub.setup_token()                # 先有主人账号，登录才算数
        d = self.hub.setup_begin(t)
        self.hub.setup_finish(t, "owner-password", hubserver.totp_at(d["secret"], int(time.time()) // 30))
        self.tok = self.hub.new_session(hubserver.OWNER)

    def get(self, path, cookie=True, **extra):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"X-CCIM": "1", "Host": "127.0.0.1", **extra}
        if cookie:
            h["Cookie"] = f"ccim_hub={self.tok}"
        c.request("GET", path, headers=h)
        r = c.getresponse()
        out = r.status, dict(r.getheaders()), r.read()
        c.close()
        return out

    def test_needs_login(self):
        publish(2)
        self.assertEqual(self.get(appupdate.LATEST, cookie=False)[0], 401)
        self.assertEqual(self.get(appupdate.APK, cookie=False)[0], 401)

    def test_needs_header(self):
        publish(2)
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", appupdate.APK, headers={"Host": "127.0.0.1", "Cookie": f"ccim_hub={self.tok}"})
        self.assertEqual(c.getresponse().status, 403)
        c.close()

    def test_latest_and_download(self):
        st, _, body = self.get(appupdate.LATEST)
        self.assertEqual((st, json.loads(body)), (200, {"versionCode": 0}))
        self.assertEqual(self.get(appupdate.APK)[0], 404)
        data = publish(5)
        st, _, body = self.get(appupdate.LATEST)
        self.assertEqual(json.loads(body)["versionCode"], 5)
        st, h, body = self.get(appupdate.APK)
        self.assertEqual((st, body), (200, data))
        self.assertEqual(h["Content-Type"], "application/vnd.android.package-archive")
        st, h, body = self.get(appupdate.APK, Range="bytes=10-")     # 断点续传
        self.assertEqual((st, body), (206, data[10:]))

    def test_not_forwarded_to_machine(self):
        publish(6)
        with patch.object(self.hub.peers, "forward", side_effect=AssertionError("不该转给电脑")):
            st, _, body = self.get(appupdate.LATEST, **{"X-Machine": "m1"})
        self.assertEqual(json.loads(body)["versionCode"], 6)


class PlatformTests(PlatformCase):
    def test_latest_and_download(self):
        self.assertEqual(self.api("GET", appupdate.LATEST), (200, {"versionCode": 0}))
        data = publish(9)
        st, d = self.api("GET", appupdate.LATEST)
        self.assertEqual(d["versionCode"], 9)
        self.assertEqual(self.raw("GET", appupdate.APK), (200, data))

    def test_other_machine_header_still_local(self):
        publish(9)
        st, d = self.api("GET", appupdate.LATEST, **{"X-Machine": "another"})
        self.assertEqual(d["versionCode"], 9)

    def test_needs_header(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", appupdate.LATEST, headers={"Host": "127.0.0.1"})
        self.assertEqual(c.getresponse().status, 403)
        c.close()


if __name__ == "__main__":
    unittest.main()
