"""对话状态文件按版本缓存（#821）：别的进程改了能读到新的，副本改了不影响缓存，写完读到的是新的。"""
import json
import os
import tempfile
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
