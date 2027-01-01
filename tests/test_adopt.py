"""老对话归给第一条 @ 的 Agent（#1124 第三轮）：只有它答过的才转，会话、记录接得上，没改成的下次接着改。"""
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from ccim import adopt, registry
from tests import test_side_mention as base


class AdoptTests(unittest.TestCase):
    setUp = base.SideMentionTests.setUp

    def old(self, aid=None, temp=None, **sub):
        """以前开的：临时对话里 @ 了 aid，两问两答，中间发过一个文件。"""
        pf, aid = self.pf, aid or self.helper
        cid = pf.call(pf.new_chat, temp={"base": "claude", "model": "opus", **(temp or {})}, title="修列表")
        sid = f"m-{cid}-{aid}"
        logs = pf.channel.logs
        for n, (t, text) in enumerate(((100, "改好了"), (200, "改好了")), 1):
            logs.append(cid, {"type": "user", "id": f"u{n}", "text": f"第{n}句", "files": [], "to": [aid], "at": t})
            logs.append(cid, {"type": "mention", "id": f"u{n}:{aid}", "msg": f"u{n}", "agent": aid, "chat": sid, "state": "queued", "at": t + 1})
            logs.append(cid, {"type": "file", "path": "/x.png", "name": "x.png", "sub": sid, "at": t + 20})
            logs.append(cid, {"type": "mention", "id": f"u{n}:{aid}", "agent": aid, "state": "done", "text": text, "steps": ["读"], "done_at": t + 50, "at": t + 50})
            logs.append(sid, {"type": "answer", "text": text, "state": "done", "fork": {"sid": "s-1", "at": f"n{n}"}, "prompt": f"p{n}", "at": t + 49})
        chats = pf.chats()
        chats[cid].update(ctx_upto={aid: 200}, member_ctx={aid: {}}, perm="free", session_id="base-sid")
        chats[sid] = {"type": "p2p", "agent": aid, "mention_of": cid, "session_id": "s-1", "cwd": None, "model": "sonnet", "ctx": {"used": 5}, **sub}
        pf.store.write(chats)
        return cid

    def rows(self, cid):
        return self.pf.channel.logs.read(cid)

    def run_it(self):
        return self.pf.call(adopt.run, self.pf)

    def test_becomes_its_chat(self):
        pf = self.pf
        cid = self.old()
        kid = pf.call(pf.new_chat, temp={"base": "claude"}, parent=cid)
        chats = pf.chats()
        chats[kid]["fork_row"] = 201          # 从第二条回答分叉出去的
        pf.store.write(chats)
        before = pf.channel.logs._f(cid)
        raw = Path(before).read_text("utf-8")
        self.assertEqual(self.run_it(), 1)
        m = pf.chats()[cid]
        self.assertEqual((m["agent"], m["via_chats"], m["session_id"], m["model"], m["perm"]), (self.helper, True, "s-1", "sonnet", "free"))
        for k in ("temp", "ctx_upto", "member_ctx"):
            self.assertNotIn(k, m)
        rs = self.rows(cid)
        self.assertEqual([(r["type"], r["at"]) for r in rs], [("user", 100), ("file", 120), ("answer", 150), ("user", 200), ("file", 220), ("answer", 250)])
        self.assertFalse([r for r in rs if r.get("to") or r.get("sub")])
        self.assertEqual([(r["fork"]["at"], r["prompt"], r["steps"]) for r in rs if r["type"] == "answer"], [("n1", "p1", ["读"]), ("n2", "p2", ["读"])])   # 两句一样的回答也对得上
        self.assertEqual(pf.chats()[kid]["fork_row"], 250)
        self.assertEqual(pf.mentions.unseen(cid), "")              # 以前的话不会又当成新内容带给它
        v = pf.chat_view(cid)
        self.assertEqual((v["agent"], v["temp"], v["last_by"]), (self.helper, False, None))
        self.assertIn(cid, [r["id"] for r in pf.chat_page()["rows"]])
        self.assertEqual([r["id"] for r in pf.chat_page(q="修列表")["rows"]].count(cid), 1)
        d = adopt._dir(pf)
        self.assertEqual(Path(d, cid + ".jsonl").read_text("utf-8"), raw)   # 备份和原来一字不差
        self.assertEqual(json.loads(Path(d, cid + ".json").read_text("utf-8"))["chat"]["temp"]["model"], "opus")
        self.assertEqual(self.run_it(), 0)

    def test_left_alone(self):
        pf = self.pf
        logs = pf.channel.logs
        both, other, app, far, copy = self.old(), self.old(), self.old(temp={"app": {"id": "x", "name": "X"}}), self.old(aid="gone"), self.old(work_root="/r")
        logs.append(both, {"type": "user", "id": "u9", "text": "问底座"})
        logs.append(both, {"type": "answer", "text": "底座答的"})
        logs.append(other, {"type": "user", "id": "u9", "text": "问别人", "to": [self.member]})
        logs.append(other, {"type": "mention", "id": "u9:b", "msg": "u9", "agent": self.member, "state": "done", "text": "好"})
        old = {c: (self.rows(c), pf.chats()[c]) for c in (both, other, app, far, copy)}
        self.assertEqual(self.run_it(), 0)
        for c, v in old.items():
            self.assertEqual((self.rows(c), pf.chats()[c]), v)

    def test_only_chats_from_before(self):
        self.assertEqual(self.run_it(), 0)
        cid = self.old()                                            # 之后开的（安卓、/worktree）不动
        self.assertEqual(self.run_it(), 0)
        self.assertIn("temp", self.pf.chats()[cid])

    def test_busy_waits_for_next_start(self):
        pf = self.pf
        cid, cut = self.old(), self.old()
        pf.channel.logs.append(cid, {"type": "user", "id": "u3", "text": "再改", "to": [self.helper], "at": 300})
        pf.channel.logs.append(cid, {"type": "mention", "id": f"u3:{self.helper}", "msg": "u3", "agent": self.helper, "state": "queued", "at": 301})
        registry.write_state(pf.home, restart_cut={"chats": [f"m-{cut}-{self.helper}"]})
        self.assertEqual(self.run_it(), 0)
        pf.channel.logs.append(cid, {"type": "mention", "id": f"u3:{self.helper}", "agent": self.helper, "state": "done", "text": "好", "done_at": 350})
        registry.write_state(pf.home, restart_cut=None)
        self.assertEqual(self.run_it(), 2)
        self.assertEqual([r["type"] for r in self.rows(cid)][-2:], ["user", "answer"])

    def test_retry_keeps_what_was_said_since(self):
        pf = self.pf
        bad, good = self.old(), self.old()
        real = pf.channel.logs.replace
        with patch.object(pf.channel.logs, "replace", lambda c, r: (_ for _ in ()).throw(OSError("满了")) if c == bad else real(c, r)), \
                self.assertLogs("ccim.adopt", "ERROR"):
            self.run_it()
        self.assertEqual(self.rows(good)[2]["type"], "answer")
        self.assertEqual(registry.read_state(pf.home)[adopt.KEY]["todo"], [bad])
        pf.channel.logs.append(bad, {"type": "user", "id": "u8", "text": "新说的", "to": [self.member], "at": 900})
        self.run_it()
        self.assertEqual([r["type"] for r in self.rows(bad)], ["user", "file", "answer", "user", "file", "answer", "user"])
        self.assertEqual(self.rows(bad)[-1]["to"], [self.member])   # 转完以后 @ 的别人不动
        self.assertEqual(registry.read_state(pf.home)[adopt.KEY]["todo"], [])


if __name__ == "__main__":
    unittest.main()
