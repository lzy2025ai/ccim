"""定时任务的运行对话删掉后，留下的会话不冒成「终端」对话，也不挤掉真正的终端对话（#1060）。不跑真实对话。"""
import json
import os
import unittest
import uuid

from ccim import platform
from tests import test_sched_fresh as fresh


class SchedTerminalTests(unittest.TestCase):
    setUp = fresh.FreshTests.setUp

    def session(self, cwd, text, at):
        """按 Claude Code 的样子写一个会话文件，返回会话编号。"""
        from claude_agent_sdk._internal import sessions as sdk
        d = sdk._get_projects_dir() / sdk._sanitize_path(sdk._canonicalize_path(cwd))
        self.assertTrue(str(d).startswith(os.path.realpath(os.environ["HOME"])), d)     # 不碰真实主目录
        d.mkdir(parents=True, exist_ok=True)
        sid = str(uuid.uuid4())
        p = d / f"{sid}.jsonl"
        p.write_text(json.dumps({"type": "user", "uuid": str(uuid.uuid4()), "sessionId": sid, "cwd": cwd,
                                 "timestamp": "2027-01-01T00:00:00Z", "message": {"role": "user", "content": text}},
                                ensure_ascii=False) + "\n")
        os.utime(p, (at, at))
        return sid

    def test_runs_not_listed_as_terminal(self):
        pf = self.pf
        aid = pf.chats()[self.cid]["agent"]
        cwd = platform.agents.cwd(dict(platform.agents.get(aid), id=aid))
        term = self.session(cwd, "看看这个报错", 1000)
        for i in range(120):
            self.session(cwd, "[定时任务「看消息」] 看看有没有新消息", 2000 + i)
        platform._TERM.clear()
        sids = {r["sid"] for r in pf.call(pf.external_chats, aid, True) if r["source"] == "终端"}
        self.assertEqual(sids, {term})                    # 120 个更新的运行既不列出来，也没把它挤掉

    def test_prompt_prefix_is_recognized(self):
        """真跑一次：交给会话的提示词开头要认得出来，改了开头这里会失败。"""
        pf = self.pf
        sid = pf.call(pf.schedules.save, None, {"name": "看消息", "prompt": "看看", "freq": "every", "every": 60,
                                                "target": {"kind": "chat", "id": self.cid}, "quiet": True})["id"]
        self.run_task(sid)
        got = [c.got[0] for c in fresh.FakeChat.made.values()][-1]
        self.assertTrue(platform.own_session(type("X", (), {"first_prompt": got})))

    run_task = fresh.FreshTests.run_task


if __name__ == "__main__":
    unittest.main()
