"""各台电脑问升级来源上的最新版本（#1001 第二轮）：网页要状态时后台去问，问到了下一次就带上，并通知网页重取。
以前后台那次把「一分钟内不重复问」的占位当成缓存直接返回，从没真正问过，从 GitHub 装的电脑一直显示「检查更新」。"""
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from ccim import upgrade

URL = "https://github.com/o/ccim"


class LatestTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.got = threading.Event()

        def get(url, **kw):
            self.calls.append(url)
            return SimpleNamespace(raise_for_status=lambda: None,
                                   json=lambda: {"sha": "e6cb911c7361", "commit": {"committer": {"date": "2026-12-28T16:59:22Z"}}})
        for p in (patch.dict(upgrade._latest, clear=True), patch.object(httpx, "get", get),
                  patch.object(upgrade._shown, "changed", lambda: self.got.set())):
            p.start()
            self.addCleanup(p.stop)

    def test_background_fetch_really_asks(self):
        self.assertIsNone(upgrade.latest(URL))          # 第一次不等网络
        self.assertTrue(self.got.wait(5), "后台问到了要通知网页")
        self.assertEqual(upgrade.latest(URL), {"commit": "e6cb911", "date": "2026-12-28T16:59:22Z"})
        self.assertEqual(len(self.calls), 1)            # 一小时内不再问

    def test_not_asked_twice_within_a_minute(self):
        gate = threading.Event()
        real = httpx.get

        def slow(url, **kw):
            gate.wait(5)
            return real(url, **kw)
        with patch.object(httpx, "get", slow):
            upgrade.latest(URL)
            upgrade.latest(URL)
            gate.set()
            self.assertTrue(self.got.wait(5))
        self.assertEqual(len(self.calls), 1)


if __name__ == "__main__":
    unittest.main()
