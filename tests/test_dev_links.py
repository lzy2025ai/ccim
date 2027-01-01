"""开发页「打开对话」开到真正在做这个需求的对话（#156 第二轮）：群聊里 @ 的 Agent 算外层对话，只是贴过链接的不能顶上。"""
import json
import os
import tempfile
import types
import unittest

from ccim import devpanel

REPO = "o/r"


def did(n, at, kind="issue"):
    return {"repo": REPO, "kind": kind, "n": n, "at": at}


class LinkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        devpanel._scan.clear()
        self.addCleanup(devpanel._scan.clear)

    def say(self, cid, n, at):
        with open(os.path.join(self.dir, cid), "a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "answer", "at": at, "text": f"见 https://github.com/{REPO}/issues/{n}"}) + "\n")

    def links(self, chats):
        dev = object.__new__(devpanel.Dev)
        logs = types.SimpleNamespace(_f=lambda cid: os.path.join(self.dir, cid))
        dev.pf = types.SimpleNamespace(chats=lambda: chats, channel=types.SimpleNamespace(logs=logs))
        return {n: v["id"] for n, v in dev._links(REPO).items()}

    def test_member_work_counts_for_the_group(self):
        """群聊里 @ 的 Agent 建的需求：开外层群聊，不开另一个早些时候贴过链接的对话。"""
        self.say("w-other", 7, 10)
        chats = {"w-other": {"agent": "b"}, "w-group": {}, "m-w-group-a": {"agent": "a", "mention_of": "w-group", "issues": [did(7, 50)]}}
        self.assertEqual(self.links(chats), {7: "w-group"})

    def test_side_chat_counts_for_its_main_chat(self):
        chats = {"w-main": {"agent": "a"}, "w-side": {"side_of": "w-main", "issues": [did(7, 5)]}}
        self.assertEqual(self.links(chats), {7: "w-main"})

    def test_earliest_recorded_wins(self):
        chats = {"w-late": {"issues": [did(7, 90)]}, "w-group": {}, "m-1": {"mention_of": "w-group", "issues": [did(7, 20)]}}
        self.assertEqual(self.links(chats), {7: "w-group"})

    def test_mention_only_used_when_nothing_recorded(self):
        self.say("w-b", 7, 30)
        self.say("w-a", 7, 20)
        self.assertEqual(self.links({"w-b": {}, "w-a": {}}), {7: "w-a"})

    def test_deleted_chat_is_not_replaced_by_a_mention(self):
        self.say("w-other", 7, 10)
        chats = {"w-other": {}, "m-1": {"mention_of": "w-gone", "issues": [did(7, 50)]}}
        self.assertEqual(self.links(chats), {})

    def test_other_repo_and_pr_records_ignored(self):
        chats = {"w-a": {"issues": [did(7, 1, "pr"), dict(did(8, 1), repo="x/y")]}}
        self.assertEqual(self.links(chats), {})


if __name__ == "__main__":
    unittest.main()
