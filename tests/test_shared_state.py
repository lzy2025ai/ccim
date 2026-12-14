"""同时到的整体状态请求只算一次（#258）：共用、几秒内复用、有改动就作废。"""
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ccim import peers
from ccim.peers import Shared


class SharedTests(unittest.TestCase):
    def setUp(self):
        self.s = Shared()
        self.calls = 0

    def slow(self, secs=0.3):
        def fn():
            self.calls += 1
            n = self.calls
            time.sleep(secs)
            return {"n": n}
        return fn

    def test_concurrent_share_one(self):
        out = []
        ts = [threading.Thread(target=lambda: out.append(self.s.get("k", self.slow()))) for _ in range(10)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(self.calls, 1)
        self.assertEqual({o["n"] for o in out}, {1})

    def test_reuse_within_ttl_then_expire(self):
        self.s.get("k", self.slow(0))
        self.s.get("k", self.slow(0))
        self.assertEqual(self.calls, 1)
        with patch.object(peers.time, "time", return_value=time.time() + Shared.TTL + 1):
            self.s.get("k", self.slow(0))
        self.assertEqual(self.calls, 2)

    def test_keys_apart(self):
        self.s.get(("state", None), self.slow(0))
        self.s.get(("state", "guest"), self.slow(0))
        self.assertEqual(self.calls, 2)

    def test_change_invalidates(self):
        self.s.get("k", self.slow(0))
        self.s.changed()
        self.assertEqual(self.s.get("k", self.slow(0))["n"], 2)

    def test_heartbeats_and_metrics_do_not_expire_views(self):
        from ccim import hubserver, platform
        pf = SimpleNamespace(shared=self.s)
        for module in (platform, hubserver):
            h = module._handler(pf)
            req = h.__new__(h)
            req._post = lambda: None
            req._timed = lambda fn: fn()
            for path in ("/api/appconn/ping", "/api/perf?x=1"):
                req.path = path
                old = self.s.get("k", object)
                req.do_POST()
                self.assertIs(self.s.get("k", object), old)
            req.path = "/api/chat/seen"
            req.do_POST()
            self.assertIsNot(self.s.get("k", object), old)

    def test_forward_dirties_only_for_state_changes(self):
        p = peers.Peers.__new__(peers.Peers)
        p.me, p.dirty = {"id": "local"}, set()
        p.online = lambda mid: False
        for path in ("/api/appconn/ping?a=1", "/api/perf", "/api/state"):
            with self.assertRaises(peers.Offline):
                p.forward("remote", "GET" if path == "/api/state" else "POST", path)
            self.assertFalse(p.dirty)
        with self.assertRaises(peers.Offline):
            p.forward("remote", "POST", "/api/chat/send")
        self.assertEqual(p.dirty, {"remote"})

    def test_started_before_change_not_reused(self):
        first = []
        t = threading.Thread(target=lambda: first.append(self.s.get("k", self.slow(0.4))))
        t.start()
        time.sleep(0.1)
        self.s.changed()                      # 算到一半有了改动：之后来的不能用这份
        later = self.s.get("k", self.slow(0))
        t.join()
        self.assertEqual(first[0]["n"], 1)
        self.assertEqual(later["n"], 2)

    def test_after_change_wait_and_share_one(self):
        """#584：在算的那份过期了，之后陆续来的排在后面，合起来只再算一份，而且都是改动之后的。"""
        first, later = [], []
        t = threading.Thread(target=lambda: first.append(self.s.get("k", self.slow(0.4))))
        t.start()
        time.sleep(0.1)
        self.s.changed()
        ts = [threading.Thread(target=lambda: later.append(self.s.get("k", self.slow(0.2)))) for _ in range(8)]
        for x in ts:
            x.start()
            time.sleep(0.01)
        [x.join() for x in ts + [t]]
        self.assertEqual(self.calls, 2)
        self.assertEqual({o["n"] for o in later}, {2})

    def test_working_progress_does_not_invalidate(self):
        self.s.get("k", self.slow(0))
        self.s.changed({"type": "progress", "state": "working", "chat": "c"})
        self.s.get("k", self.slow(0))
        self.assertEqual(self.calls, 1)
        self.s.changed({"type": "progress", "state": "done", "chat": "c"})
        self.s.get("k", self.slow(0))
        self.assertEqual(self.calls, 2)

    def test_error_not_cached(self):
        def boom():
            self.calls += 1
            raise ValueError("x")
        with self.assertRaises(ValueError):
            self.s.get("k", boom)
        self.assertEqual(self.s.get("k", self.slow(0))["n"], 2)

    def test_events_hook(self):
        from ccim.platform import Events
        ev = Events()
        ev.on_publish.append(self.s.changed)
        self.s.get("k", self.slow(0))
        ev.publish({"type": "answer", "chat": "c"})
        self.s.get("k", self.slow(0))
        self.assertEqual(self.calls, 2)


if __name__ == "__main__":
    unittest.main()
