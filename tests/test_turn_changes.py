"""网页对话每一轮的改动（#617）：开始前拍快照、回答记下轮次、对比、撤销后回答标成已撤销。临时目录里跑。"""
import asyncio
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from ccim import registry, turnsnap


class TurnChangesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = self.home = os.path.realpath(self.tmp.name)
        for p in (patch.object(registry, "HOME", os.path.join(home, ".ccim")),
                  patch.object(registry, "REG", os.path.join(home, ".ccim", "registry.json")),
                  patch.dict(os.environ, {"HOME": home})):
            p.start()
            self.addCleanup(p.stop)
        from ccim import platform
        self.P = platform
        h = os.path.join(home, ".ccim", "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18982}
        pf = self.pf = platform.Platform(h, entry)
        ch = self.ch = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel = ch
        ch.platform = pf
        pf.loop = asyncio.new_event_loop()
        threading.Thread(target=pf.loop.run_forever, daemon=True).start()
        self.addCleanup(pf.loop.call_soon_threadsafe, pf.loop.stop)
        self.vault = os.path.join(home, "vault")
        os.makedirs(os.path.join(self.vault, "sub"))
        self.write("a.md", "一\n二\n")
        self.write("sub/old.md", "旧\n")

    def write(self, rel, text):
        p = os.path.join(self.vault, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)

    def run_(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.pf.loop).result(30)

    def turn(self, cid, edit):
        ch = self.ch
        self.run_(ch.turn_begin(cid))
        self.run_(ch.progress(cid, {"state": "working", "steps": [], "elapsed": 0}))
        edit()
        self.run_(ch.progress(cid, {"state": "done", "steps": [], "elapsed": 1}))
        self.run_(ch.send_text(cid, "改好了"))
        return [r for r in ch.logs.read(cid) if r.get("type") == "answer"][-1]

    def edit(self):
        self.write("a.md", "一\n改了二\n")
        os.remove(os.path.join(self.vault, "sub", "old.md"))
        self.write("new.md", "新\n")

    def test_answer_has_turn_diff_and_revert(self):
        cid = self.pf.new_chat(temp={"dir": self.vault})
        rec = self.turn(cid, self.edit)
        self.assertTrue(rec.get("turn"))
        got = {os.path.relpath(f["path"], self.vault): f for f in rec["changed"]}
        self.assertEqual(set(got), {"a.md", "new.md", "sub/old.md"})
        self.assertTrue(got["sub/old.md"].get("deleted"))
        self.assertTrue(got["new.md"]["new"])
        d = self.pf.turn_call(turnsnap.diff, cid, rec["turn"])
        a = next(f for f in d["files"] if f["path"].endswith("a.md"))
        self.assertEqual((a["before"], a["after"]), ("一\n二\n", "一\n改了二\n"))
        plan = self.pf.turn_call(turnsnap.revert, cid, rec["turn"], None, False, True)
        self.assertEqual(len(plan["restore"]), 3)
        out = self.pf.turn_call(turnsnap.revert, cid, rec["turn"], None, False, False)
        self.assertTrue(out["done"])
        with open(os.path.join(self.vault, "a.md")) as f:
            self.assertEqual(f.read(), "一\n二\n")
        self.assertFalse(os.path.exists(os.path.join(self.vault, "new.md")))
        self.assertTrue(os.path.exists(os.path.join(self.vault, "sub", "old.md")))
        log = self.pf.chat_detail(cid)["log"]
        self.assertTrue(next(r for r in log if r.get("turn") == rec["turn"]).get("turn_reverted"))

    def test_replaced_existing_file_is_modified_not_new(self):
        """编辑工具保存时先写临时文件再换过去（创建时间变成刚才），原来就有的文件仍算「改了」；插件自己的设置文件不算。"""
        self.write(".obsidian/plugins/x/data.json", "{}")
        cid = self.pf.new_chat(temp={"dir": self.vault})

        def edit():
            tmp = os.path.join(self.vault, ".a.md.tmp")
            with open(tmp, "w") as f:
                f.write("一\n改了二\n")
            os.replace(tmp, os.path.join(self.vault, "a.md"))
            self.write(".obsidian/plugins/x/data.json", '{"a": 1}')
        rec = self.turn(cid, edit)
        got = {os.path.relpath(f["path"], self.vault): f for f in rec["changed"]}
        self.assertEqual(set(got), {"a.md"})
        self.assertFalse(got["a.md"]["new"])

    def test_no_change_no_turn(self):
        cid = self.pf.new_chat(temp={"dir": self.vault})
        rec = self.turn(cid, lambda: None)
        self.assertNotIn("turn", rec)

    def test_mixed_when_other_chat_busy_same_dir(self):
        cid = self.pf.new_chat(temp={"dir": self.vault})
        other = self.pf.new_chat(temp={"dir": self.vault})
        self.ch.progress_of[other] = {"state": "working"}
        rec = self.turn(cid, self.edit)
        self.assertTrue(rec.get("turn_mixed"))

    def test_revert_refused_while_busy(self):
        cid = self.pf.new_chat(temp={"dir": self.vault})
        rec = self.turn(cid, self.edit)
        real = self.pf.meta
        with patch.object(self.pf, "meta", lambda c: dict(real(c), busy=True)):
            with self.assertRaises(self.P.Problem):
                self.pf.turn_call(turnsnap.revert, cid, rec["turn"], None, False, False)
            self.pf.turn_call(turnsnap.revert, cid, rec["turn"], None, False, True)    # 只看会恢复哪些可以

    def test_home_dir_not_snapped(self):
        cid = self.pf.new_chat(temp={"dir": self.home})          # 主目录（也装着 ccim 自己的数据）
        self.run_(self.ch.turn_begin(cid))
        self.assertNotIn(cid, self.ch.snaps)


if __name__ == "__main__":
    unittest.main()
