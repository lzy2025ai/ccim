"""Codex 对话从任意一条答完的回答分叉（#1018）：按轮次编号截到那一轮，以前没记轮次的按内容找；执行中也能分。不跑真实 Codex。"""
import asyncio
import json
import os
import stat
import sys
import time
import unittest

from ccim import codex, history
from ccim.platform import Problem
from tests import test_fork_marks as base


def rollout(sid, turns):
    d = os.path.expanduser("~/.codex/sessions/2026/12/30")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f"rollout-2026-12-30T00-00-00-{sid}.jsonl"), "w") as f:
        f.write(json.dumps({"type": "session_meta", "payload": {"id": sid}}) + "\n")
        for tid, said in turns:
            f.write(json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": tid}}) + "\n")
            f.write(json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": tid,
                                                                  "last_agent_message": said}}, ensure_ascii=False) + "\n")


class CodexForkTests(base.ForkMarkTests):
    def codex_chat(self, rows, busy=False):
        cid = self.pf.call(self.pf.new_chat, temp={"base": "codex"})
        at = time.time() - 600
        for i, r in enumerate(rows):
            self.pf.channel.logs.append(cid, {"at": at + i, **r})
        chats = self.pf.chats()
        chats[cid].update(codex_session_id="T", busy=busy)
        self.pf.store.write(chats)
        return cid

    def rows(self, with_turn=True):
        out = []
        for n, (q, a) in enumerate((("第一问", "第一个回答，内容足够长可以按内容认出来"), ("第二问", "第二个回答，也写得足够长一些"),
                                    ("第三问", "第三个回答"))):
            out.append({"type": "user", "id": f"u{n}", "text": q})
            out.append({"type": "answer", "text": a, "state": "done",
                        **({"fork": {"sid": "T", "at": f"turn-{n}"}} if with_turn else {})})
        return out

    def test_turns_in_rollout(self):
        rollout("T", [("turn-0", "第一个回答，内容足够长可以按内容认出来"),
                      ("turn-1", "第二个回答，也写得足够长一些\n\n[发送文件] /tmp/a.png")])
        self.assertEqual(history.codex_last_turn("T"), "turn-1")
        self.assertEqual(history.codex_turn_of("T", "第一个回答，内容足够长可以按内容认出来"), "turn-0")
        self.assertEqual(history.codex_turn_of("T", "第二个回答，也写得足够长一些"), "turn-1")   # 去掉了发文件那行
        self.assertIsNone(history.codex_turn_of("T", "没有这句"))
        self.assertIsNone(history.codex_last_turn("没有这个对话"))

    def test_fork_middle_answer(self):
        cid = self.codex_chat(self.rows())
        new = self.pf.fork_chat(cid, 3)["id"]
        m = self.pf.meta(new)
        self.assertEqual((m["fork_from"], m["fork_at"]), ("T", "turn-1"))
        self.assertEqual(len(self.pf.channel.logs.read(new)), 4)

    def test_last_answer_still_whole(self):
        cid = self.codex_chat(self.rows())
        m = self.pf.meta(self.pf.fork_chat(cid, 5)["id"])
        self.assertEqual(m["fork_from"], "T")
        self.assertFalse(m.get("fork_at"))

    def test_fork_while_busy(self):
        cid = self.codex_chat(self.rows(), busy=True)
        m = self.pf.meta(self.pf.fork_chat(cid, 5)["id"])
        self.assertEqual(m["fork_at"], "turn-2")             # 正在写的那一轮不带过去

    def test_old_answers_found_by_text(self):
        rollout("T", [("turn-0", "第一个回答，内容足够长可以按内容认出来"), ("turn-1", "第二个回答，也写得足够长一些")])
        cid = self.codex_chat(self.rows(with_turn=False), busy=True)
        self.assertEqual(self.pf.meta(self.pf.fork_chat(cid, 1)["id"])["fork_at"], "turn-0")
        with self.assertRaises(Problem):                      # 会话记录里找不到这一轮
            self.pf.fork_chat(cid, 5)

    def test_side_chat_while_busy(self):
        cid = self.codex_chat(self.rows(), busy=True)
        s = self.pf.run(self.pf.side_chat(cid))
        m = self.pf.meta(s)
        self.assertEqual((m["fork_from"], m["fork_at"], m["side_upto"]), ("T", "turn-2", 6))


FAKE = r'''
import json, sys
log = open(sys.argv[0] + ".log", "a")
log.write(" ".join(sys.argv[1:]) + "\n")
for line in sys.stdin:
    msg = json.loads(line)
    log.write(line); log.flush()
    if msg.get("method") == "initialize":
        print(json.dumps({"id": msg["id"], "result": {}}), flush=True)
    elif msg.get("method") == "thread/fork":
        print(json.dumps({"method": "thread/started", "params": {}}), flush=True)
        p = msg["params"]
        if p["lastTurnId"] == "bad":
            print(json.dumps({"id": msg["id"], "error": {"message": "no such turn"}}), flush=True)
        else:
            print(json.dumps({"id": msg["id"], "result": {"thread": {"id": "NEW-" + p["threadId"] + "-" + p["lastTurnId"]}}}), flush=True)
'''


class ForkThreadTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.exe = os.path.join(self.tmp.name, "codex")
        with open(self.exe, "w") as f:
            f.write(f"#!{sys.executable}\n{FAKE}")
        os.chmod(self.exe, os.stat(self.exe).st_mode | stat.S_IEXEC)

    def fork(self, turn):
        return asyncio.run(codex.fork_thread(self.exe, "T", turn, dict(os.environ), self.tmp.name))

    def test_fork_through_turn(self):
        self.assertEqual(self.fork("turn-1"), "NEW-T-turn-1")
        with open(self.exe + ".log") as f:
            log = f.read()
        self.assertIn("app-server", log)
        self.assertIn('"lastTurnId": "turn-1"', log)

    def test_error_raised(self):
        with self.assertRaisesRegex(RuntimeError, "no such turn"):
            self.fork("bad")


if __name__ == "__main__":
    unittest.main()
