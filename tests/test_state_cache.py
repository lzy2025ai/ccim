"""对话状态文件按版本缓存（#821）：别的进程改了能读到新的，副本改了不影响缓存，写完读到的是新的。"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from ccim import platform, registry


class StateCache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = patch.object(registry, "HOME", self.tmp.name)
        self.home.start()
        self.proj = os.path.join(self.tmp.name, "proj")
        os.makedirs(self.proj)
        registry._STATE.clear()

    def tearDown(self):
        self.home.stop()
        self.tmp.cleanup()

    def _raw_write(self, data):
        p = registry.state_path(self.proj)
        tmp = p + ".x"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, p)

    def test_two_writers_keep_each_others_changes(self):   # #920：一处写到一半，另一处写别的字段
        registry.write_state(self.proj, a=0)
        real, others = registry.tempfile.mkstemp, []

        def slow(*args, **kw):
            if not others:                    # 第一个写的已经取了底稿，还没写回去：这时另一处来写
                t = threading.Thread(target=registry.write_state, args=(self.proj,), kwargs={"b": 1})
                others.append(t)
                t.start()
                t.join(0.3)                   # 没有锁的话它这时就写完了，接着被下面这次整份盖掉
            return real(*args, **kw)

        with patch.object(registry.tempfile, "mkstemp", slow):
            registry.write_state(self.proj, a=1)
        others[0].join(5)
        self.assertEqual(registry.read_state(self.proj), {"a": 1, "b": 1})

    def test_writer_in_another_process_waits(self):
        registry.write_state(self.proj, a=0)
        code = ("import sys, time\nfrom ccim import registry\nregistry.HOME = sys.argv[1]\n"
                "with registry._state_locked(sys.argv[2]):\n    print('held', flush=True)\n    time.sleep(0.6)\n")
        env = dict(os.environ, PYTHONPATH=os.path.dirname(os.path.dirname(os.path.abspath(registry.__file__))))
        p = subprocess.Popen([sys.executable, "-c", code, self.tmp.name, self.proj], stdout=subprocess.PIPE, text=True, env=env)
        self.addCleanup(p.kill)
        self.assertEqual(p.stdout.readline().strip(), "held")
        t0 = time.monotonic()
        registry.write_state(self.proj, a=1)  # 别的进程拿着锁：等它放了再写
        self.assertGreater(time.monotonic() - t0, 0.3)
        self.assertEqual(registry.read_state(self.proj), {"a": 1})

    def test_missing_file(self):
        self.assertEqual(registry.read_state(self.proj), {})
        self.assertEqual(registry.peek_state(self.proj), {})

    def test_copy_is_independent(self):
        registry.write_state(self.proj, chats={"a": {"title": "t", "people": [{"id": "p"}]}})
        c = registry.read_state(self.proj)
        c["chats"]["a"]["title"] = "changed"
        c["chats"]["a"]["people"][0]["id"] = "q"
        self.assertEqual(registry.read_state(self.proj)["chats"]["a"], {"title": "t", "people": [{"id": "p"}]})
        self.assertEqual(registry.peek_state(self.proj)["chats"]["a"]["title"], "t")

    def test_write_then_read_and_caller_keeps_mutating(self):
        chats = {"a": {"n": 1}}
        registry.write_state(self.proj, chats=chats)
        chats["a"]["n"] = 2                   # 调用的人写完还拿着它改
        self.assertEqual(registry.peek_state(self.proj)["chats"]["a"]["n"], 1)
        registry.write_state(self.proj, other=True)
        s = registry.read_state(self.proj)
        self.assertEqual(s, {"chats": {"a": {"n": 1}}, "other": True})

    def test_external_change_is_seen(self):
        registry.write_state(self.proj, chats={"a": {}})
        registry.read_state(self.proj)
        self._raw_write({"chats": {"b": {}}})   # 别的进程换了文件
        self.assertEqual(list(registry.read_state(self.proj)["chats"]), ["b"])
        self.assertEqual(list(registry.peek_state(self.proj)["chats"]), ["b"])

    def test_snapshot_shares_one_copy(self):
        registry.write_state(self.proj, chats={"a": {}})
        with registry.snapshot():
            self.assertIs(registry.read_state(self.proj), registry.read_state(self.proj))
        self.assertIsNot(registry.read_state(self.proj), registry.read_state(self.proj))

    def test_snapshot_peeks_without_reopening(self):   # #1093：一次请求里每一行都要查，没写过就不再打开文件
        registry.write_state(self.proj, chats={"a": {}})
        with registry.snapshot():
            first = registry.peek_state(self.proj)
            with patch.object(registry, "_state_entry", side_effect=AssertionError("不该再打开文件")):
                self.assertIs(registry.peek_state(self.proj), first)
            registry.write_state(self.proj, chats={"b": {}})     # 这次请求里自己写了：马上看到新的
            self.assertEqual(list(registry.peek_state(self.proj)["chats"]), ["b"])
        self._raw_write({"chats": {"c": {}}})                    # 别的进程写的：下一次请求看到
        with registry.snapshot():
            self.assertEqual(list(registry.peek_state(self.proj)["chats"]), ["c"])

    def test_store_view_and_meta_copy(self):
        st = platform.Store(self.proj)
        st.write({"a": {"title": "t", "temp": {"dir": "/x"}}})
        self.assertEqual(st.view()["a"]["title"], "t")
        rows = st.read()
        rows["a"]["temp"]["dir"] = "/y"
        self.assertEqual(st.view()["a"]["temp"]["dir"], "/x")

    def test_bad_json_reads_empty(self):
        p = registry.state_path(self.proj)
        with open(p, "w") as f:
            f.write("{not json")
        self.assertEqual(registry.read_state(self.proj), {})
        self.assertEqual(registry.write_state(self.proj, chats={}), {"chats": {}})


if __name__ == "__main__":
    unittest.main()
