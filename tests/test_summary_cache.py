"""对话摘要存盘（#804）：重启后不重读记录；记录变了只重读那一个；算法变了、文件坏了都重新算。"""
import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ccim import board
from ccim.platform import Logs


class SummaryCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.realpath(self.tmp.name)
        self.logs = Logs(os.path.join(self.home, "web"))
        self.disk = os.path.join(self.home, "summaries.json")
        for cid in ("w-1", "w-2", "w-3"):
            self.logs.append(cid, {"type": "user", "text": f"{cid} 的问题", "at": 1797000000})
            self.logs.append(cid, {"type": "answer", "text": "回答", "state": "done", "at": 1797000060})
            self.addCleanup(board._SUM.pop, cid, None)
        self.reads = []
        real = self.logs.read
        self.logs.read = lambda cid: (self.reads.append(cid), real(cid))[1]

    def restart(self):
        """像进程重启了一样：内存里的摘要没了，磁盘上那份还没读过。"""
        for cid in ("w-1", "w-2", "w-3"):
            board._SUM.pop(cid, None)
        board._SUM_DISK["loaded"].discard(self.disk)
        del self.reads[:]

    def all(self):
        return {cid: board.summary(self.logs, cid) for cid in ("w-1", "w-2", "w-3")}

    def test_restart_uses_saved_and_rereads_only_changed(self):
        first = self.all()
        self.assertEqual(sorted(self.reads), ["w-1", "w-2", "w-3"])
        self.assertIn(self.disk, board._SUM_DISK["dirty"])            # 有新算的：等着存
        board._sum_flush()
        self.assertTrue(os.path.exists(self.disk))
        self.assertNotIn(self.disk, board._SUM_DISK["dirty"])
        self.restart()
        self.assertEqual(self.all(), first)
        self.assertEqual(self.reads, [])                              # 一个记录文件都没重读
        self.assertNotIn(self.disk, board._SUM_DISK["dirty"])         # 没有新算的：不用再存

        time.sleep(0.01)
        self.logs.append("w-2", {"type": "user", "text": "又问一句"})
        self.restart()
        again = self.all()
        self.assertEqual(self.reads, ["w-2"])                         # 只重读变了的那个
        self.assertEqual(again["w-2"]["last_user"], "又问一句")
        self.assertEqual(again["w-1"], first["w-1"])

    def test_other_algorithm_or_broken_file_recomputes(self):
        first = self.all()
        board._sum_flush()
        self.restart()
        with patch.object(board, "_sum_version", lambda: "another"):   # 代码更新后算法变了
            self.assertEqual(self.all(), first)
        self.assertEqual(sorted(self.reads), ["w-1", "w-2", "w-3"])
        for junk in ("{broken", json.dumps({"v": board._sum_version(), "rows": {"w-1": "oops", "w-2": [[1, 2], {}]}}), "[]"):
            with open(self.disk, "w", encoding="utf-8") as f:
                f.write(junk)
            self.restart()
            self.assertEqual(self.all(), first)
            self.assertEqual(sorted(self.reads), ["w-1", "w-2", "w-3"])

    def test_saved_file_only_has_this_folder(self):
        other = Logs(os.path.join(self.home, "elsewhere", "web"))
        other.append("w-9", {"type": "user", "text": "别处的"})
        self.addCleanup(board._SUM.pop, "w-9", None)
        board.summary(other, "w-9")
        self.all()
        board._sum_flush()
        with open(self.disk, encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual((saved["v"], sorted(saved["rows"])), (board._sum_version(), ["w-1", "w-2", "w-3"]))
        self.assertEqual([f for f in os.listdir(self.home) if f.startswith(".summaries")], [])   # 临时文件没留下

    def test_logs_without_a_folder_still_work(self):
        fake = SimpleNamespace(_f=self.logs._f, read=self.logs.read)   # 测试里常见的假记录：没有文件夹，就不存盘
        self.assertEqual(board.summary(fake, "w-1")["last_user"], "w-1 的问题")
        self.assertIsNone(board._sum_file(fake))


if __name__ == "__main__":
    unittest.main()
