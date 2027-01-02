"""侧边对话多标签和两边互相知道对方在做什么（#476）。不跑真实对话。"""
import os
import unittest
from unittest.mock import patch

from ccim import agents, session
from tests import test_side_mention as base


class SideTabsTests(base.SideMentionTests):                          # 只借它的 setUp

    def test_many_sides_close_reopen_delete(self):
        pf = self.pf
        main = self.group()
        a = pf.run(pf.side_chat(main))
        self.assertEqual(pf.run(pf.side_chat(main)), a)            # 不带 fresh：接着用开着的
        b = pf.run(pf.side_chat(main, fresh=True))
        self.assertNotEqual(a, b)
        self.assertEqual([r["id"] for r in pf.sides(main)["open"]], [a, b])   # 以前的不删
        self.assertNotIn("title", pf.chats()[b])                    # 标题等第一句提问
        pf.channel.logs.append(b, {"type": "user", "id": "u9", "text": "> 引用\n这里为什么报错"})
        pf.channel.logs.append(b, {"type": "answer", "text": "因为……"})
        pf.run(pf.side_close(b))
        s = pf.sides(main)
        self.assertEqual([r["id"] for r in s["open"]], [a])
        self.assertEqual([r["id"] for r in s["closed"]], [b])
        self.assertEqual(pf.run(pf.side_close(a)), {"dropped": True})   # 没说过话的直接删
        self.assertNotIn(a, pf.chats())
        pf.run(pf.side_close(b, closed=False))
        self.assertEqual([r["id"] for r in pf.sides(main)["open"]], [b])
        pf.run(pf.delete_chat(main))
        self.assertNotIn(b, pf.chats())                             # 跟着主对话删

    def test_member_sub_chat_can_open_side(self):            # 群成员的子对话也能开侧边对话（#503）
        pf = self.pf
        main = self.group()
        pf.run(pf.mentions.send(main, "配个图", [self.helper]))
        sub = f"m-{main}-{self.helper}"
        self.assertEqual(pf.chats()[sub].get("mention_of"), main)
        pf.channel.logs.append(sub, {"type": "user", "id": "u8", "text": "配个图"})
        pf.channel.logs.append(sub, {"type": "answer", "text": "配图用落叶"})
        s = pf.run(pf.side_chat(sub))
        self.assertEqual(pf.chats()[s].get("side_of"), sub)
        self.assertIn("配图用落叶", pf._side_ctx(s, pf.chats()[s]))   # 带上子对话的进展
        side = pf.run(pf.side_chat(main))                         # 侧边对话里 @ 出去的子对话不能再开
        pf.run(pf.mentions.send(side, "看看", [self.helper]))
        with self.assertRaises(Exception):
            pf.run(pf.side_chat(f"m-{side}-{self.helper}"))

    def test_sides_mark_on_main(self):                       # 主对话那一行标出侧边对话的动静（#1178）
        pf = self.pf
        main = self.group()
        mark = lambda: pf.chat_view(main).get("sides")
        self.assertIsNone(mark())
        s = pf.run(pf.side_chat(main))
        self.assertIsNone(mark())                                # 开了还没说过话的不算
        later = pf.chats()[s]["seen_at"] + 10
        pf.channel.logs.append(s, {"type": "user", "id": "u9", "text": "查一下", "at": later})
        chats = pf.chats(); chats[s].update(title="查一下", busy=True); pf.store.write(chats)
        self.assertEqual(mark(), {"n": 1, "busy": 1, "new": 0, "ask": []})
        pf.run(pf.side_close(s))                                  # 干活时关掉：还在标签里，做完有新回答也会提醒
        pf.channel.logs.append(s, {"type": "answer", "text": "查好了", "state": "done", "at": later + 1})
        chats = pf.chats(); chats[s]["busy"] = False; pf.store.write(chats)
        self.assertEqual(mark(), {"n": 1, "busy": 0, "new": 1, "ask": []})
        r = pf.sides(main)
        self.assertEqual([(x["id"], x["state"]) for x in r["open"]], [(s, "new")])
        row = pf.rows.row(main)["row"]
        self.assertEqual(row["sides"]["new"], 1)
        with patch("ccim.platform.time.time", return_value=later + 5):
            pf.call(pf.people_seen, s, None)                      # 看过了：标记消失，关掉的回到历史
        self.assertIn(main, pf.rows.pending)                      # 主对话那一行会重推
        self.assertIsNone(mark())
        self.assertEqual([x["id"] for x in pf.sides(main)["closed"]], [s])
        pf.run(pf.side_close(s, closed=False))
        pf.channel.logs.append(s, {"type": "card", "id": "k1", "buttons": [{"text": "允许"}], "at": later + 6})
        self.assertEqual(mark()["ask"], [{"id": s, "title": "查一下"}])

    def test_open_the_one_with_news_first(self):
        from ccim.platform import sides_of
        pf = self.pf
        main = self.group()
        a, b = pf.run(pf.side_chat(main)), pf.run(pf.side_chat(main, fresh=True))
        for c in (a, b):
            pf.channel.logs.append(c, {"type": "user", "id": "u", "text": "问", "at": 1})
        self.assertEqual(sides_of(pf, main)["cur"], b)
        pf.channel.logs.append(a, {"type": "answer", "text": "好", "state": "done", "at": pf.chats()[a]["seen_at"] + 10})
        self.assertEqual(sides_of(pf, main)["cur"], a)

    def test_old_sides_count_as_seen(self):
        pf = self.pf
        main = self.group()
        s = pf.run(pf.side_chat(main))
        chats = pf.chats(); del chats[s]["seen_at"]; pf.store.write(chats)
        pf.channel.logs.append(s, {"type": "user", "id": "u", "text": "问", "at": 1})
        pf.channel.logs.append(s, {"type": "answer", "text": "好", "state": "done", "at": 2})
        pf._sides_seen_init()
        self.assertEqual(pf.chat_view(main)["sides"]["new"], 0)
        seen = pf.chats()[s]["seen_at"]
        pf._sides_seen_init()
        self.assertEqual(pf.chats()[s]["seen_at"], seen)          # 之后没看过的不会被重启抹掉

    def test_side_out(self):                                 # 转为独立对话（#1157）
        pf = self.pf
        main = self.group()
        s = pf.run(pf.side_chat(main))
        with self.assertRaises(Exception):                       # 还没聊过
            pf.call(pf.side_out, s)
        pf.channel.logs.append(s, {"type": "user", "id": "u9", "text": "这里为什么报错"})
        pf.channel.logs.append(s, {"type": "answer", "text": "因为……", "state": "done", "at": 5, "fork": {"sid": "sid-side", "at": "uuid-9"}})
        pf.channel.logs.append(s, {"type": "mention", "id": "u10:" + self.helper, "agent": self.helper, "state": "done", "text": "我看也是", "done_at": 6})
        chats = pf.chats()
        chats[s].update(title="这里为什么报错", session_id="sid-side", model="opus", busy=True)
        pf.store.write(chats)
        with self.assertRaises(Exception):                       # 正在干活
            pf.call(pf.side_out, s)
        chats = pf.chats()
        chats[s]["busy"] = False
        pf.store.write(chats)
        new = pf.call(pf.side_out, s)["id"]
        m = pf.chats()[new]
        self.assertFalse(m.get("side_of"))
        self.assertEqual((m["parent"], m["fork_from"], m["fork_at"], m["title"], m["model"]),
                         (main, "sid-side", "uuid-9", "这里为什么报错", "opus"))
        self.assertEqual([r["type"] for r in pf.channel.logs.read(new)], ["user", "answer", "mention"])   # 最后那条 @ 的回答也带上
        self.assertFalse(self.real_bridge(new).entry.get("side"))
        self.assertEqual(pf.sides(main), {"open": [], "closed": []})   # 侧边栏和历史里都不再有
        note = pf._fork_note(new, m)
        self.assertIn("转成了独立的对话", note)
        self.assertIn("写公众号", note)
        self.assertNotIn("side_out", pf.chats()[new])
        with self.assertRaises(Exception):                       # 只转一次
            pf.call(pf.side_out, s)
        pf.run(pf.delete_chat(main))
        self.assertNotIn(s, pf.chats())
        self.assertIn(new, pf.chats())                           # 独立了，不跟着主对话删

    def test_side_out_without_own_answer(self):              # 只 @ 过别人：接到从主对话分出来的位置
        pf = self.pf
        main = self.group()
        s = pf.run(pf.side_chat(main))
        chats = pf.chats()
        chats[s].update(fork_from="sid-main", fork_at="uuid-1")
        pf.store.write(chats)
        ask = {"type": "user", "id": "u9", "text": "看看", "to": [self.helper]}
        said = {"type": "mention", "id": "u9:" + self.helper, "agent": self.helper}
        pf.channel.logs.replace(s, [ask, {**said, "state": "queued"}])
        with self.assertRaises(Exception):                       # 被 @ 的还没答完
            pf.call(pf.side_out, s)
        pf.channel.logs.replace(s, [ask, {**said, "state": "done", "text": "看过了", "done_at": 2}])
        new = pf.call(pf.side_out, s)["id"]
        m = pf.chats()[new]
        self.assertEqual((m["fork_from"], m["fork_at"]), ("sid-main", "uuid-1"))

    def test_old_side_title(self):
        pf = self.pf
        main = self.group()
        s = pf.run(pf.side_chat(main))
        chats = pf.chats()
        chats[s]["title"] = "侧边对话"                                # 以前开的
        pf.store.write(chats)
        pf.channel.logs.append(s, {"type": "user", "id": "u9", "text": "它在做什么"})
        self.assertEqual(pf.sides(main)["open"][0]["title"], "它在做什么")

    def test_main_sees_side_work(self):
        pf = self.pf
        main = self.group()
        s = pf.run(pf.side_chat(main))
        cwd = agents.cwd(agents.get(self.main_agent))
        pf.channel.logs.append(s, {"type": "user", "id": "u9", "text": "顺手改个错字"})
        pf.channel.logs.append(s, {"type": "answer", "text": "改好了", "steps": ["读取 a.md", "修改 a.md", "运行：git diff"],
                                   "changed": [{"path": os.path.join(cwd, "docs", "a.md")}]})
        news = pf._side_news(main)
        self.assertIn("docs/a.md", news)
        self.assertIn("git diff", news)
        self.assertEqual(pf._side_news(main), "")                   # 带过一次就不再带
        pf.channel.progress_of[s] = {"steps": ["修改 b.md"], "writing": [os.path.join(cwd, "b.md")]}
        self.assertIn("（正在做）", pf._side_news(main))

    def test_side_sees_main_files(self):
        pf = self.pf
        main = self.group()
        s = pf.run(pf.side_chat(main))
        cwd = agents.cwd(agents.get(self.main_agent))
        pf.channel.progress_of[main] = {"steps": ["修改 app.py"], "text": "", "writing": [os.path.join(cwd, "app.py")],
                                        "changed": [os.path.join(cwd, "lib", "x.py")]}
        ctx = pf._side_ctx(s, pf.meta(s))
        self.assertIn("app.py、lib/x.py", ctx)
        self.assertIn("不要提交", ctx)

    def test_side_can_write(self):
        pf = self.pf
        main = self.group()
        s = pf.run(pf.side_chat(main))
        e = self.real_bridge(s).entry
        self.assertTrue(e.get("side"))
        self.assertNotIn("只能看", e["role"])
        self.assertFalse(hasattr(session, "SIDE_OFF"))
        self.assertTrue(pf.chat_view(s)["perm_ok"])



for _n in [n for n in dir(base.SideMentionTests) if n.startswith("test_")]:
    if _n not in SideTabsTests.__dict__:
        setattr(SideTabsTests, _n, None)                             # 父类的测试不在这里重跑

if __name__ == "__main__":
    unittest.main()
