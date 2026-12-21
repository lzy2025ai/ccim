"""应用接入底座第一部分（#616）：用 Agent 开对话时指定工作目录、不在自己目录时提示它自己的记忆在哪、
应用开的空对话不进列表。临时目录里跑，不碰真实主目录。"""
import asyncio
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from ccim import agents, registry
from ccim.session import role_note


class AppCwdTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = self.home = os.path.realpath(self.tmp.name)
        for p in (patch.object(registry, "HOME", os.path.join(home, ".ccim")),
                  patch.object(registry, "REG", os.path.join(home, ".ccim", "registry.json")),
                  patch.dict(os.environ, {"HOME": home})):
            p.start()
            self.addCleanup(p.stop)
        from ccim import platform
        self.P = platform
        h = os.path.join(home, ".ccim", "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18981}
        pf = self.pf = platform.Platform(h, entry)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        pf.loop = asyncio.new_event_loop()
        threading.Thread(target=pf.loop.run_forever, daemon=True).start()
        self.addCleanup(pf.loop.call_soon_threadsafe, pf.loop.stop)
        self.own = os.path.join(home, "own")
        self.vault = os.path.join(home, "vault 笔记")
        os.makedirs(self.own)
        os.makedirs(self.vault)
        self.aid = agents.create(name="写手", dir=self.own, role="你是写手。")["id"]

    def test_agent_chat_with_other_dir(self):
        cid = self.pf.new_chat(agent=self.aid, temp={"dir": self.vault})
        m = self.pf.meta(cid)
        self.assertEqual(m["cwd"], self.vault)
        self.assertEqual(self.pf.chat_dir(cid), self.vault)
        b = self.pf._bridge(cid)
        self.assertEqual(os.path.realpath(b.path), self.vault)
        self.assertIn("你是写手。", role_note(b.entry))

    def test_own_dir_not_recorded(self):
        cid = self.pf.new_chat(agent=self.aid, temp={"dir": self.own})
        self.assertNotIn("cwd", self.pf.meta(cid))
        cid = self.pf.new_chat(agent=self.aid)
        self.assertNotIn("cwd", self.pf.meta(cid))

    def test_app_with_chosen_agent(self):
        """应用里直接选了某个 Agent（#616 第二部分）：来源和应用说明照样记下，也在应用给的目录里干活。"""
        cid = self.pf.new_chat(agent=self.aid, temp={"app": {"id": "obsidian", "name": "Obsidian"},
                                                     "note": "这是笔记仓库。", "dir": self.vault})
        m = self.pf.meta(cid)
        self.assertEqual(m["app"], {"id": "obsidian", "name": "Obsidian"})
        self.assertEqual(m["app_note"], "这是笔记仓库。")
        self.assertEqual(m["cwd"], self.vault)
        self.assertIn("这是笔记仓库。", role_note(self.pf._bridge(cid).entry))

    def test_missing_dir_rejected(self):
        with self.assertRaises(self.P.Problem):
            self.pf.new_chat(agent=self.aid, temp={"dir": os.path.join(self.home, "nope")})

    def test_bound_app_uses_dir(self):
        self.P.app_bind("obsidian", self.aid)
        cid = self.pf.new_chat(temp={"app": {"id": "obsidian", "name": "Obsidian"}, "dir": self.vault, "note": "仓库是笔记。"})
        m = self.pf.meta(cid)
        self.assertEqual((m["agent"], m["cwd"]), (self.aid, self.vault))
        note = role_note(self.pf._bridge(cid).entry)
        self.assertIn("仓库是笔记。", note)

    def test_memory_note(self):
        mem = self.P.claude_memory_dir(self.own)
        self.assertTrue(mem.startswith(os.path.join(self.home, ".claude", "projects", "-")))
        self.assertNotIn("/", os.path.basename(os.path.dirname(mem)).replace("-", ""))
        a = agents.get(self.aid)
        self.assertEqual(self.P.own_memory_note(a, self.vault), "")    # 还没有记忆就不提
        os.makedirs(mem)
        n = self.P.own_memory_note(a, self.vault)
        self.assertIn(mem, n)
        self.assertIn(self.vault, n)
        self.assertEqual(self.P.own_memory_note(a, self.own), "")      # 在自己目录里不提
        cid = self.pf.new_chat(agent=self.aid, temp={"dir": self.vault})
        self.assertIn(mem, role_note(self.pf._bridge(cid).entry))
        codex = agents.create(name="码农", dir=self.own, base="codex")
        self.assertIn(self.own, self.P.own_memory_note(agents.get(codex["id"]), self.vault))

    def test_mentioned_agent_works_in_chat_dir(self):
        other = os.path.join(self.home, "other")
        os.makedirs(other)
        bid = agents.create(name="审稿", dir=other)["id"]
        os.makedirs(self.P.claude_memory_dir(other))
        cid = self.pf.new_chat(agent=self.aid, temp={"dir": self.vault})
        sub = self.pf.mentions._ensure(cid, bid, self.pf.chat_view(cid)["dir"], "t")
        b = self.pf._bridge(sub)
        self.assertEqual(os.path.realpath(b.path), self.vault)
        self.assertIn(self.P.claude_memory_dir(other), role_note(b.entry))

    def test_memory_dir_encoding(self):
        self.assertEqual(os.path.basename(os.path.dirname(self.P.claude_memory_dir("/Users/a/李琼/x.y"))), "-Users-a----x-y")

    def test_blank_app_chat_not_listed(self):
        cid = self.pf.new_chat(temp={"app": {"id": "obsidian", "name": "Obsidian"}})
        plain = self.pf.new_chat(temp={})
        ids = {r["id"] for r in self.pf.chat_head()[0]}
        self.assertNotIn(cid, ids)
        self.assertIn(plain, ids)
        self.pf.channel.logs.append(cid, {"type": "user", "text": "你好"})
        ids = {r["id"] for r in self.pf.chat_head()[0]}
        self.assertIn(cid, ids)
        self.assertEqual(self.pf.chat_view(cid)["source"], "Obsidian")

    def test_app_history(self):
        """/api/chats?app=：这个应用开过的对话（临时的、Agent 的都算），空的、别的应用的、网页的不算（#616 第四轮）"""
        app = {"id": "obsidian", "name": "Obsidian"}
        temp = self.pf.new_chat(temp={"app": app})
        agent = self.pf.new_chat(agent=self.aid, temp={"app": app, "dir": self.vault})
        blank = self.pf.new_chat(temp={"app": app})
        other = self.pf.new_chat(temp={"app": {"id": "ai-browser", "name": "AI Browser"}})
        plain = self.pf.new_chat(temp={})
        for c in (temp, agent, other, plain):
            self.pf.channel.logs.append(c, {"type": "user", "text": "你好"})
        ids = [r["id"] for r in self.pf.chat_page(app="obsidian")["rows"]]
        self.assertEqual(set(ids), {temp, agent})
        self.assertNotIn(blank, ids)
        self.assertEqual([r["id"] for r in self.pf.chat_page(app="ai-browser")["rows"]], [other])

    def test_app_history_marks(self):
        """应用的历史：置顶的在最前，已完成的排在最后，「不在这里显示」的不给（网页列表里还在）（#720）"""
        app = {"id": "obsidian", "name": "Obsidian"}
        a, b, c, d = (self.pf.new_chat(temp={"app": app}) for _ in range(4))
        for x in (a, b, c, d):
            self.pf.channel.logs.append(x, {"type": "user", "text": "你好"})
        self.pf.mark_chat(c, {"pin": True})
        self.pf.mark_chat(b, {"archived": True})
        self.pf.mark_chat(d, {"app_hidden": True})
        ids = [r["id"] for r in self.pf.chat_page(app="obsidian")["rows"]]
        self.assertEqual(ids[0], c)
        self.assertEqual(ids[-1], b)
        self.assertNotIn(d, ids)
        self.assertEqual(set(ids), {a, b, c})
        self.pf.mark_chat(d, {"app_hidden": None})
        self.assertIn(d, [r["id"] for r in self.pf.chat_page(app="obsidian")["rows"]])

    def test_bg_task(self):
        """应用的后台任务对话（#819）：不进对话列表、Agent 页、任务面板、应用的历史，search_chats / open_chat 照样能找到；取消标记后照常列出"""
        from ccim import board, search
        app = {"id": "obsidian", "name": "Obsidian"}
        c = self.pf.new_chat(agent=self.aid, temp={"app": app, "dir": self.vault})
        self.pf.mark_chat(c, {"title": "2026-12-15 · 微信群聊总结", "app_hidden": True, "bg_task": True})
        self.pf.channel.logs.append(c, {"type": "user", "text": "总结一下微信群"})
        self.pf.channel.logs.append(c, {"type": "answer", "text": "标题：群聊要点 柚子茶", "at": 1})

        t = self.pf.new_chat(temp={"app": app})          # 临时对话列在「对话」里，和 Agent 的对话列在 Agent 页
        self.pf.mark_chat(t, {"bg_task": True})
        self.pf.channel.logs.append(t, {"type": "user", "text": "你好"})

        def listed():
            m = self.pf.chats()[c]
            return {"chats": t in [r["id"] for r in self.pf.chat_page()["rows"]],
                    "app": c in [r["id"] for r in self.pf.chat_page(app="obsidian")["rows"]],
                    "agent": c in [r["id"] for r in self.P._agent_chats(self.pf, self.aid)],
                    "recent": c in [r["id"] for r in self.P.agent_recent(self.pf, self.aid)["rows"]],
                    "board": board.board_kind(self.pf.channel.logs, c, m) is not None}
        self.assertEqual(listed(), dict.fromkeys(("chats", "app", "agent", "recent", "board"), False))
        self.assertIn("柚子茶", search.search(self.pf, self.aid, None, "柚子茶"))
        self.assertIn("柚子茶", search.open_chat(self.pf, self.aid, None, c))
        self.assertNotIn("archived", self.pf.chats()[c])
        self.pf.mark_chat(c, {"bg_task": None, "app_hidden": None})
        self.pf.mark_chat(t, {"bg_task": None})
        self.assertEqual(listed(), dict.fromkeys(("chats", "app", "agent", "recent", "board"), True))

    def test_app_history_pages_web_status(self):
        """应用的历史分页、「网页」一组、历史按钮的状态、按 Pin 先后排（#863）"""
        from ccim import platform as P
        app = {"id": "obsidian", "name": "Obsidian"}
        with patch.object(P, "CHAT_PAGE", 3):
            mine = []
            for i in range(5):
                c = self.pf.new_chat(temp={"app": app})
                self.pf.channel.logs.append(c, {"type": "user", "text": "你好"})
                mine.append(c)
            chats = self.pf.chats()
            for i, c in enumerate(mine):
                chats[c]["last_active"] = f"2026-12-21 10:00:0{i}"
            self.pf.store.write(chats)
            self.pf.mark_chat(mine[0], {"pin": True})
            self.pf.mark_chat(mine[1], {"archived": True})
            first = self.pf.chat_page(app="obsidian")
            ids = [r["id"] for r in first["rows"]]
            self.assertEqual(ids, [mine[0], mine[4], mine[3], mine[2], mine[1]])   # Pin 的 + 一页 + 已完成一页
            self.assertIsNone(first["next"])
            self.assertIsNone(first["next_done"])
            for c in mine[2:]:
                self.pf.mark_chat(c, {"archived": True})
            more = self.pf.chat_page(app="obsidian")
            self.assertEqual(len([r for r in more["rows"] if r.get("archived")]), 3)
            done2 = self.pf.chat_page(app="obsidian", archived=True, before=more["next_done"])
            self.assertEqual([r["id"] for r in done2["rows"]], [mine[1]])
            webs = []
            for i in range(4):
                w = self.pf.new_chat(agent=self.aid) if i % 2 else self.pf.new_chat(temp={})
                self.pf.channel.logs.append(w, {"type": "user", "text": "网页里"})
                webs.append(w)
            w1 = self.pf.chat_page(app="obsidian", web=True)
            self.assertEqual(len(w1["rows"]), 3)
            self.assertTrue({r["id"] for r in w1["rows"]} <= set(webs))     # 应用开的不在「网页」里
            w2 = self.pf.chat_page(app="obsidian", web=True, before=w1["next"])
            self.assertEqual({r["id"] for r in w1["rows"] + w2["rows"]}, set(webs))
        a, b = self.pf.new_chat(temp={"app": app}), self.pf.new_chat(temp={"app": app})
        self.pf.mark_chat(a, {"pin": True})
        time.sleep(0.01)
        self.pf.mark_chat(b, {"pin": True})
        ch = self.pf.chats()
        self.assertLess(ch[a]["pinned_at"], ch[b]["pinned_at"])
        self.pf.mark_chat(a, {"pin": None})
        self.assertNotIn("pinned_at", self.pf.chats()[a])
        bg = self.pf.new_chat(temp={"app": app})
        self.pf.mark_chat(bg, {"bg_task": True})
        chats = self.pf.chats()
        chats[bg]["busy"] = True
        self.pf.store.write(chats)
        self.pf.channel.logs.append(b, {"type": "answer", "text": "好了", "at": time.time()})
        st = self.pf.chat_page(app="obsidian", status=True)
        self.assertEqual(st, {"busy": 1, "unread": 1})


if __name__ == "__main__":
    unittest.main()
