"""只 @ 了这个对话本来的 Agent：当普通消息发给它，不报「找不到要 @ 的 Agent」（#811）。"""
import unittest
from types import SimpleNamespace
from unittest import mock

from ccim import platform


class MentionOwnAgentTests(unittest.TestCase):
    def _run(self, to):
        calls = []
        pf = SimpleNamespace(meta=lambda cid: {"agent": "aib", "members": ["cai"]}, call=lambda f, *a, **k: f(*a, **k),
                             run=lambda coro: calls.append(("mention", coro)) or {"id": "r1"},
                             mentions=SimpleNamespace(send=lambda cid, text, to, files, **k: ("send", to, k["call_main"])))
        with mock.patch.object(platform, "check_message"), \
             mock.patch.object(platform, "diary_of", return_value=None), \
             mock.patch.object(platform, "todo_of", return_value=None), \
             mock.patch.object(platform.people, "me", return_value=None), \
             mock.patch.object(platform.people, "visible_map", return_value={}), \
             mock.patch.object(platform, "send", side_effect=lambda pf, cid, text, files, **k: calls.append(("send", k)) or {"ok": True}):
            out = platform.mention(pf, "w-1", "那你处理下", to, [])
        return out, calls

    def test_only_own_agent_goes_as_plain_message(self):
        out, calls = self._run(["aib"])
        self.assertEqual(out, {"ok": True})
        self.assertEqual(calls[0][0], "send")
        self.assertFalse(calls[0][1]["call"])

    def test_call_main_alongside_members(self):
        out, calls = self._run(["aib", "cai"])
        self.assertEqual(calls[0], ("mention", ("send", ["cai"], True)))
        _, calls = self._run(["cai"])
        self.assertEqual(calls[0], ("mention", ("send", ["cai"], False)))


if __name__ == "__main__":
    unittest.main()
