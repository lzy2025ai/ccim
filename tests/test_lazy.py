"""很少变的东西先用上次的、后台重算（#805）：整体状态里的版本信息和底座状态。"""
import asyncio
import http.client
import json
import os
import queue
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from ccim import registry
from ccim.lazy import Lazy


def settle(lazy, timeout=2):
    end = time.monotonic() + timeout
    while lazy.busy and time.monotonic() < end:
        time.sleep(0.005)


class LazyTests(unittest.TestCase):
    def setUp(self):
        p = patch.object(Lazy, "DELAY", 0)
        p.start()
        self.addCleanup(p.stop)
        self.calls, self.value, self.changes = [], 1, []
        self.lazy = Lazy(self.compute, 10, changed=lambda: self.changes.append(self.lazy.val))

    def compute(self):
        self.calls.append(threading.get_ident())
        return self.value

    def test_stale_value_first_then_background(self):
        me, lazy = threading.get_ident(), self.lazy
        self.assertEqual(lazy.get(wait=False), 1)                      # 第一次：当场算
        self.assertEqual(lazy.get(wait=False), 1)
        self.assertEqual(self.calls, [me])
        lazy.at -= 11
        self.value = 2
        self.assertEqual(lazy.get(wait=False), 1)                      # 过期了：先给上次的
        settle(lazy)
        self.assertEqual(len(self.calls), 2)
        self.assertNotEqual(self.calls[1], me)                         # 后台算的
        self.assertEqual(self.changes, [2])                            # 和上次不一样：通知一次
        self.assertEqual(lazy.get(wait=False), 2)
        lazy.at -= 11
        self.assertEqual(lazy.get(wait=False), 2)
        settle(lazy)
        self.assertEqual((len(self.calls), self.changes), (3, [2]))    # 没变：不通知

    def test_only_one_background_run(self):
        gate, lazy = threading.Event(), self.lazy
        lazy.get()
        lazy.at -= 11
        real = lazy.fn
        lazy.fn = lambda: (gate.wait(2), real())[1]
        for _ in range(5):
            lazy.get(wait=False)
        gate.set()
        settle(lazy)
        self.assertEqual(len(self.calls), 2)

    def test_wait_and_expire_compute_now(self):
        me, lazy = threading.get_ident(), self.lazy
        lazy.get()
        lazy.at -= 11
        self.value = 5
        self.assertEqual(lazy.get(), 5)                                # 不传 wait=False：过期就当场算
        self.value = 6
        lazy.expire()                                                  # 做了会改它的操作：不给旧的
        self.assertEqual(lazy.get(wait=False), 6)
        self.assertEqual(self.calls, [me, me, me])
        self.assertEqual(self.changes, [])                             # 当场算的不用通知：这次请求已经拿到新的

    def test_background_error_keeps_last(self):
        lazy = self.lazy
        lazy.get()
        lazy.at -= 11
        lazy.fn = lambda: 1 / 0
        with self.assertLogs("ccim.lazy", "WARNING"):
            self.assertEqual(lazy.get(wait=False), 1)
            settle(lazy)
        self.assertEqual((lazy.val, lazy.busy, self.changes), (1, False, []))


class DescribeTests(unittest.TestCase):
    def test_display_does_not_wait_for_git(self):
        from ccim import runtime
        asked, changed = [], []
        with patch.object(Lazy, "DELAY", 0), patch.dict(runtime._described, clear=True), \
                patch.object(runtime, "_describe", lambda python: (asked.append(python), f"开发版 {len(asked)}")[1]), \
                patch.object(runtime, "describe_changed", lambda: changed.append(1)):
            self.assertEqual(runtime.describe(""), "")
            self.assertEqual(runtime.describe("/py", lazy=True), "开发版 1")      # 第一次：当场问
            runtime._described["/py"].at -= 11
            self.assertEqual(runtime.describe("/py", lazy=True), "开发版 1")      # 显示用：过期了先用上次的
            settle(runtime._described["/py"])
            self.assertEqual((len(asked), changed), (2, [1]))
            runtime._described["/py"].at -= 11
            self.assertEqual(runtime.describe("/py"), "开发版 3")                 # ccim show、重启后的回报：当场问准


class StateTests(unittest.TestCase):
    """整体状态里：底座状态过期后不等，后台查完有变化推一条；装底座这类操作之后当场重查。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = os.path.realpath(self.tmp.name)
        for p in (patch.object(registry, "HOME", os.path.join(home, ".ccim")),
                  patch.object(registry, "REG", os.path.join(home, ".ccim", "registry.json")),
                  patch.dict(os.environ, {"HOME": home}), patch.object(Lazy, "DELAY", 0)):
            p.start()
            self.addCleanup(p.stop)
        from ccim import platform
        from ccim.peers import Peers
        self.P = platform
        h = os.path.join(home, ".ccim", "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18975}
        pf = self.pf = platform.Platform(h, entry)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        pf.loop = asyncio.new_event_loop()
        threading.Thread(target=pf.loop.run_forever, daemon=True).start()
        self.addCleanup(pf.loop.call_soon_threadsafe, pf.loop.stop)
        pf.peers = Peers(pf)
        pf.external_chats = lambda *a, **k: []
        self.bases = {"claude": {"installed": True, "ready": True, "need": None}}
        self.asked = 0

        def view():
            self.asked += 1
            return False, {"ready": False, "key": False}, None, dict(self.bases), "mac"
        pf.sysview.fn = view

    def test_state_does_not_wait_for_bases(self):
        pf, q = self.pf, self.pf.channel.events.subscribe()
        self.assertEqual(self.P.state(pf)["bases"], self.bases)
        self.assertEqual(self.asked, 1)
        self.bases["codex"] = {"installed": True, "ready": True, "need": None}
        pf.sysview.at -= 11
        self.assertNotIn("codex", self.P.state(pf)["bases"])             # 过期了：这一次还是上次的
        settle(pf.sysview)
        self.assertEqual(q.get(timeout=2), {"type": "sys", "chat": None})   # 查出来不一样：推一条，网页会重取
        self.assertIn("codex", self.P.state(pf)["bases"])
        self.assertEqual(self.asked, 2)

    def test_non_chat_post_rechecks_now(self):
        pf = self.pf
        server = pf.serve()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]

        def post(path, body):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
            c.request("POST", path, body=json.dumps(body).encode(),
                      headers={"X-CCIM": "1", "Host": f"127.0.0.1:{port}", "Content-Type": "application/json", "X-From-Peer": "1"})
            r = c.getresponse()
            r.read()
            c.close()
        self.P.state(pf)
        post("/api/chat/seen", {"id": "nope"})                           # 对话里的操作不碰底座
        self.assertFalse(pf.sysview.expired)
        self.bases["codex"] = {"installed": True, "ready": True, "need": None}
        post("/api/side_tabs", {"value": 3})                             # 设置类的操作之后
        for _ in range(100):                                             # 响应发出去之后才标
            if pf.sysview.expired:
                break
            time.sleep(0.01)
        self.assertTrue(pf.sysview.expired)
        self.assertIn("codex", self.P.state(pf)["bases"])                # 下一次当场查到新的
        self.assertEqual(self.asked, 2)


if __name__ == "__main__":
    unittest.main()
