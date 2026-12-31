"""验收台（#902）：通过记在提交上、上线前核对、试用环境的隔离。不启动真的 ccim，不访问 GitHub。"""
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from types import SimpleNamespace
from unittest import mock

from ccim import console, registry, trialrun
from ccim.peers import Server

A, B = "a" * 40, "b" * 40


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        for p in (mock.patch.object(registry, "HOME", self.dir.name),
                  mock.patch.object(console.runtime, "_git", return_value=SimpleNamespace(stdout=A, returncode=0))):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.dir.cleanup)
        self.c = console.Console()
        self.c.review = [{"pr": 5, "issue": 4, "title": "一个需求", "head": A, "checks": "ok"}]
        self.c.links = {"4": {"id": "w-1", "title": "原对话"}}
        self.sent = []

    def plat(self, check_head=A):
        def go(path, body=None, timeout=60):
            self.sent.append((path, body))
            if path == "/api/dev/check":
                return {"items": [{"pr": n, "issue": 4, "title": "一个需求", "head": check_head, "problem": None} for n in body["prs"]]}
            return {}
        return mock.patch.object(console, "plat", go)


class AcceptTests(Base):
    def test_pass_belongs_to_the_commit(self):
        self.c.mark(5, A, True)
        with mock.patch.object(self.c, "services", return_value=[]):
            self.assertEqual(self.c.state()["review"][0]["passed"], "ok")
            self.c.review[0]["head"] = B
            self.assertEqual(self.c.state()["review"][0]["passed"], "changed")
        with self.assertRaises(console.Problem):       # 看的是旧的那次，不能算通过
            self.c.mark(5, A, True)

    def test_ship_needs_pass(self):
        with self.plat():
            with self.assertRaises(console.Problem):
                self.c.ship([5])
            self.assertEqual(self.sent, [])
            self.c.mark(5, A, True)
            self.c.ship([5])
        self.assertIn(("/api/dev/ship", {"prs": [5]}), self.sent)

    def test_ship_stops_when_code_changed_meanwhile(self):
        self.c.mark(5, A, True)
        with self.plat(check_head=B), self.assertRaises(console.Problem):
            self.c.ship([5])
        self.assertNotIn("/api/dev/ship", [p for p, _ in self.sent])

    def test_feedback_goes_to_chat_and_clears_pass(self):
        self.c.mark(5, A, True)
        with self.plat():
            self.c.feedback(5, "按钮点不动")
        path, body = self.sent[0]
        self.assertEqual((path, body["id"]), ("/api/chat/send", "w-1"))
        self.assertIn("按钮点不动", body["text"])
        self.assertEqual(console._load("passed.json", None), {})

    def test_focus(self):
        body = "说明\n\n验收建议\n- 看 `按钮`\n- 第二条\n  折行\n\n验证\n- 测试通过\n"
        self.assertEqual(console.focus(body), ["看 按钮", "第二条折行"])
        self.assertEqual(console.focus("## 怎么验收\n1. 打开\n2. 点一下"), ["打开", "点一下"])
        self.assertEqual(console.focus(None), [])


class TrialTests(Base):
    def test_only_known_names(self):
        for bad in ("../x", "", "main/..", "a"):
            with self.assertRaises(console.Problem):
                console.Trials.path(bad)

    def test_someone_elses_process_is_not_ours(self):
        d = console.Trials.path("7")
        os.makedirs(d)
        with open(os.path.join(d, "trial.json"), "w") as f:
            json.dump({"pid": os.getpid(), "port": 1, "head": A}, f)
        self.assertFalse(console.Trials.alive("7"))
        self.assertFalse(self.c.trials.stop("7"))

    def test_sweep_keeps_open_ones_and_main(self):
        for i in ("main", "5", "9"):
            os.makedirs(console.Trials.path(i))
        self.c.trials.sweep({"5"})
        self.assertEqual(sorted(self.c.trials.ids()), ["5", "main"])

    def test_env_drops_agent_marks(self):
        with mock.patch.dict(os.environ, {"CCIM_TOKEN": "x", "CLAUDECODE": "1", "PYTHONPATH": "/x", "KEEP_ME": "1"}):
            env = console._clean_env()
        self.assertEqual({"CCIM_TOKEN", "CLAUDECODE", "PYTHONPATH"} & set(env), set())
        self.assertEqual(env["KEEP_ME"], "1")

    def test_trial_blocks_what_touches_this_computer(self):
        for p in ("/api/dev/ship", "/api/upgrade", "/api/agent/connect", "/api/peers/code", "/api/remote/exec", "/api/fs/trash"):
            self.assertTrue(trialrun.blocked(p), p)
        for p in ("/api/chat/send", "/api/chat/new", "/api/agent/save", "/api/state", "/api/schedule/save"):
            self.assertFalse(trialrun.blocked(p), p)

    def test_guard_refuses_and_counts_use(self):
        class H:
            path, close_connection = "/api/dev/ship?x=1", False
            out, reached = None, False

            def _send(self, code, body):
                self.out = code

            def do_POST(self):
                self.reached = True
        use = trialrun.Use()
        cls = trialrun.guard(lambda pf: H, use)(None)
        h = cls()
        h.do_POST()
        self.assertEqual((h.out, h.reached), (403, False))
        h.path = "/api/chat/send"
        h.do_POST()
        self.assertTrue(h.reached)
        use.at = time.time() - 100
        self.assertGreater(use.idle(), 90)
        use.enter()
        use.at = time.time() - 100
        self.assertEqual(use.idle(), 0)


class HttpTests(Base):
    def setUp(self):
        super().setUp()
        self.s = Server(("127.0.0.1", 0), console._handler(self.c))
        threading.Thread(target=self.s.serve_forever, daemon=True).start()
        self.addCleanup(self.s.server_close)
        self.addCleanup(self.s.shutdown)

    def call(self, path, body=None, **headers):
        r = urllib.request.Request(f"http://127.0.0.1:{self.s.server_address[1]}{path}", headers=headers,
                                   data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(r, timeout=5) as x:
                return x.status
        except urllib.error.HTTPError as e:
            return e.code

    def test_who_can_call(self):
        ok = {"X-CCIM": "1"}
        with mock.patch.object(console.origin, "agent_request", return_value=False):
            self.assertEqual(self.call("/"), 200)
            self.assertEqual(self.call("/api/records"), 403)
            self.assertEqual(self.call("/api/records", **ok), 200)
            self.assertEqual(self.call("/api/records", **ok, Host="evil.example"), 403)
            self.assertEqual(self.call("/api/pass", {"pr": 5, "head": A, "on": True}, **ok), 200)
        with mock.patch.object(console.origin, "agent_request", return_value=True):
            self.assertEqual(self.call("/api/pass", {"pr": 5, "head": A, "on": False}, **ok), 403)
        self.assertIn("5", console._load("passed.json", {}))


if __name__ == "__main__":
    unittest.main()
