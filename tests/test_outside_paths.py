"""回复里写到的工作目录外的绝对路径（#1084）：这台电脑的主人自己看时能点开（预览、下载、在访达中显示），只能看不能改；
相对路径照旧按工作目录找；访客、接入的应用照旧只认工作目录。临时目录里跑，不碰真实主目录。"""
import asyncio
import http.client
import json
import os
import tempfile
import threading
import unittest
from urllib.parse import quote
from unittest.mock import patch

from ccim import agents, registry, share, workspace


class OutsidePathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = self.home = os.path.realpath(self.tmp.name)
        for p in (patch.object(registry, "HOME", os.path.join(home, ".ccim")),
                  patch.object(registry, "REG", os.path.join(home, ".ccim", "registry.json")),
                  patch.object(workspace, "HOME", home),
                  patch.dict(os.environ, {"HOME": home})):
            p.start()
            self.addCleanup(p.stop)
        from ccim import platform
        from ccim.peers import Peers
        h = os.path.join(home, ".ccim", "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18961}
        pf = self.pf = platform.Platform(h, entry)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        pf.channel.events.tag = lambda ev: share.tag(pf, ev)
        pf.loop = asyncio.new_event_loop()
        threading.Thread(target=pf.loop.run_forever, daemon=True).start()
        self.addCleanup(pf.loop.call_soon_threadsafe, pf.loop.stop)
        pf.peers = Peers(pf)
        pf.external_chats = lambda *a, **k: []
        self.server = pf.serve()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]
        proj = os.path.join(home, "项目")
        os.makedirs(proj)
        self.agent = agents.create(name="助手", dir=proj)["id"]
        self.cid = pf.new_chat(agent=self.agent)
        out = os.path.join(home, "别处", "交付 包")
        os.makedirs(out)
        self.md = os.path.join(out, "说明.md")
        self.zip = os.path.join(out, "app.apk")
        self.other = os.path.join(out, "没写过.md")
        for p in (self.md, self.zip, self.other):
            with open(p, "w", encoding="utf-8") as f:
                f.write("# 你好\n")
        self.folder = out
        pf.channel.logs.append(self.cid, {"type": "answer", "text": f"安装包：`~/别处/交付 包/app.apk`，说明 `{self.md}`，文件夹 `{out}`"})

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        hs = {"X-CCIM": "1", "Host": f"127.0.0.1:{self.port}", "Content-Type": "application/json", **(headers or {})}
        c.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=hs)
        r = c.getresponse()
        out = r.status, r.read()
        c.close()
        return out

    def test_paths_mark_outside(self):
        ask = ["~/别处/交付 包/app.apk", self.md, self.folder, "/没有/这个.md", "说明.md"]
        st, body = self.req("POST", "/api/ws/paths", {"chat": self.cid, "paths": ask})
        got = json.loads(body)["paths"]
        self.assertEqual(st, 200)
        self.assertEqual(set(got), {ask[0], self.md, self.folder})            # 相对路径照旧按工作目录找，不存在的不认
        self.assertEqual(got[ask[0]], {"path": self.zip, "dir": False, "view": False, "out": True})
        self.assertTrue(got[self.md]["view"] and got[self.folder]["dir"])
        # 应用（本机凭据、经总控来的）照旧只认工作目录
        self.assertEqual(self.pf.ws_paths(self.cid, ask)["paths"], {})

    def test_preview_download_reveal_read_only(self):
        q = f"chat={self.cid}&path={quote(self.md)}"
        st, body = self.req("GET", f"/api/doc?{q}")
        d = json.loads(body)
        self.assertEqual(st, 200)
        self.assertFalse(d["editable"])                                     # 只能看
        self.assertEqual(self.req("GET", f"/api/file?chat={self.cid}&path={quote(self.zip)}")[0], 200)   # 写成 ~ 的也认
        self.assertEqual(self.req("GET", f"/api/file?chat={self.cid}&path={quote(self.other)}")[0], 404)  # 回答里没写过
        st, body = self.req("POST", "/api/doc/save", {"chat": self.cid, "path": self.md, "text": "改了", "mtime": d["mtime"]})
        self.assertNotEqual(st, 200)
        with open(self.md, encoding="utf-8") as f:
            self.assertEqual(f.read(), "# 你好\n")
        with patch("ccim.platform.subprocess.run") as run:
            self.assertEqual(self.req("POST", "/api/doc/reveal", {"chat": self.cid, "path": self.folder})[0], 200)
            self.assertEqual(run.call_args[0][0], ["open", "-R", self.folder])
            self.assertNotEqual(self.req("POST", "/api/doc/reveal", {"chat": self.cid, "path": self.other})[0], 200)

    def test_apps_and_guests_keep_workdir_only(self):
        q = f"chat={self.cid}&path={quote(self.md)}"
        with patch("ccim.appconn.by_key", return_value="obsidian"):
            self.assertEqual(self.req("GET", f"/api/file?{q}", headers={"X-CCIM-App": "k"})[0], 404)
            self.assertNotEqual(self.req("GET", f"/api/doc?{q}", headers={"X-CCIM-App": "k"})[0], 200)
        with patch.object(share, "chat_owner", return_value="guest"):
            self.assertFalse(self.pf.ws_outside(self.cid, self.md))
            self.assertEqual(self.pf.ws_paths(self.cid, [self.md], True)["paths"], {})
        self.assertTrue(self.pf.ws_outside(self.cid, self.md))
        for bad in ("x:feishu:1", "@fs", "没有这个对话"):
            self.assertFalse(self.pf.ws_outside(bad, self.md))
        self.assertFalse(self.pf.ws_outside(self.cid, self.md + "/../说明.md"))     # 只认写法规整的


if __name__ == "__main__":
    unittest.main()
