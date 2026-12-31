"""给桌面组件的卡片内容（#1095）：最近一条回答只读文件末尾、PR 说明的要点。"""
import json
import os
import tempfile
import unittest

from ccim.devpanel import pr_summary
from ccim.platform import Logs


class LastAnswerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.logs = Logs(self.dir)

    def test_latest_answer_skips_other_records(self):
        self.logs.append("w-1", {"type": "answer", "text": "第一次"})
        self.logs.append("w-1", {"type": "user", "text": "再看看 answer"})
        self.logs.append("w-1", {"type": "answer", "text": "  第二次  "})
        self.logs.append("w-1", {"type": "card", "title": "要批准", "body": "\"answer\""})
        self.assertEqual(self.logs.last_answer("w-1"), "第二次")

    def test_empty_answer_falls_back_to_earlier(self):
        self.logs.append("w-1", {"type": "answer", "text": "有内容"})
        self.logs.append("w-1", {"type": "answer", "text": ""})
        self.assertEqual(self.logs.last_answer("w-1"), "有内容")

    def test_long_answer_is_cut(self):
        self.logs.append("w-1", {"type": "answer", "text": "字" * 50})
        self.assertEqual(self.logs.last_answer("w-1", limit=10), "字" * 10 + "…")

    def test_reads_only_the_tail(self):
        self.logs.append("w-1", {"type": "answer", "text": "很早以前"})
        with open(self.logs._f("w-1"), "a", encoding="utf-8") as f:
            for _ in range(200):
                f.write(json.dumps({"type": "user", "text": "x" * 100}) + "\n")
        self.assertIsNone(self.logs.last_answer("w-1", tail=4096))   # 末尾一段里没有回答
        self.assertEqual(self.logs.last_answer("w-1"), "很早以前")

    def test_missing_chat(self):
        self.assertIsNone(self.logs.last_answer("w-none"))
        self.assertFalse(os.path.exists(self.logs._f("w-none")))


class PrSummaryTests(unittest.TestCase):
    def test_new_format_takes_checked_items(self):
        body = """## 你要的
- [x] 句首的 @ 是收件人
- [ ] 没做的这条不算
- [x] **点标签**切换交给 / 只提到
## 我替你拍板的
- 标签字变淡
## 超出需求的改动
- 无
## 验证
- 跑了全部测试
Closes #1064"""
        self.assertEqual(pr_summary(body), ["句首的 @ 是收件人", "点标签切换交给 / 只提到"])

    def test_changes_section(self):
        body = "Closes #1057\n\n## 改了什么\n- 中途补充进同一轮\n  - 子条目不算\n- /stop 用 turn/interrupt\n\n## 测试\n- 新增 e2e"
        self.assertEqual(pr_summary(body), ["中途补充进同一轮", "/stop 用 turn/interrupt"])

    def test_plain_bullets_and_limits(self):
        body = "Closes #1\n\n" + "\n".join(f"- 第 {i} 条" for i in range(6)) + "\n- " + "长" * 100
        out = pr_summary(body)
        self.assertEqual(out, ["第 0 条", "第 1 条", "第 2 条", "第 3 条"])
        self.assertEqual(pr_summary("- " + "长" * 100, width=10), ["长" * 10 + "…"])

    def test_empty(self):
        self.assertEqual(pr_summary(None), [])
        self.assertEqual(pr_summary("Closes #3"), [])


if __name__ == "__main__":
    unittest.main()
