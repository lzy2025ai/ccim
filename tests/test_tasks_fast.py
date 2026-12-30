"""给应用的任务接口 /api/tasks 变快（#1037）：结果和以前每个对话都取整行时一样；同时到的只算一次，有改动才重算，
在干活的那几行每次现取。平台是真的（临时主目录），不跑对话。"""
import json
import os
import threading
import time
from unittest import mock

from ccim import board
from tests.contract_env import PlatformCase


def old_tasks(pf, keep=None, limit=20):
    """#1037 之前的写法：每个算进来的对话都取整行再排。拿来对结果。"""
    busy, waiting = [], []
    settings = pf.ViewSettings()
    for cid, m in pf.chats().items():
        if not board._counted(cid, m, keep) or m.get("archived") or m.get("bg_task") or m.get("helper"):
            continue
        s = board.summary(pf.channel.logs, cid)
        if board.board_kind(pf.channel.logs, cid, m, s) != "top":
            continue
        if m.get("busy"):
            busy.append(pf.chat_view(cid, m=m, summ=s, settings=settings))
        elif board.answered(m, s):
            waiting.append(pf.chat_view(cid, m=m, summ=s, settings=settings))
    recent = lambda r: r.get("last_active") or ""
    busy.sort(key=recent, reverse=True)
    waiting.sort(key=recent, reverse=True)
    waiting.sort(key=lambda r: 0 if r.get("attention") == "ask" else 1 if r.get("attention") else 2)
    return {"busy": busy, "waiting": waiting[:max(0, limit)], "waiting_total": len(waiting),
            "ask_total": sum(1 for r in waiting if r.get("attention") == "ask"),
            "fresh_total": sum(1 for r in waiting if r.get("attention"))}


class TasksFastTests(PlatformCase):
    def setUp(self):
        super().setUp()
        dev, writer = self.agent("开发"), self.agent("写作")
        self.writer = writer
        now = time.time()
        stamp = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))
        chats, logs = {}, {}

        def add(cid, minutes_ago, rows=(), **m):
            t = now - minutes_ago * 60
            chats[cid] = {"agent": dev, "title": cid, "created": stamp(t - 600), "last_active": stamp(t), **m}
            logs[cid] = [dict(r, at=r.get("at") or t) for r in rows]

        asked = [{"type": "user", "text": "问"}, {"type": "answer", "text": "答", "state": "done"}]
        for i in range(30):                                           # 一批普通的：一半看过
            add(f"w-a{i:02d}", i * 7 + 1, asked, **({"seen_at": now} if i % 2 else {}))
        add("w-ask", 300, asked + [{"type": "card", "id": "c1", "text": "要批准", "buttons": [{"text": "好", "value": "y"}]}])
        add("w-err", 200, [{"type": "user", "text": "问"}, {"type": "answer", "text": "出错", "state": "error"}])
        add("w-dismissed", 3, asked, dismissed_at=now)
        add("w-busy1", 2, asked, busy=True)
        add("w-busy2", 9, asked, busy=True)
        add("w-temp", 4, asked, agent=None, temp={"base": "claude"})
        add("w-noans", 1, [{"type": "user", "text": "还没答"}])
        add("w-arch", 1, asked, archived=True, archived_at=now)
        add("w-bg", 1, asked, bg_task=True)
        add("w-helper", 1, asked, helper="desk")
        add("w-side", 1, asked, side_of="w-a00")
        add("w-sched", 1, [{"type": "user", "text": "定时", "sched": True}, {"type": "answer", "text": "答", "state": "done"}])
        add("w-guest", 5, asked, account="g1")
        add("w-guest2", 6, asked, account="g1", seen_at=now)
        # 群里还有成员在等额度、它的回答之后才停下：群聊不再列成新回答（attention 来自 _board_marks，不是摘要本身）
        add("w-g", 8, asked, members=[writer])
        add("m-w-g-" + writer, 8, [], agent=writer, mention_of="w-g", limit={"at": now + 5, "until": now + 3600})
        self.pf.store.write(chats)
        for cid, rows in logs.items():
            with open(self.pf.channel.logs._f(cid), "w", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
        self.keep = lambda acct: (lambda cid: self.P.share.owner_map(self.pf).get(cid) == acct)

    def same(self, acct, limit):
        from ccim import registry
        with registry.snapshot():
            want = old_tasks(self.pf, self.keep(acct), limit)
        self.pf.shared.changed()
        got = self.P.tasks_response(self.pf, acct, limit)
        self.assertEqual(json.dumps(got, sort_keys=True, ensure_ascii=False), json.dumps(want, sort_keys=True, ensure_ascii=False),
                         (acct, limit))
        return got

    def test_same_as_before(self):
        for limit in (0, 1, 3, 20, 200):
            got = self.same(None, limit)
        ids = [r["id"] for r in got["waiting"]]
        self.assertEqual(ids[0], "w-ask")
        self.assertEqual([r["id"] for r in got["busy"]], ["w-busy1", "w-busy2"])
        self.assertIn("w-g", ids)
        self.assertIsNone(next(r for r in got["waiting"] if r["id"] == "w-g")["attention"])
        for gone in ("w-noans", "w-arch", "w-bg", "w-helper", "w-side", "w-sched", "w-guest", "m-w-g-" + self.writer):
            self.assertNotIn(gone, ids)
        self.assertEqual(got["ask_total"], 1)
        mine = self.same("g1", 20)                                    # 访客只看到自己的
        self.assertEqual([r["id"] for r in mine["waiting"]], ["w-guest", "w-guest2"])

    def test_shared_and_fresh_busy(self):
        calls, real = [], board.task_pick

        def slow(*a, **kw):
            calls.append(1)
            time.sleep(0.3)
            return real(*a, **kw)
        with mock.patch.object(board, "task_pick", slow):
            self.pf.shared.changed()
            out = []
            th = [threading.Thread(target=lambda: out.append(self.P.tasks_response(self.pf, None, 20))) for _ in range(6)]
            for x in th:
                x.start()
            for x in th:
                x.join()
            self.assertEqual(len(calls), 1)                           # 同时到的只算一次
            self.assertEqual(len({json.dumps(o, sort_keys=True) for o in out}), 1)
            self.P.tasks_response(self.pf, None, 20)
            self.assertEqual(len(calls), 1)                           # 没改动：接着用
            # 进度推送不作废，但在干活的那一行现取：正在做哪一步是新的
            self.pf.channel.progress_of["w-busy1"] = {"steps": ["运行：make test"]}
            self.pf.shared.changed({"type": "progress", "state": "working", "chat": "w-busy1"})
            got = self.P.tasks_response(self.pf, None, 20)
            self.assertEqual(len(calls), 1)
            self.assertEqual(got["busy"][0]["doing"], "运行：make test")
            self.assertIsNone(out[0]["busy"][0]["doing"])             # 共用的那份没被改
            self.P.tasks_response(self.pf, "g1", 20)                  # 按账号分开
            self.P.tasks_response(self.pf, None, 5)
            self.assertEqual(len(calls), 3)
            self.pf.shared.changed({"type": "idle", "chat": "w-busy1"})   # 有改动：重算
            self.P.tasks_response(self.pf, None, 20)
            self.assertEqual(len(calls), 4)

    def test_finished_busy_row_dropped(self):
        """算好以后那个对话做完了（推送还没到）：不再当在干活的给出去。"""
        self.P.tasks_response(self.pf, None, 20)
        chats = self.pf.chats()
        chats["w-busy2"]["busy"] = False
        with mock.patch.object(self.pf.shared, "changed", lambda ev=None: None):
            self.pf.store.write(chats)
        self.assertEqual([r["id"] for r in self.P.tasks_response(self.pf, None, 20)["busy"]], ["w-busy1"])


if __name__ == "__main__":
    import unittest
    unittest.main()
