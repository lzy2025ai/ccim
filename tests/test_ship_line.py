"""上线队列（#1104）：正在上线时再点的排到后面，逐个合并，全部合好后只更新一次。"""
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

from ccim import devpanel, drain, registry, runtime


class LineTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.posts, self.live = [], False
        ps = [patch.object(runtime, "_stable", lambda: t.name), patch.object(runtime, "_repo", lambda: "/repo"),
              patch.object(runtime, "_git", lambda *a: types.SimpleNamespace(stdout="sha\n", returncode=0 if self.live else 1)),
              patch.object(runtime, "needs_restart", lambda *a, **k: True),
              patch.object(runtime, "post_note", lambda *a: self.posts.append(a)),
              patch.object(devpanel, "_repo", lambda: "o/ccim"),
              patch.object(devpanel, "_run", self.git), patch.object(registry, "HOME", t.name)]
        for p in ps:
            p.start()
            self.addCleanup(p.stop)
        self.stacked, self.problem, self.merged_already = set(), {}, set()   # stacked：(下面的, 上面的)
        self.merges, self.updates, self.gate, self.started = [], [], None, threading.Event()
        self.d = self.dev()

    def dev(self):
        d = object.__new__(devpanel.Dev)
        d.cache, d.at, d.job, d.started, d.caller = {"review": [{"pr": n, "issue": n + 100, "title": f"需求{n}"} for n in range(1, 9)]}, 0, None, "old", None
        d.pf = types.SimpleNamespace(home="/plat")
        d._publish = d.refresh = lambda *a, **k: None
        d._links, d._watch_deploy, d.check, d._merge = lambda r: {}, lambda *a: None, self.check, self.merge
        d._enqueue = lambda done: self.updates.append(list(done))
        return d

    def git(self, cmd, **k):
        a, b = cmd[-2:]                       # merge-base --is-ancestor h1 h2
        return types.SimpleNamespace(returncode=0 if (int(a[1:]), int(b[1:])) in self.stacked else 1, stdout="", stderr="")

    def check(self, prs):
        return {"merged": [n for n in prs if n in self.merged_already], "items": [
            {"pr": n, "issue": n + 100, "title": f"需求{n}", "branch": f"b{n}", "head": f"h{n}", "after": [], "problem": self.problem.get(n)}
            for n in prs if n not in self.merged_already]}

    def merge(self, it, tag, heads, line=None):
        self.d._set(line, state="test")
        self.merges.append((it["pr"], list(it["after"])))
        if self.gate and it["pr"] == 1:
            self.started.set()
            self.gate.wait(5)
        if it["pr"] == 7:
            raise RuntimeError("检查没通过")

    def done(self):
        end = time.time() + 5
        while (self.d.job or {}).get("state") == "running" and time.time() < end:
            time.sleep(0.01)
        self.assertNotEqual(self.d.job["state"], "running")

    def states(self):
        return {x["pr"]: x["state"] for x in self.d.line_view()}

    def hold_first(self, *more):
        """1 正在合的时候再点 more。"""
        self.gate = threading.Event()
        out = [self.d.ship([1])]
        self.assertTrue(self.started.wait(5))
        return out + [self.d.ship([n]) for n in more]

    def test_second_click_queues_and_updates_once(self):
        r = self.hold_first(2, 3)
        self.assertEqual([x["ahead"] for x in r], [0, 1, 2])
        self.assertEqual(self.states(), {1: "test", 2: "wait", 3: "wait"})
        self.assertEqual({k: v for k, v in self.d.pr_states().items() if k in "123"}, {"1": "going", "2": "line", "3": "line"})
        self.gate.set()
        self.done()
        self.assertEqual([n for n, _ in self.merges], [1, 2, 3])
        self.assertEqual(self.updates, [["#101", "#102", "#103"]])
        self.assertEqual(self.d.job["note"], "#101、#102、#103 已上线，这台 Mac 等手头的对话做完再重启生效")
        self.assertFalse(any(x["live"] for x in self.d.line_view()))

    def test_same_pr_not_queued_twice(self):
        self.hold_first(2, 2, 1)
        self.gate.set()
        self.done()
        self.assertEqual([n for n, _ in self.merges], [1, 2])

    def test_one_fails_others_go_on(self):
        self.hold_first(7, 3)
        self.gate.set()
        self.done()
        self.assertEqual(self.updates, [["#101", "#103"]])
        self.assertEqual([(m["tag"], m["why"]) for m in self.d.job["missed"]], [("#107", "检查没通过")])
        self.assertEqual(self.states()[7], "missed")

    def test_only_failure_reports_reason(self):
        self.problem[2] = "还是草稿"
        self.d.ship([2])
        self.done()
        self.assertEqual((self.d.job["state"], self.d.job["error"], self.updates), ("failed", "还是草稿", []))

    def test_cancel(self):
        self.hold_first(2, 3)
        self.d.unship(2)
        with self.assertRaises(ValueError):
            self.d.unship(1)
        self.gate.set()
        self.done()
        self.assertEqual([n for n, _ in self.merges], [1, 3])

    def test_cancel_inside_one_batch(self):
        """一次点了几个，前面的在合时取消后面的。"""
        self.gate = threading.Event()
        self.d.ship([1, 2, 3])
        self.started.wait(5)
        self.d.unship(2)
        self.gate.set()
        self.done()
        self.assertEqual([n for n, _ in self.merges], [1, 3])
        self.assertNotIn(2, self.states())

    def test_stacked_on_earlier_click(self):
        """后点的叠在先点的后面：直接比会显得冲突，照先点的那个对齐；先点的没合上就跟着跳过。"""
        self.stacked, self.problem[2] = {(1, 2), (7, 8)}, devpanel.CONFLICT
        self.hold_first(2, 7, 8)
        self.gate.set()
        self.done()
        self.assertEqual(self.merges, [(1, []), (2, [1]), (7, [])])
        self.assertIn("叠在没合上的 #7 后面", next(x["why"] for x in self.d.line_view() if x["pr"] == 8))

    def test_resume_after_restart(self):
        """做到一半平台重启了：新进程接着做，已经合进去的认出来，不再合一遍。"""
        self.d.job = {"kind": "ship", "state": "running"}
        self.d.ship([1])
        self.d.ship([2])
        self.d._take()                        # 1 正在做
        self.merged_already.add(1)
        self.d = self.dev()
        self.assertEqual(self.states(), {1: "sync", 2: "wait"})
        with patch.object(devpanel, "load_deploy", lambda: None):
            self.d._tick()
        self.done()
        self.assertEqual([n for n, _ in self.merges], [2])
        self.assertEqual(self.updates, [["#101", "#102"]])

    def test_waits_for_restart(self):
        """平台正要重启时点的先排着。"""
        g = drain.Gate("/plat")
        self.addCleanup(drain.GATES.pop, "/plat")
        g.phase = "hold"
        self.d.ship([1])
        self.assertIsNone(self.d.job)
        self.assertEqual(self.states(), {1: "wait"})
        g.phase = None
        self.d._kick()
        self.done()
        self.assertEqual(self.states(), {1: "merged"})

    def test_restart_wait_while_line_goes_on(self):
        self.hold_first(2)
        self.d._note("50", state="ship", wait=True, sha="s", issue=50, pr=5, chat={"id": "c5"})
        w = self.d.restart_wait()
        self.assertEqual((w["phase"], w["more"], w["chats"]), ("line", 2, ["c5"]))
        self.gate.set()
        self.done()

    def test_tells_every_chat_when_live(self):
        """几个对话的上线合成一次重启：重启说明发给最后一个，其余的生效后各说一声。"""
        self.gate = threading.Event()
        self.d.ship([1], {"process": "/p", "chat": "a"})
        self.started.wait(5)
        self.d.ship([2], {"process": "/p", "chat": "b"})
        self.gate.set()
        self.done()
        self.assertEqual(self.d.caller["chat"], "b")
        self.d._live_tick()
        self.assertEqual(self.posts, [])
        self.live = True                      # 重启好了，跑的代码包含这次合并
        self.d._live_tick()
        self.d._live_tick()
        self.assertEqual(self.posts, [("/p", "a", "已上线 #101。")])
        self.assertTrue(all(x["live"] for x in self.d.line_view()))

    def test_update_refused_while_shipping(self):
        self.hold_first()
        with self.assertRaises(ValueError) as cm:
            self.d.update()
        self.assertIn("一起更新", str(cm.exception))
        self.gate.set()
        self.done()

    def test_revert_queues(self):
        self.d._note("150", state="ship", wait=False, issue=150, pr=50, title="x")
        did = []

        def rv(note):
            did.append((note["pr"], note["again"]))
            self.d._set(note, state="merged")
        self.d._revert = rv
        self.hold_first()
        self.assertEqual(self.d.revert("150")["ahead"], 1)
        self.gate.set()
        self.done()
        self.assertEqual(did, [(50, False)])
        self.assertEqual(self.updates, [["#101", "撤回 #150"]])
        self.assertIn("#101 已上线，已撤回 #150", self.d.job["note"])


if __name__ == "__main__":
    unittest.main()
