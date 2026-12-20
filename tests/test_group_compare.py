"""真实日志、附件与 Git 仓库，模拟各成员返回结果。"""
import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from ccim import agents, comparisons, registry
from ccim.mentions import Mentions
from ccim.platform import Logs, Platform
from ccim.projects import _git


class GroupCompare(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = folder.name
        self.enterContext(patch.object(registry, "HOME", self.home))
        self.enterContext(patch("ccim.share.chat_owner", return_value=None))
        self.enterContext(patch.object(agents, "get", lambda aid: {"id": aid} if aid in ("a", "b", "c") else None))
        self.repo = Path(self.home, "repo")
        self.repo.mkdir()
        self.chats = {"g": {"agent": "a", "members": ["b", "c", "far"], "cwd": str(self.repo)},
                      "m-g-b": {"agent": "b", "mention_of": "g", "session_id": "old"}}
        self.log = Logs(os.path.join(self.home, "web"))
        self.pf = pf = object.__new__(Platform)
        pf.home = self.home
        pf.store = SimpleNamespace(read=lambda: self.chats, write=Mock())
        pf.channel = SimpleNamespace(logs=self.log, _emit=Mock(), events=Mock())
        pf.mentions = Mentions(pf)
        pf.bridges = {}
        pf.doc_word_note = lambda sub: ""
        self.tasks, self.jobs = {}, []
        pf._bridge = lambda sub: SimpleNamespace(chat=lambda *_: SimpleNamespace(
            submit=lambda task: self.tasks.update({sub: task})))
        pf.bg = lambda coro: self.jobs.append(asyncio.create_task(coro))

    def rows(self):
        return [r for r in self.log.read("g") if r["type"] == "mention"]

    async def start(self, to=("a", "b"), files=(), code=False, retry=None, account=None):
        out = await comparisons.start(self.pf, "g", "同一题", list(to), files, code, account, retry)
        await asyncio.sleep(0)
        return out

    async def finish(self, states):
        for job, state in zip(self.jobs, states):
            self.assertFalse(job.done())
        for task, state in zip([t for t in self.tasks.values() if not t.future.done()], states):
            task.finish(state, "结果")
        await asyncio.gather(*self.jobs)
        self.jobs.clear()

    async def test_isolated_dialogues_copies_and_preference(self):
        self.log.append("g", {"type": "user", "text": "之前的答案"})
        path = Path(registry.pdir(self.home), "uploads", "source")
        path.parent.mkdir()
        path.write_text("initial")
        await self.start(files=[{"name": "稿.txt", "key": str(path)}])
        self.assertEqual(len(self.tasks), 2)
        paths = []
        for sub, task in self.tasks.items():
            self.assertNotEqual(sub, "m-g-b")
            self.assertNotIn("之前的答案", task)
            self.assertIn("同一题", task)
            f = self.log.read(sub)[0]["files"][0]
            self.assertIn(f["path"], task)
            paths.append(Path(f["path"]))
        paths[0].write_text("changed")
        self.assertEqual(paths[1].read_text(), "initial")
        self.assertEqual(path.read_text(), "initial")
        await self.finish(["ok", "ok"])
        a, b = self.rows()
        self.assertEqual([a["agent"], b["agent"]], ["a", "b"])
        self.assertEqual(a["state"], "done")
        self.assertNotIn("ctx_upto", self.chats["g"])
        for r, expected in [(a, a["id"]), (b, b["id"]), (b, None)]:
            comparisons.prefer(self.pf, "g", r["id"], None)
            self.assertEqual(self.chats["g"]["compare_picks"].get(a["msg"]), expected)
        self.assertFalse(self.chats["g"]["compare_picks"])

    async def test_git_and_single_retry(self):
        def commit():
            _git(self.repo, "add", "code")
            _git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "test")
        _git(self.repo, "init")
        original = self.repo / "code"
        original.write_text("v1")
        commit()
        original.write_text("v2")
        await self.start(code=True)
        await self.finish(["ok", "error"])
        a, b = self.rows()
        def file(r):
            return Path(self.chats[r["chat"]]["cwd"], "code")
        file(a).write_text("A")
        self.assertEqual(original.read_text(), "v2")
        self.assertEqual(file(b).read_text(), "v1")
        commit()
        await self.start(retry=b["id"])
        await self.finish(["ok"])
        first, second = self.rows()
        self.assertEqual(a, first)
        self.assertNotEqual(b["chat"], second["chat"])
        self.assertEqual(file(second).read_text(), "v1")
        self.assertEqual(second["state"], "done")
        with self.assertRaises(ValueError):
            await self.start(retry=b["id"])

    async def test_invalid_requests_start_nothing(self):
        for to in [[], ["a"], ["a", "a"], ["a", "far"], ["a", "x"], ["a", "b", "c", "far"]]:
            with self.assertRaises(ValueError):
                await self.start(to)
        with self.assertRaises(ValueError):
            await self.start(account="other")
        with self.assertRaises(ValueError):
            await self.start(code=True)
        self.chats["g"]["people"] = [{"id": "other"}]
        with self.assertRaises(ValueError):
            await self.start()
        self.assertFalse(self.log.read("g"))
        self.assertFalse(self.jobs)
