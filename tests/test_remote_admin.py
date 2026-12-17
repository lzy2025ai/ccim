"""在别的 Linux 电脑上执行管理员命令要用户批准（#839）。"""
import asyncio
import json
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ccim import registry, remote

PEER = {"X-From-Peer": "1"}


class TargetSide(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = mock.patch.object(registry, "HOME", self.tmp.name)
        self.home.start()
        remote.set_allow(True)

    def tearDown(self):
        self.home.stop()
        self.tmp.cleanup()

    def test_linux_refuses_direct_sudo(self):
        with mock.patch.object(sys, "platform", "linux"):
            for cmd in ("sudo id", "cd /tmp && sudo -n cat /etc/shadow", "echo hi; su -c id"):
                with self.assertRaises(remote.Problem) as e:
                    remote.execute({"command": cmd}, PEER)
                self.assertIn("admin", str(e.exception))
            with self.assertRaises(remote.Problem):
                remote.execute({"command": "sudo id", "background": True}, PEER)
            r = remote.execute({"command": "echo pseudo"}, PEER)   # 不是提权命令照常执行
            self.assertEqual(r["stdout"], "pseudo\n")

    def test_admin_runs_with_sudo_n(self):
        seen = {}

        class P:
            returncode, pid = 0, 1

            def __init__(self, argv, **kw):
                seen["argv"] = argv

            def communicate(self, timeout=None):
                return b"root\n", b""

        with mock.patch.object(sys, "platform", "linux"), mock.patch.object(remote.subprocess, "Popen", P), \
                mock.patch.object(remote.shutil, "which", lambda n: "/usr/bin/sudo"):
            r = remote.execute({"command": "id -un", "admin": True}, PEER)
            self.assertEqual(seen["argv"], ["/usr/bin/sudo", "-n", "--", "/bin/sh", "-c", "id -un"])
            self.assertEqual(r["stdout"], "root\n")
            with self.assertRaises(remote.Problem):
                remote.execute({"command": "id", "admin": True, "background": True}, PEER)
        self.assertTrue([x for x in remote.info()["log"] if x.get("admin")])

    def test_admin_only_on_linux(self):
        with mock.patch.object(sys, "platform", "darwin"):
            with self.assertRaises(remote.Problem):
                remote.execute({"command": "id", "admin": True}, PEER)
            self.assertEqual(remote.execute({"command": "echo ok"}, PEER)["code"], 0)


class AskingSide(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = mock.patch.object(registry, "HOME", self.tmp.name)
        self.home.start()

    def tearDown(self):
        self.home.stop()
        self.tmp.cleanup()

    def tool(self, os_kind="linux", admin_ok=True, answer=True):
        from ccim import admin, session
        self.sent, self.asked = [], []

        def forward(mid, method, path, body, headers):
            self.sent.append(json.loads(body))
            return 200, "application/json", json.dumps({"code": 0, "stdout": "root\n", "stderr": "", "files": []}).encode()

        async def approve(chat, command, reason):
            self.asked.append((command, reason))
            return answer

        self.patch = mock.patch.object(admin, "_approve", approve)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        peers = SimpleNamespace(me={"id": "m1", "name": "Pro"}, forward=forward,
                                machines=lambda own=False: [{"id": "m1", "name": "Pro", "me": True},
                                                            {"id": "m2", "name": "服务器", "me": False, "os": os_kind}])
        chat = SimpleNamespace(b=SimpleNamespace(entry={}, path=self.tmp.name))
        return session._remote_tools(chat, SimpleNamespace(peers=peers), admin_ok)[0]

    def run_(self, t, **a):
        return asyncio.run(t.handler(dict({"machine": "服务器", "command": "sudo cat /var/log/auth.log", "admin": True,
                                           "reason": "查登录日志"}, **a)))

    def test_approved_goes_with_admin(self):
        res = self.run_(self.tool())
        self.assertNotIn("is_error", res)
        self.assertEqual(self.asked, [("cat /var/log/auth.log", "在「服务器」上：查登录日志")])
        self.assertEqual((self.sent[0]["command"], self.sent[0]["admin"]), ("cat /var/log/auth.log", True))

    def test_refused_not_sent(self):
        res = self.run_(self.tool(answer=False))
        self.assertTrue(res.get("is_error"))
        self.assertEqual(self.sent, [])

    def test_not_allowed_here_or_wrong_target(self):
        for kw in ({"admin_ok": False}, {"os_kind": "mac"}):
            res = self.run_(self.tool(**kw))
            self.assertTrue(res.get("is_error"))
            self.assertEqual((self.sent, self.asked), ([], []))
        res = self.run_(self.tool(), background=True)
        self.assertTrue(res.get("is_error"))
        self.assertEqual(self.asked, [])


if __name__ == "__main__":
    unittest.main()
