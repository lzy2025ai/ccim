"""上线完成的说明（#1208）：编号带上名字和需求链接，进程情况分开给；正在试用时按试用的分支里有没有来说。"""
import asyncio
import logging
import os
import tempfile
import types
import unittest
from unittest.mock import patch

from ccim import cli, devpanel, livenote, registry, runtime

ITEMS = [{"key": "1", "issue": 1, "pr": 11, "title": "标题固定在顶上 #1", "url": "https://github.com/o/r/pull/11", "sha": "a"},
         {"key": "2", "issue": 2, "pr": 12, "title": "打开更快", "url": "https://github.com/o/r/pull/12", "sha": "b"}]


class LiveNoteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for p in (patch.object(registry, "HOME", self.tmp.name),
                  patch.object(devpanel, "load_notes", lambda: {"items": ITEMS}),
                  patch.object(runtime, "proc_label", lambda p: os.path.basename(p)),
                  patch.object(runtime, "describe", lambda p: "开发版"),
                  patch("ccim.daemon.running", lambda p: (1, "bg"))):
            p.start()
            self.addCleanup(p.stop)
        self.path = os.path.join(self.tmp.name, "plat")

    def test_build_and_text(self):
        live = livenote.build(["#1", "撤回 #2", "#9"])
        self.assertEqual(live["items"][0], {"tag": "#1", "title": "标题固定在顶上", "url": "https://github.com/o/r/issues/1", "revert": False})
        self.assertTrue(live["items"][1]["revert"])
        self.assertEqual(livenote.text(live), "已上线：\n- #1 标题固定在顶上\n- 撤回 #2 打开更快\n- #9")
        self.assertEqual(livenote.tags("重启"), [])

    def test_restart_report(self):
        registry.write_state(self.path, started="2026-12-31 08:51:13", online=True,
                             restart_report={"chat": "c", "since": "2026-12-31 08:48:00", "paths": [self.path], "label": "上线 #1、#2"})
        _, [(chat, text, live)] = runtime.after_restart_note(self.path)
        self.assertEqual(live["procs"], [{"name": "plat", "ok": True, "text": "在线，运行的是开发版"}])
        self.assertIn("#2 打开更快", text)
        self.assertIn("- plat在线", text)

    def test_passed_to_web_only(self):
        runtime.post_note(self.path, "c", "字", {"items": [1]})
        [(_, _, live)] = runtime.take_notes(self.path)
        sent = []

        class Web:
            async def send_live(self, c, t, live): sent.append(("web", live))

        class Other:
            async def send_text(self, c, t): sent.append(("text", t))
        for ch in (Web(), Other()):
            asyncio.run(cli._note(ch, "c", "字", logging.getLogger("t"), None, live))
        self.assertEqual(sent, [("web", {"items": [1]}), ("text", "字")])

    def run_queue(self, has):
        posts = []
        d = object.__new__(devpanel.Dev)
        d.started, d._dev_restart, d._update = "s", lambda sha: False, lambda **k: False
        with patch.object(devpanel, "load_queue", lambda: {"labels": ["#1", "#2"], "caller": {"process": "/p", "chat": "c"}}), \
             patch.object(devpanel, "_save_queue", lambda q: None), patch.object(runtime, "trying", lambda: {"label": "#7"}), \
             patch.object(runtime, "post_note", lambda *a: posts.append(a)), \
             patch.object(runtime, "_git", lambda *a: types.SimpleNamespace(stdout="x", returncode=0 if a[0] != "merge-base" or a[2] in has else 1)):
            d._run_queue()
        return posts[0][3]["later"]

    def test_trying(self):
        self.assertEqual(self.run_queue({"a"}), "这台 Mac 正在试用 #7，换回正式版本后生效")
        self.assertEqual(self.run_queue({"a", "b"}), "")


if __name__ == "__main__":
    unittest.main()
