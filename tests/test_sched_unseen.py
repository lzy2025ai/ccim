"""定时任务跑出了没看的结果（#447）：看过定时任务或它发结果的对话就不算。
和动态同一套规则（#1146）：只算动态里看得到的——有正文的完成、没藏起来、在动态天数内；出错的只算顶上会提醒的最近那次。"""
import time
import unittest

from ccim.schedules import FEED_DAYS, Schedules

NOW = time.time()
T = NOW - 3600                                 # 一小时前，起点


def u(s, runs, chats=None):
    return Schedules._unseen(s, runs, chats or {}, NOW)


class UnseenTests(unittest.TestCase):
    def test_rules(self):
        done = [{"type": "run", "state": "done", "at": T + 100, "done_at": T + 120, "chat": "w-1"}]
        self.assertEqual(u({"seen_at": T + 50}, done)[0], 1)
        self.assertEqual(u({"seen_at": T + 130}, done)[0], 0)
        self.assertEqual(u({"seen_at": T + 50}, done, {"w-1": {"seen_at": T + 125}})[0], 0)
        self.assertEqual(u({"seen_at": T + 50}, [{"state": "quiet", "at": T + 200}])[0], 0)
        self.assertEqual(u({"seen_at": T + 50}, [{"state": "error", "at": T + 200}])[0], 1)
        self.assertEqual(u({"seen_at": T + 50}, [])[0], 0)
        # 正在跑的这次不算
        self.assertEqual(u({"seen_at": T + 50}, done + [{"state": "working", "at": T + 300}])[0], 1)

    def test_count(self):
        """几次没看就是几；之后不出声的那次不把前面的清掉；看过之后的才算"""
        runs = [{"state": "done", "at": T + 100}, {"state": "done", "at": T + 200}, {"state": "done", "at": T + 300}, {"state": "quiet", "at": T + 400}]
        self.assertEqual(u({"seen_at": T + 50}, runs), (3, T + 300))
        self.assertEqual(u({"seen_at": T + 150}, runs), (2, T + 300))
        self.assertEqual(u({"seen_at": T + 500}, runs), (0, 0))

    def test_only_what_feed_shows(self):
        """动态里看不到的不算，免得角标一直挂着（#1146）"""
        seen = {"seen_at": T}
        # 没有正文、只写了「没有新情况」的完成：不进动态
        self.assertEqual(u(seen, [{"state": "done", "at": T + 10, "blank": True}])[0], 0)
        # 「不显示这条」藏起来的
        self.assertEqual(u(dict(seen, hidden=["r1"]), [{"id": "r1", "state": "done", "at": T + 10}])[0], 0)
        # 超过动态天数的
        old = NOW - (FEED_DAYS + 1) * 86400
        self.assertEqual(u({"seen_at": 0}, [{"state": "done", "at": old}])[0], 0)
        # 出错：最近一次出错会在顶上提醒，算
        self.assertEqual(u(seen, [{"state": "done", "at": T + 10}, {"state": "error", "at": T + 20}]), (2, T + 20))
        # 出错之后又跑过（不管有没有新情况）：那次出错不再提醒，不算
        self.assertEqual(u(seen, [{"state": "error", "at": T + 10}, {"state": "quiet", "at": T + 20}])[0], 0)
        self.assertEqual(u(seen, [{"state": "error", "at": T + 10}, {"state": "done", "at": T + 20}]), (1, T + 20))
        # 预检出的错不算
        self.assertEqual(u(seen, [{"state": "error", "at": T + 10, "precheck": True}])[0], 0)


if __name__ == "__main__":
    unittest.main()
