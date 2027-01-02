"""混合请求不重复计算，缓存不遮住后续的写入。"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock

from ccim import board, peers, platform, registry, schedules


class Views(unittest.TestCase):
    def setUp(self):
        self.pf = SimpleNamespace(shared=peers.Shared(), peers=Mock(), _merge_lock=threading.Lock())

    def test_local_does_not_wait_for_merge(self):
        entered, release = threading.Event(), threading.Event()

        def merge(view):
            entered.set()
            self.assertTrue(release.wait(5))
            return dict(view, me="m")

        self.pf.peers.merged_state.side_effect = merge
        with patch.object(platform, "state", return_value={"chats": []}) as build, ThreadPoolExecutor(3) as pool:
            first = pool.submit(platform.shared_state, self.pf, None, False)
            try:
                self.assertTrue(entered.wait(2))
                second = pool.submit(platform.shared_state, self.pf, None, False)
                local = pool.submit(platform.shared_state, self.pf, None, True)
                self.assertEqual(local.result(timeout=2), {"chats": []})
            finally:
                release.set()
            self.assertEqual(first.result(), {"chats": [], "me": "m"})
            self.assertEqual(second.result(), first.result())
            self.assertEqual(build.call_count, 1)
            self.assertEqual(self.pf.peers.merged_state.call_count, 1)

    def test_accounts_invalidation_and_ttl(self):
        pf = self.pf
        pf.peers.merged_state.side_effect = lambda v: dict(v, me="m")
        with patch.object(platform, "state", side_effect=lambda pf, a: {"account": a}) as build:
            local = platform.shared_state(pf, None, True)
            self.assertEqual(platform.shared_state(pf, "guest", True), {"account": "guest"})
            self.assertEqual(platform.shared_state(pf, None, False), {"me": "m", "account": None})
            self.assertNotIn("me", local)
            pf.shared.changed()
            platform.shared_state(pf, None, False)
            self.assertEqual(build.call_count, 3)
            pf.shared.TTL = 0
            platform.shared_state(pf, None, False)
            self.assertEqual(build.call_count, 4)
            self.assertEqual(pf.peers.merged_state.call_count, 3)

    def test_failed_merge_can_retry_without_rebuilding_local(self):
        self.pf.peers.merged_state.side_effect = [ValueError(), {"me": "m"}]
        with patch.object(platform, "state", return_value={}) as build:
            with self.assertRaises(ValueError):
                platform.shared_state(self.pf, None, False)
            self.assertEqual(platform.shared_state(self.pf, None, False), {"me": "m"})
            self.assertEqual(build.call_count, 1)

    def test_encoded_results_split_by_account_scope_and_generation(self):
        pf = self.pf
        pf.peers.merged_state.side_effect = lambda v: dict(v, me="this")
        with patch.object(platform, "state", side_effect=lambda pf, a: {"owner": a}), \
                patch.object(platform, "_json_response", wraps=platform._json_response) as encode:
            def get(acct=None, local=False):
                return platform.shared_state(pf, acct, local, encoded=True)

            with ThreadPoolExecutor(4) as pool:
                self.assertTrue(all(v == get() for v in pool.map(lambda _: get(), range(8))))
            self.assertEqual(encode.call_count, 1)
            self.assertEqual(json.loads(get()), {"owner": None, "me": "this"})
            self.assertEqual(json.loads(get(local=True)), {"owner": None})
            self.assertEqual(json.loads(get("guest")), {"owner": "guest"})
            self.assertEqual(encode.call_count, 3)
            pf.shared.changed()
            get()
            self.assertEqual(encode.call_count, 4)

    def test_version_check_reuses_only_static_info(self):
        from ccim import upgrade
        git = SimpleNamespace(stdout="3", returncode=0)
        with patch.object(upgrade, "_shown", upgrade.Lazy(lambda: upgrade._current(), 10)), patch.object(upgrade, "info", return_value={"kind": "dev"}), \
                patch.object(upgrade.runtime, "_git", return_value=git) as query, \
                patch.object(upgrade.runtime, "trying", side_effect=[None, {"label": "trial"}, None]), \
                patch.object(upgrade, "job", side_effect=[{}, {"state": "running"}, {}]):
            self.assertEqual(upgrade.status()["behind"], 3)
            second = upgrade.status()
            self.assertEqual((second["trying"], second["job"]["state"]), ("trial", "running"))
            self.assertEqual(query.call_count, 1)
            upgrade._shown.at -= 11
            git.stdout = "4"
            self.assertEqual(upgrade.status()["behind"], 4)
            self.assertEqual(query.call_count, 2)


class Summaries(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.logs = platform.Logs(tmp.name)
        self.home = tmp.name

    def test_only_changed_log_is_read_even_after_atomic_replace(self):
        logs = self.logs
        for cid in ("w-a", "w-b"):
            logs.append(cid, {"type": "user", "text": "one"})
            self.addCleanup(board._SUM.pop, cid, None)
            self.assertEqual(board.summary(logs, cid)["last_user"], "one")
        path = Path(logs._f("w-a"))
        other = path.with_suffix(".tmp")
        other.write_bytes(path.read_bytes().replace(b"one", b"two"))
        os.utime(other, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns))
        os.replace(other, path)
        logs._changed("w-a")                  # 记录只由 Logs 改写，改完都会通知（#1195）
        with patch.object(logs, "read", wraps=logs.read) as read:
            self.assertEqual(board.summary(logs, "w-a")["last_user"], "two")
            self.assertEqual(board.summary(logs, "w-b")["last_user"], "one")
            read.assert_called_once_with("w-a")

    def test_concurrent_summary_miss_reads_log_once(self):
        logs, cid = self.logs, "cold-conversation"
        self.addCleanup(board._SUM.pop, cid, None)
        logs.append(cid, {"type": "user", "text": "one"})
        enter, release = threading.Event(), threading.Event()
        original = logs.read

        def delayed(key):
            enter.set()
            self.assertTrue(release.wait(3))
            return original(key)

        with patch.object(logs, "read", side_effect=delayed) as read, ThreadPoolExecutor(4) as pool:
            jobs = [pool.submit(board.summary, logs, cid) for _ in range(4)]
            try:
                self.assertTrue(enter.wait(2))
            finally:
                release.set()
            for job in jobs:
                self.assertEqual(job.result()["last_user"], "one")
            read.assert_called_once_with(cid)
        logs.append(cid, {"type": "user", "text": "two"})
        self.assertEqual(board.summary(logs, cid)["last_user"], "two")

    def test_schedule_seen_and_running_are_live(self):
        chats = {"c": {"title": "A"}}
        s = schedules.Schedules(SimpleNamespace(channel=SimpleNamespace(logs=self.logs), chats=lambda: chats))
        s.all = lambda: {k: {"target": {"kind": "chat", "id": "c"}} for k in ("a", "b")}
        t0 = time.time() - 60
        for key in ("a", "b"):
            self.logs.append(s._log(key), dict(type="run", id=key+":1", state="done", chat="c", at=t0, text="结果", answer="private"))
        self.assertEqual([r["unseen"] for r in s.summary()], [1, 1])
        self.assertNotIn("answer", s._summary_runs("a")[0])
        with patch.object(self.logs, "read", wraps=self.logs.read) as read:
            chats["c"].update(title="B", seen_at=t0 + 1)
            self.assertFalse(any(r["unseen"] for r in s.summary()))
            read.assert_not_called()
            self.logs.append(s._log("b"), dict(type="run", id="b:2", state="working"))
            b = lambda: next(row for row in s.summary() if row["id"] == "b")
            self.assertEqual(b()["last_state"], "lost")
            s.running["b:2"] = True
            self.assertEqual(b()["last_state"], "working")
            self.assertEqual(b()["target_chat"]["title"], "B")
            read.assert_called_once_with(s._log("b"))

    def test_web_activity_preserves_first_busy_and_latest_time(self):
        store = platform.Store(self.home)
        with patch.object(registry, "state_path", return_value=os.path.join(self.home, "state.json")), \
                patch.object(registry, "pdir", return_value=self.home):
            store.write({"a": dict(agent="p", last_active="1", busy=True, steps=["x", "y"]),
                         "b": dict(agent="p", last_active="2", busy=True, steps=["z"])})
            with patch.object(store, "view", wraps=store.view) as read:
                self.assertEqual(store.activity()["p"], ("2", True, "y"))
                store.activity()
                read.assert_called_once()
                store.write({"c": dict(agent="q")})
                self.assertEqual(store.activity(), {"q": ("", False, None)})
