"""上线确认卡片（#1073）：PR 描述的小节解析、认出开的是哪个 PR、等这一轮做完放卡片、状态、打回。不连 GitHub。"""
import json
import subprocess
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ccim import devpanel, platform, shipcard

BODY = """## 你要的
- [x] 开 PR 后出卡片
- [ ] 任务面板筛选

## 我替你拍板的
- 卡片等这一轮做完再放

## 超出需求的改动
无

## 验证
- 跑了 tests/test_ship_card.py

Closes #1073
"""


class ParseTests(unittest.TestCase):
    def test_sections(self):
        p = shipcard.parse(BODY)
        self.assertEqual(p["want"], "- [x] 开 PR 后出卡片\n- [ ] 任务面板筛选")
        self.assertEqual(p["decided"], "- 卡片等这一轮做完再放")
        self.assertEqual(p["verify"], "- 跑了 tests/test_ship_card.py")   # 收尾的 Closes 不算进去
        self.assertTrue(p["extra_none"])

    def test_extra(self):
        p = shipcard.parse("### 超出需求的改动：\n- 顺手加了打开工作区的入口\n")
        self.assertEqual(p["extra"], "- 顺手加了打开工作区的入口")
        self.assertFalse(p["extra_none"])
        for none in ("- 无", "没有。", "", "None"):
            self.assertTrue(shipcard.parse(f"## 超出需求的改动\n{none}\n")["extra_none"], none)

    def test_variants_and_old_prs(self):
        self.assertIn("want", shipcard.parse("## **你要的**\n- a"))
        self.assertIn("want", shipcard.parse("## 你要的（issue 里的勾选清单）\n- a"))
        self.assertEqual(shipcard.parse("## Summary\n- 改了点东西\n\nCloses #3"), {})   # 老 PR：只显示标题和按钮
        self.assertEqual(shipcard.parse(""), {})
        self.assertNotIn("extra", shipcard.parse("## 你要的\n- a"))   # 没写这一节：不当成「无」


class PrNumberTests(unittest.TestCase):
    R = "me/ccim"

    def test_create_and_edit(self):
        self.assertEqual(shipcard.pr_number("gh pr create --title x", "https://github.com/me/ccim/pull/12\n", self.R), 12)
        self.assertEqual(shipcard.pr_number("gh pr edit 12 --body-file b.md", "", self.R), 12)
        self.assertEqual(shipcard.pr_number("gh pr edit https://github.com/me/ccim/pull/13 --body x", "", self.R), 13)

    def test_other_repo(self):
        self.assertIsNone(shipcard.pr_number("gh pr create", "https://github.com/you/app/pull/5", self.R))
        self.assertIsNone(shipcard.pr_number("gh pr edit 5 -R you/app --body x", "", self.R))
        self.assertEqual(shipcard.pr_number("gh pr edit 5 -R me/ccim --body x", "", self.R), 5)


class StateTests(unittest.TestCase):
    def dev(self, review=(), notes=None, line=None):
        d = devpanel.Dev.__new__(devpanel.Dev)
        d.cache, d.at, d.job = {"review": list(review)}, time.time(), None
        d.merged_prs = {7}
        self.addCleanup(patch.stopall)
        patch.object(devpanel, "load_notes", return_value=notes).start()
        patch.object(devpanel, "load_line", return_value=line or []).start()
        return d

    def test_states(self):
        d = self.dev(review=[{"pr": 1}, {"pr": 2, "trying": True}, {"pr": 3}, {"pr": 8}],
                     notes={"items": [{"pr": 3, "state": "ship", "wait": True}, {"pr": 4, "state": "ship", "hide": True},
                                      {"pr": 5, "state": "revert"}, {"pr": 6, "state": "review"}]},
                     line=[{"kind": "ship", "pr": 1, "state": "test"}, {"kind": "ship", "pr": 8, "state": "wait"},
                           {"kind": "ship", "pr": 3, "state": "merged"}, {"kind": "revert", "pr": 4, "state": "wait"}])
        # 刚合进去、缓存还说开着的：以推送记录为准；关掉的推送也算
        self.assertEqual(d.pr_states(), {"1": "going", "2": "trying", "3": "wait", "4": "live", "5": "revert", "8": "line"})

    def test_final(self):
        d = self.dev(review=[{"pr": 1}])
        self.assertEqual(d.pr_final(7), "live")
        self.assertEqual(d.pr_final(9), "closed")
        self.assertIsNone(d.pr_final(1))
        self.assertIsNone(d.pr_final(9, at=time.time()))   # 卡片比上次查 GitHub 还新：不知道
        d.cache = None
        self.assertIsNone(d.pr_final(9))

    def test_ships(self):
        d = self.dev(review=[{"pr": 1, "issue": 10, "title": "t", "url": "u", "local": True, "chat": {"id": "w-1", "title": "c", "agent": "a"}},
                             {"pr": 2, "issue": None, "title": "t2", "url": "u2", "chat": None}])
        self.assertEqual([(x["pr"], x["chat"], x["agent"]) for x in d.ships()], [(1, "w-1", "a"), (2, None, None)])


class OnBashTests(unittest.TestCase):
    def test_waits_for_turn_then_posts(self):
        posted, busy = [], [True, True, False, False]
        pf = SimpleNamespace(dev=SimpleNamespace(at=0, _refresh_soon=lambda at: None), chats=lambda: {},
                             call=lambda fn, *a: posted.append((fn, a)))
        ch = SimpleNamespace(platform=pf, shown_in=lambda c: c, _post="post")
        info = {"number": 12, "title": "上线确认卡片 #1073", "body": BODY, "url": "https://github.com/me/ccim/pull/12",
                "state": "OPEN", "closingIssuesReferences": [{"number": 1073}]}
        with patch.object(devpanel, "_repo", return_value="me/ccim"), \
                patch.object(devpanel, "_gh", return_value=subprocess.CompletedProcess([], 0, json.dumps(info), "")), \
                patch.object(shipcard.time, "sleep"), patch("ccim.appconn.wants", return_value=True), \
                patch.object(shipcard.threading, "Thread", lambda target, daemon: SimpleNamespace(start=target)):
            shipcard.on_bash(ch, "w-1", "gh pr create --title x", "https://github.com/me/ccim/pull/12", lambda: busy.pop(0))
            self.assertEqual(busy, [])        # 等到连着两次不在做才放
            self.assertEqual(len(posted), 1)
            fn, (cid, rec) = posted[0]
            self.assertEqual((fn, cid, rec["type"], rec["pr"], rec["issue"]), ("post", "w-1", "ship", 12, 1073))
            self.assertEqual(rec["title"], "上线确认卡片")
            self.assertTrue(rec["extra_none"])
            posted.clear()
            shipcard.on_bash(ch, "w-1", "gh pr create", "https://github.com/you/app/pull/3", lambda: False)   # 别的仓库
            shipcard.on_bash(ch, "w-1", "gh issue create", "https://github.com/me/ccim/issues/3", lambda: False)
            self.assertEqual(posted, [])
        ch.platform = SimpleNamespace(dev=None)   # 没有开发页的电脑：不放
        shipcard.on_bash(ch, "w-1", "gh pr create", "https://github.com/me/ccim/pull/12", lambda: False)


class BackTests(unittest.TestCase):
    def test_back_marks_card_and_sends(self):
        logs = [{"type": "ship", "id": "ship-12-a", "pr": 12, "extra": "- 多加的入口", "extra_none": False}]
        appended, sent = [], []
        ch = SimpleNamespace(logs=SimpleNamespace(read=lambda cid: logs, append=lambda cid, r: appended.append(r) or r),
                             _emit=lambda cid, r: None)
        pf = SimpleNamespace(channel=ch, call=lambda fn: fn(), dev=object())
        with patch.object(platform, "send", lambda pf, cid, text, files, **k: sent.append((cid, text, k["hidden"])) or {"ok": True}):
            platform.ship_back(pf, "w-1", "ship-12-a", "  那个入口不要  ", None)
            with self.assertRaises(platform.Problem):
                platform.ship_back(pf, "w-1", "ship-12-a", "", "guest")   # 访客不能打回
            with self.assertRaises(platform.Problem):
                platform.ship_back(pf, "w-1", "nope", "", None)
        self.assertEqual(appended[0]["id"], "ship-12-a")
        self.assertIn("back", appended[0])
        cid, text, hidden = sent[0]
        self.assertEqual((cid, text), ("w-1", "打回 PR #12：去掉超出需求的改动\n那个入口不要"))
        self.assertIn("多加的入口", hidden)
        self.assertIn("gh pr edit", hidden)


if __name__ == "__main__":
    unittest.main()
