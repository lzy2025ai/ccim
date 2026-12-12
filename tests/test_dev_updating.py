"""开发页（#156 第三轮）：后台升级还没做完时，不说「有改动没用上」，做完很快重算。"""
import fcntl
from concurrent.futures import ThreadPoolExecutor
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from ccim import devpanel, runtime


class UpdatingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = patch.object(runtime, "_stable", lambda: self.tmp.name)
        p.start()
        self.addCleanup(p.stop)

    def test_promoting_follows_lock(self):
        self.assertFalse(runtime.promoting())
        with open(os.path.join(self.tmp.name, ".promote.lock"), "w") as f:   # promote-run 拿着锁
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertTrue(runtime.promoting())
        self.assertFalse(runtime.promoting())

    def test_badge_and_refresh_while_updating(self):
        d = devpanel.Dev.__new__(devpanel.Dev)
        d.cache, d.at, d.job = {"review": [], "merged": [{"commit": "x"}], "updating": True}, time.time() - 10, None
        self.assertEqual(d.badge(), 0)                    # 正在更新：不算「没用上」
        calls = []
        d.refresh = lambda **kwargs: calls.append(1)
        d.overview()
        self.assertEqual(calls, [1])                      # 更新中 5 秒就重算
        d.cache["updating"], d.at = False, time.time() - 10
        d.overview()
        self.assertEqual(calls, [1])                      # 平时照旧缓存
        self.assertEqual(d.badge(), 1)

    def test_overlapping_overviews_share_one_build(self):
        for fresh in (False, True):
            with self.subTest(fresh=fresh):
                d = devpanel.Dev.__new__(devpanel.Dev)
                d.cache, d.at, d.job, d.lock = None, 0, None, threading.Lock()
                d._queue_view = lambda: []
                builds = []

                def build():
                    builds.append(1)
                    return {"version": len(builds)}

                d._build = build
                # 三个请求都已决定刷新，再让它们依次进锁。
                ready, refresh = threading.Barrier(3, timeout=5), d.refresh

                def together(*args, **kwargs):
                    ready.wait()
                    return refresh(*args, **kwargs)

                with patch.object(d, "refresh", together), ThreadPoolExecutor(3) as pool:
                    results = list(pool.map(d.overview, [fresh] * 3))
                self.assertEqual([v["version"] for v in results], [1, 1, 1])
                self.assertEqual(d.overview(fresh=True)["version"], 2)
                d.refresh()  # 任务完成后的主动刷新不能跳过
                self.assertEqual(d.overview()["version"], 3)

    def test_fresh_after_change_during_background_refresh(self):
        d = devpanel.Dev.__new__(devpanel.Dev)
        d.cache, d.at, d.job, d.lock = None, 0, None, threading.Lock()
        d._queue_view = lambda: []
        captured, release = threading.Event(), threading.Event()
        version = 1

        def build():
            snapshot = version
            captured.set()
            if not release.wait(5):
                raise TimeoutError()
            return {"version": snapshot}

        d._build = build
        with ThreadPoolExecutor(1) as pool:
            background = pool.submit(d.refresh)
            self.assertTrue(captured.wait(5))
            version = 2
            # 强制刷新已到达，才让持锁的后台查询交回旧版本。
            refresh = d.refresh

            def finish_background(**kwargs):
                release.set()
                background.result(timeout=5)
                return refresh(**kwargs)

            with patch.object(d, "refresh", finish_background):
                self.assertEqual(d.overview(fresh=True)["version"], 2)
            self.assertEqual(d.overview()["version"], 2)


if __name__ == "__main__":
    unittest.main()
