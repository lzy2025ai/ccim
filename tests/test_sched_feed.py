"""动态（#520）：定时任务结果排成信息流。不出声、出错的不算动态；每隔几分钟跑的一天合成一条；
配图、追问只取那次结果的；最近一次出错的任务单独列出来。"""
import time
import unittest
from unittest.mock import patch

from ccim import board
from ccim.schedules import Schedules, feed_hidden, split_quote


def make(logs, data, chats):
    class L:
        def read(self, k):
            return logs.get(k, [])

    class Ch:
        pass

    class PF:
        channel = Ch()

        def chats(self):
            return chats

    PF.channel.logs = L()
    sc = Schedules.__new__(Schedules)
    sc.pf = PF()
    sc.all = lambda: data
    return sc


class FeedTests(unittest.TestCase):
    def test_feed(self):
        now = time.time()
        logs = {
            "schedule-a": [
                {"type": "run", "id": "a:0", "state": "done", "at": now - 90000, "done_at": now - 89990, "text": "昨天的", "chat": "s-a-x"},
                {"type": "run", "id": "a:1", "state": "done", "at": now - 100, "done_at": now - 90, "text": "结论\n- 详情", "chat": "s-a-x"}],
            "schedule-b": [
                {"type": "run", "id": "b:1", "state": "done", "at": now - 500, "done_at": now - 499, "text": "x1", "chat": "c1"},
                {"type": "run", "id": "b:2", "state": "done", "at": now - 300, "done_at": now - 299, "text": "x2", "chat": "c1"},
                {"type": "run", "id": "b:3", "state": "quiet", "at": now - 200, "done_at": now - 199, "text": ""},
                {"type": "run", "id": "b:4", "state": "error", "at": now - 50, "done_at": now - 49, "text": "boom"}],
            "s-a-x": [
                {"type": "user", "sched": "t", "at": now - 90000}, {"type": "answer", "text": "昨天的", "at": now - 89991},
                {"type": "user", "sched": "t", "at": now - 100},
                {"type": "file", "name": "p.png", "path": "/tmp/p.png", "at": now - 95},
                {"type": "answer", "text": "结论", "at": now - 91},
                {"type": "user", "text": "只有天猫？", "at": now - 50}, {"type": "answer", "text": "是", "at": now - 40}],
            "c1": [
                {"type": "answer", "text": "x2", "at": now - 300},
                {"type": "user", "text": "无关", "at": now - 280}, {"type": "answer", "text": "无关答", "at": now - 270},
                {"type": "user", "text": "追问", "feed_run": "b:2", "at": now - 260}, {"type": "answer", "text": "答", "at": now - 250}],
        }
        data = {"a": {"name": "竞品", "freq": "daily", "target": {"kind": "agent", "id": "x"}, "seen_at": now - 1000},
                "b": {"name": "巡检", "freq": "every", "target": {"kind": "chat", "id": "c1"}, "seen_at": now - 400}}
        sc = make(logs, data, {"s-a-x": {"agent": "x"}, "c1": {"agent": "y"}})
        sc._log = lambda sid: f"schedule-{sid}"
        with patch.object(sc.pf.channel.logs, "read", wraps=sc.pf.channel.logs.read) as read:
            r = sc.feed(["a", "b"])
            self.assertEqual([c.args[0] for c in read.call_args_list].count("s-a-x"), 1)
        self.assertEqual([p["rid"] for p in r["posts"]], ["a:1", "b:2"])   # 每个任务只留最新一条（#1032），b 一天合成一条
        self.assertTrue(all(p["latest"] for p in r["posts"]))
        r = sc.feed(["a", "b"], None, "a")                                   # 一个任务的全部历史
        self.assertEqual([p["rid"] for p in r["posts"]], ["a:1", "a:0"])
        self.assertEqual(r["failing"], [])
        ps = {p["rid"]: p for p in r["posts"]}
        r = sc.feed(["a", "b"])
        ps.update({p["rid"]: p for p in r["posts"]})
        self.assertEqual(ps["b:2"]["count"], 2)
        self.assertTrue(ps["a:1"]["new"])
        self.assertFalse(ps["a:0"]["new"])
        self.assertEqual(ps["a:1"]["images"], [{"path": "/tmp/p.png", "name": "p.png"}])
        self.assertEqual([x["text"] for x in ps["a:1"]["replies"]], ["只有天猫？", "是"])
        self.assertEqual(ps["a:0"]["images"], [])
        self.assertEqual(ps["a:0"]["replies"], [])     # 下一次运行之后的追问不算前一次的
        self.assertEqual([x["text"] for x in ps["b:2"]["replies"]], ["追问", "答"])   # 别的对话里只算在动态里追问的
        self.assertEqual(ps["b:2"]["agent"], "y")
        self.assertEqual([f["id"] for f in r["failing"]], ["b"])
        # 只看一个 Agent（#589）：按发帖人筛，没跑成的提醒也只留它的
        logs["s-a-x"].append({"type": "user", "text": "新问题", "at": now - 10})
        r = sc.feed(["a", "b"], "x")
        self.assertEqual(r["posts"][0]["replies"][-1]["text"], "新问题")
        self.assertEqual([p["rid"] for p in r["posts"]], ["a:1"])
        self.assertEqual(r["failing"], [])
        self.assertEqual([p["rid"] for p in sc.feed(["a", "b"], "y")["posts"]], ["b:2"])
        self.assertEqual(sc.feed(["b"], None, "a")["posts"], [])            # 不是自己的任务看不到
        # 待办右边打开那次结果的对话（#606）：带回那一轮回答的时间，网页滚到那
        sc.pf.store = type("St", (), {"write": lambda self, c: None})()
        got = sc.bring("a", "a:1")
        self.assertEqual((got["chat"], got["at"]), ("s-a-x", now - 91))
        self.assertEqual(sc.bring("a", "a:0")["at"], now - 89991)


    def test_hide_and_at(self):
        """不显示的那条不出现；回复里 @ 的 Agent 的回答挂在这条下面"""
        now = time.time()
        logs = {"schedule-a": [
                    {"type": "run", "id": "a:1", "state": "done", "at": now - 300, "done_at": now - 290, "text": "一", "chat": "c1"},
                    {"type": "run", "id": "a:2", "state": "done", "at": now - 100, "done_at": now - 90, "text": "二", "chat": "c1"}],
                "c1": [{"type": "answer", "text": "一", "at": now - 291},
                       {"type": "answer", "text": "二", "at": now - 91},
                       {"type": "user", "id": "u1", "text": "问问", "feed_run": "a:2", "to": ["y"], "at": now - 50},
                       {"type": "mention", "id": "u1:y", "msg": "u1", "agent": "y", "state": "done", "text": "我来答", "at": now - 40}]}
        data = {"a": {"name": "t", "freq": "daily", "target": {"kind": "chat", "id": "c1"}, "seen_at": 0, "hidden": ["a:1"]}}
        sc = make(logs, data, {"c1": {"agent": "x"}})
        sc._log = lambda sid: f"schedule-{sid}"
        r = sc.feed(["a"])
        self.assertEqual([p["rid"] for p in r["posts"]], ["a:2"])
        reps = r["posts"][0]["replies"]
        self.assertEqual(reps[0]["at_agents"], ["y"])
        self.assertEqual((reps[1]["agent"], reps[1]["text"]), ("y", "我来答"))
        # 任务的历史里藏起来的也在，带 hidden，能恢复（#1032）
        ps = sc.feed(["a"], None, "a")["posts"]
        self.assertEqual([(p["rid"], bool(p.get("hidden"))) for p in ps], [("a:2", False), ("a:1", True)])
        # 最新那条藏起来：前一条顶上来
        data["a"]["hidden"] = ["a:2"]
        self.assertEqual([p["rid"] for p in sc.feed(["a"])["posts"]], ["a:1"])

    def test_fail_reminder(self):
        """停用的任务不提醒；关掉后不再出现，又出错才再提醒；只是看过的还在（#689）"""
        now = time.time()
        runs = [{"type": "run", "id": "a:1", "state": "error", "at": now - 100, "done_at": now - 90, "text": "boom"}]
        s = {"name": "t", "freq": "daily", "on": True, "target": {"kind": "chat", "id": "c1"}, "seen_at": 0}
        sc = make({"schedule-a": runs}, {"a": s}, {})
        sc._log = lambda sid: f"schedule-{sid}"
        sc._write, sc._emit = lambda d: None, lambda sid: None

        def state():
            return len(sc.feed(["a"])["failing"]), sc._unseen(s, runs, {})[0]
        self.assertEqual(state(), (1, 1))
        s["on"] = False
        self.assertEqual(state(), (0, 0))
        s["freq"] = "once"                    # 只跑一次的跑完就是停用的，没跑成要提醒
        self.assertEqual(state(), (1, 1))
        s.update(freq="daily", on=True)
        at = sc.feed(["a"])["failing"][0]["at"]
        sc.seen_upto([{"id": "a", "at": at}], ["a"])
        self.assertEqual(state(), (1, 0))
        sc.seen_upto([{"id": "a", "at": at, "fail": True}], [])   # 不是自己的任务关不掉
        self.assertEqual(state(), (1, 0))
        sc.seen_upto([{"id": "a", "at": at, "fail": True}], ["a"])
        self.assertEqual(state(), (0, 0))
        runs.append(dict(runs[0], id="a:2", at=now - 20, done_at=now - 10))
        self.assertEqual(state(), (1, 1))

    def test_latest_and_stars(self):
        """每个任务只留最新一条；更早的收藏的还在（给「收藏」），没看过的算在最新这条上"""
        now = time.time()
        logs = {"schedule-a": [
            {"type": "run", "id": f"a:{i}", "state": "done", "at": now - 90000 * (3 - i), "done_at": now - 90000 * (3 - i) + 5, "text": f"第{i}次", "chat": "c1"}
            for i in range(3)], "c1": []}
        data = {"a": {"name": "t", "freq": "daily", "target": {"kind": "chat", "id": "c1"}, "seen_at": now - 200000, "stars": ["a:0"]}}
        sc = make(logs, data, {"c1": {"agent": "x"}})
        sc._log = lambda sid: f"schedule-{sid}"
        ps = sc.feed(["a"])["posts"]
        self.assertEqual([(p["rid"], bool(p.get("latest")), p["star"]) for p in ps], [("a:2", True, False), ("a:0", False, True)])
        self.assertTrue(ps[0]["new"])
        self.assertEqual(len(sc.feed(["a"], None, "a")["posts"]), 3)

    def test_hidden(self):
        """动态里回复的那几轮对话里不显示，带进对话的照常；等批准的卡片总显示"""
        rows = [{"type": "user", "text": "a"}, {"type": "answer", "text": "A"},
                {"type": "user", "text": "q1", "feed_run": "r1"}, {"type": "answer", "text": "x1"},
                {"type": "card", "buttons": [1]}, {"type": "note", "text": "n"},
                {"type": "user", "text": "q2", "feed_run": "r2"}, {"type": "answer", "text": "x2"},
                {"type": "user", "text": "b"}, {"type": "answer", "text": "B"}]
        self.assertEqual([r["text"] for r in feed_hidden(rows, []) if "text" in r], ["a", "A", "b", "B"])
        self.assertEqual([r["type"] for r in feed_hidden(rows, [])].count("card"), 1)
        self.assertEqual([r["text"] for r in feed_hidden(rows, ["r2"]) if "text" in r], ["a", "A", "q2", "x2", "b", "B"])

    def test_quote(self):
        self.assertEqual(split_quote("> 上一条\n> 第二行\n\n我的话"), ("> 上一条\n> 第二行", "我的话"))
        self.assertEqual(split_quote("没有引用"), ("", "没有引用"))

    def test_board(self):
        """动态里回复的那一轮回答不算要你看的，你在对话里说话后照常"""
        s = {"answer_at": 10, "feed_last": True}
        self.assertIsNone(board.attention({"seen_at": 0}, s))
        self.assertFalse(board.unread({"seen_at": 0}, s))
        self.assertEqual(board.attention({"seen_at": 0}, {"answer_at": 10, "pending": True, "feed_last": True}), "ask")
        self.assertEqual(board.attention({"seen_at": 0}, {"answer_at": 10}), "done")


if __name__ == "__main__":
    unittest.main()
