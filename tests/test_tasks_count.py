"""给应用的 /api/tasks 和网页任务面板、角标数得一样（#1028）。"""
import types
import unittest
from unittest.mock import patch

from ccim import board


def _pf(views):
    """views：对话编号 → 一行（只放判断用得到的字段）。busy、limit、brief 这些在对话状态里，bg 在渠道里，其余是 _board_marks 给的。"""
    chats = lambda: {cid: {"title": cid, **v} for cid, v in views.items()}
    return types.SimpleNamespace(
        chats=chats, chats_view=chats,
        channel=types.SimpleNamespace(logs=None, bg_of={cid: v["bg"] for cid, v in views.items() if v.get("bg")}),
        ViewSettings=lambda: None, _board_marks=lambda cid, m, s: {k: views[cid].get(k) for k in MARKS if k in views[cid]},
        chat_view=lambda cid, m=None, summ=None, settings=None: {"id": cid, "last_active": "", **views[cid]})


MARKS = ("attention", "answered", "crew", "limited_crew", "sched_turn", "direct")


def _tasks(views, kinds=None):
    kinds = kinds or {}
    with patch.object(board, "summary", lambda logs, cid: {}), \
         patch.object(board, "board_kind", lambda logs, cid, m, s=None: kinds.get(cid, "top")):
        return board.tasks(_pf(views))


class TasksCount(unittest.TestCase):
    def test_busy_like_web(self):
        r = _tasks({
            "self": {"busy": True},
            "group": {"busy": False, "crew": [{"agent": "a", "doing": "运行：ls"}]},   # 群里只有 @ 的成员在跑
            "bg": {"bg": [{"id": "t1"}], "answered": True},                             # 答完了，后台任务还在跑
            "quota": {"limit": {"until": 1}},                                           # 等额度
            "crew_quota": {"limited_crew": [{"agent": "a"}]},
            "direct": {"busy": True},                                                   # 群成员子对话里直接聊的那一轮
            "hidden": {"busy": True},                                                   # 群里 @ 它的那一轮：算在群聊上
            "sched": {"busy": True, "sched_turn": True},                                # 定时任务发起的那一轮不算
            "asking": {"busy": True, "attention": "ask", "answered": True},             # 在跑但等你确认：算等你确认
        }, kinds={"direct": "direct", "hidden": None})
        self.assertEqual({x["id"] for x in r["busy"]}, {"self", "group", "bg", "quota", "crew_quota", "direct"})
        self.assertEqual([x["id"] for x in r["waiting"]], ["asking"])
        self.assertEqual((r["ask_total"], r["fresh_total"]), (1, 1))

    def test_waiting_like_web(self):
        r = _tasks({
            "fresh": {"attention": "done", "answered": True},
            "seen": {"answered": True},
            "err": {"attention": "err", "answered": False},
            "bg_err": {"attention": "err", "bg": [{"id": "t1"}]},                       # 出错停下：等你处理
            "sched": {"attention": "done", "answered": True, "sched_turn": True},       # 定时任务那一轮：不进
            "never": {"answered": False},
            "done": {"attention": "done", "answered": True, "archived": True},
        })
        self.assertEqual(r["busy"], [])
        self.assertEqual({x["id"] for x in r["waiting"]}, {"fresh", "seen", "err", "bg_err"})
        self.assertEqual((r["waiting_total"], r["fresh_total"], r["ask_total"]), (4, 3, 0))

    def test_direct_sub_seen(self):
        """群成员子对话里直接聊的那一轮：答完没看的算，看过就不再算（它没有「标为已完成」）。"""
        r = _tasks({"new": {"attention": "done", "brief": "x"}, "seen": {"brief": "x"}}, kinds={"new": "direct", "seen": "direct"})
        self.assertEqual([x["id"] for x in r["waiting"]], ["new"])


if __name__ == "__main__":
    unittest.main()
