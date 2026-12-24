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
        d._refresh_soon = lambda seen_at: calls.append(1)
        d._queue_view = lambda: []
        d.overview()
        self.assertEqual(calls, [1])                      # 更新中 5 秒就重算
        d.cache["updating"], d.at = False, time.time() - 10
        d.overview()
        self.assertEqual(calls, [1])                      # 平时照旧缓存
        self.assertEqual(d.badge(), 1)

    def stale(self, build):
        d = devpanel.Dev.__new__(devpanel.Dev)
        d.cache, d.at, d.job, d.lock = {"version": 1, "at": 1}, time.time() - devpanel.REFRESH - 1, None, threading.Lock()
        d._queue_view, d._build, d.published = lambda: [], build, []
        d._publish = lambda: d.published.append(1)
        return d

    def settled(self, d):
        for _ in range(500):
            if not getattr(d, "_soon", False):
                return
            time.sleep(0.01)
        self.fail("后台那次没查完")

    def test_stale_served_while_refresh_runs(self):       # #916：过期了也不等，上一份先给出去
        started, release = threading.Event(), threading.Event()

        def build():
            started.set()
            if not release.wait(5):
                raise TimeoutError()
            return {"version": 2, "at": 2}

        d = self.stale(build)
        self.assertEqual(d.overview()["version"], 1)      # 没等 build
        self.assertTrue(started.wait(5))
        self.assertEqual(d.overview()["version"], 1)      # 还在查：照旧给上一份，不再起一次
        release.set()
        self.settled(d)
        self.assertEqual(d.overview()["version"], 2)
        self.assertEqual(d.published, [1])                # 内容变了：通知页面重新取

    def test_unchanged_refresh_does_not_publish(self):
        builds = []
        d = self.stale(lambda: builds.append(1) or {"version": 1, "at": time.time()})
        d.overview()
        self.settled(d)
        self.assertEqual((builds, d.published), ([1], []))   # 只是查的时间变了：不通知
        d.overview()
        self.settled(d)
        self.assertEqual(builds, [1])                     # 刚查过：不再查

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
