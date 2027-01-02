"""平台正在退出的那一小会儿（#1151）：发消息、点停止都做不到，要如实说，不能答应了又没做。"""
import unittest

from tests.contract_env import PlatformCase


class QuittingTests(PlatformCase):
    def test_says_restarting(self):
        self.pf.quitting = True
        for path in ("/api/chat/send", "/api/chat/stop"):
            st, d = self.api("POST", path, {"id": "w-1", "text": "x"})
            self.assertEqual((st, d["error"]), (503, "ccim 正在重启，过几秒再试。"))


if __name__ == "__main__":
    unittest.main()
