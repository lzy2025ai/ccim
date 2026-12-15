"""确认一个进程号是不是 ccim（#796）：macOS 上直接向系统要命令行，不开子进程；要不到才问 ps。"""
import os
import subprocess
import sys
import types
import unittest
from unittest.mock import patch

from ccim import daemon


class CmdlineTests(unittest.TestCase):
    def child(self, *args):
        p = subprocess.Popen([sys.executable, "-c", "import sys,time; print('up', flush=True); time.sleep(30)", *args],
                             stdout=subprocess.PIPE)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        p.stdout.readline()                                              # 等它真的换成了 python 再看命令行
        self.addCleanup(p.stdout.close)
        return p.pid

    @unittest.skipUnless(sys.platform == "darwin", "只有 macOS 走这条路")
    def test_same_as_ps_without_a_subprocess(self):
        pid = self.child("-m", "ccim.cli", "run", "带 空格 的参数")
        ps = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        self.assertEqual(daemon._procargs(pid), ps)
        with patch.object(subprocess, "run", side_effect=AssertionError("不该开子进程")):
            self.assertIn("ccim.cli run", daemon._cmdline(pid))
            with patch.dict(daemon._ps_seen, clear=True):
                self.assertTrue(daemon._is_ccim(pid))
        other = self.child("notes.txt")                                  # 每个进程要到的是它自己的
        self.assertTrue(daemon._procargs(other).endswith(" notes.txt"))
        self.assertNotIn("ccim.cli", daemon._procargs(other))

    def test_falls_back_to_ps(self):
        asked = []

        def run(cmd, **kw):
            asked.append(cmd)
            return types.SimpleNamespace(stdout="python -m ccim.cli run\n")
        with patch.object(daemon, "_procargs", lambda pid: None), patch.object(subprocess, "run", run):
            if not os.path.exists(f"/proc/{os.getpid()}/cmdline"):       # Linux 读 /proc，本来就不问 ps
                self.assertIn("ccim", daemon._cmdline(os.getpid()))
                self.assertEqual(asked, [["ps", "-o", "args=", "-p", str(os.getpid())]])

    def test_unreadable_gives_none(self):
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        self.assertIsNone(daemon._procargs(gone.pid))                    # 进程没了
        self.assertIsNone(daemon._procargs(-5))
        with patch.object(sys, "platform", "linux"):
            self.assertIsNone(daemon._procargs(os.getpid()))             # 别的系统不走这条路


if __name__ == "__main__":
    unittest.main()
