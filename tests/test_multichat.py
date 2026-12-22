"""临时对话多选。保留真实的子会话、日志和任务调度，只替换最后调用模型的一步。"""
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ccim import agents, multichat, platform, registry, session

OPUS = {"base": "claude", "model": "opus"}
SONNET = {"base": "claude", "model": "sonnet"}
WRITER = {"agent": "writer"}


class MultiChatTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(registry, "HOME", tmp.name))
        self.enterContext(patch.object(agents, "all_agents", return_value={
            "writer": {"name": "作者", "role": "作者", **OPUS}}))
        pf = self.pf = platform.Platform(tmp.name, {})
        pf.loop = asyncio.get_running_loop()
        pf.peers = SimpleNamespace(me={"id": "local"}, cache={})
        pf.channel = platform.WebChannel(tmp.name, {}, None, pf.handlers())
        pf.channel.platform = pf
        pf.channel.on_answer = lambda cid: None
        pf.store.write({"t": {"type": "p2p", "temp": OPUS}, "other": {"type": "p2p", "temp": SONNET}})
        self.log = pf.channel.logs
        self.calls = []

        def submit(chat, task, *args):
            self.calls.append((chat, str(task)))
            if hasattr(task, "finish"):       # 用户直接发的是普通文字，没有要等的结果
                task.finish("ok", "答案 " + chat.chat_id)
            return 0

        self.enterContext(patch.object(session.Chat, "submit", submit))

    async def send(self, targets, **kw):
        out = await multichat.send(self.pf, dict(id="t", targets=targets, **kw))
        await asyncio.gather(*self.pf.background)
        return out

    async def test_owner_and_member_share_one_question(self):
        for owner in ("editor", "__main__"):
            with self.subTest(owner=owner):
                agents.all_agents.return_value["editor"] = {"name": "编辑", **SONNET}
                if owner == "editor":
                    chats = self.pf.chats()
                    chats[owner] = {"type": "p2p", "agent": owner, "members": ["writer"]}
                    self.pf.store.write(chats)
                cid = owner if owner == "editor" else "t"
                bridge = self.pf._bridge(cid)
                with patch.object(bridge.chat(cid, "p2p"), "submit", return_value=0) as main:
                    out = await asyncio.to_thread(platform.mention, self.pf, cid, "各写一个标题", [owner, "writer", owner], [])
                    await asyncio.gather(*self.pf.background)
                    main.assert_called_once()
                    prompt, reply_to, message_id = main.call_args.args
                    self.assertEqual((reply_to, message_id), (out["id"], out["id"]))
                    self.assertEqual(prompt.count("各写一个标题"), 1)
                    self.assertNotIn("答案", prompt)
                    self.assertIn("作者", prompt)
                rows = self.log.read(cid)
                self.assertEqual([r["type"] for r in rows], ["user", "mention"])
                self.assertTrue(rows[0]["call"])
                self.assertEqual(rows[0]["to"], ["writer"])
                self.assertNotIn("各写一个标题", self.pf.mentions.unseen(cid))
                self.assertEqual(self.pf.meta(rows[1]["chat"])["agent"], "writer")
                self.assertTrue(self.pf.chat_view(rows[1]["chat"])["member_hidden"])
                await self.pf.channel.progress(cid, {"state":"done", "steps":[], "elapsed":1})
                await self.pf.channel.send_text(cid, "主回答", reply_to=reply_to)
                self.assertEqual(self.log.read(cid)[-1]["reply_to"], out["id"])

    async def test_current_model_and_temporary_agent(self):
        from unittest.mock import AsyncMock
        with patch.object(self.pf._bridge("t"), "on_message", new_callable=AsyncMock) as main:
            out = await self.send([SONNET, WRITER], text="同一个问题", call=True)
            main.assert_awaited_once()
            self.assertEqual(main.await_args.args[0].message_id, out["id"])
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(self.log.read("t")[0]["call"])
        self.assertIn("当前对话的助手", self.calls[0][1])
        self.assertTrue(self.pf.chat_view(out["chats"][1])["member_hidden"])

    async def test_independent_and_follow(self):
        out = await self.send([OPUS, SONNET, WRITER], text="https://example.org/video")
        subs = out["chats"]
        self.assertEqual(len(set(subs)), 3)
        self.assertEqual(len({chat.b.path for chat, _ in self.calls}), 3)
        self.assertEqual([chat.b.entry["model"] for chat, _ in self.calls], ["opus", "sonnet", "opus"])
        self.assertEqual(self.pf.meta(subs[2])["agent"], "writer")
        self.assertTrue(all("交给能做的正式 Agent" in prompt for _, prompt in self.calls))
        for chat, prompt in self.calls:
            self.assertIn("example.org/video", prompt)
            self.assertNotIn("ask_agent", {tool.name for tool in chat._tool_list()})
        rows = self.log.read("t")
        self.assertEqual([r["type"] for r in rows], ["user"] + ["mention"] * 3)
        self.assertTrue(all(r["state"] == "done" and "elapsed" in r for r in rows[1:]))
        shared = self.pf.mentions.unseen("t")
        self.assertIn("example.org/video", shared)
        self.assertNotIn("答案", shared)
        await self.send([{"sub": subs[1]}], text="细说")
        self.assertEqual(self.calls[-1][0].chat_id, subs[1])
        self.assertEqual([len(self.log.read(sub)) for sub in subs], [1, 2, 1])
        more = await self.send([{"sub": s} for s in subs], text="分别举例")
        self.assertEqual(more["chats"], subs)
        self.assertNotIn("答案", self.calls[-1][1])

    async def test_append_with_attachment(self):
        path = Path(registry.pdir(self.pf.home), "uploads", "video.txt")
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text("example")
        out = await self.send([OPUS, SONNET], text="请看", files=[dict(key=str(path), name=path.name)])
        await self.send([WRITER], append=out["id"], text="不该转发")
        prompt = self.calls[-1][1]
        self.assertIn(str(path), prompt)
        self.assertIn("请看", prompt)
        self.assertNotIn("答案", prompt)
        self.assertNotIn("不该转发", prompt)
        with self.assertRaises(ValueError):
            await self.send([OPUS], append=out["id"])

    async def test_append_normal_and_seed_once(self):
        self.log.append("t", dict(type="user", id="u1", text="原问题", asked_model=SONNET))
        self.log.append("t", dict(type="answer", text="原答"))
        self.log.append("t", dict(type="user", id="u2", text="另一题"))
        await self.send([OPUS, WRITER], append="u1")
        records = [r for r in self.log.read("t") if r.get("original")]
        self.assertEqual(len(records), 1)
        self.assertNotIn("原答", self.calls[0][1])
        target = {"sub": records[0]["original"]["chat"]}
        await self.send([target], text="为什么")
        self.assertIn("原答", self.calls[-1][1])
        self.assertNotIn("另一题", self.calls[-1][1])
        await self.send([target], text="继续")
        self.assertNotIn("原答", self.calls[-1][1])

    async def test_validate_before_write(self):
        for targets in ([OPUS], [OPUS, OPUS], [OPUS, {"agent": "gone"}], [OPUS, {"sub": "other"}], [OPUS]*7):
            with self.assertRaises(ValueError):
                await self.send(targets, text="拒绝")
        with self.assertRaises(ValueError):
            await multichat.send(self.pf, dict(id="t", text="拒绝", targets=[OPUS, SONNET]), "guest")
        self.assertEqual(set(self.pf.chats()), {"t", "other"})
        self.assertEqual(self.log.read("t"), [])
        sub = (await self.send([OPUS, SONNET], text="问题"))["chats"][0]
        with self.assertRaises(ValueError):
            await multichat.send(self.pf, dict(id="other", text="跨对话", targets=[{"sub": sub}]))

    async def test_temp_agent_in_agent_chat(self):
        chats = self.pf.chats()
        chats["g"] = {"type": "p2p", "agent": "writer", "members": ["writer2"], "cwd": str(Path(self.pf.home, "proj"))}
        self.pf.store.write(chats)
        with patch.object(self.pf._bridge("g").chat("g", "p2p"), "submit", return_value=0) as main:
            out = await multichat.send(self.pf, dict(id="g", text="你怎么看", targets=[SONNET], call=True, temporary=True))
            await asyncio.gather(*self.pf.background)
            main.assert_called_once()                     # 群主也答
        temp = self.pf.meta(out["chats"][0])["temp"]
        self.assertEqual((temp["model"], temp["dir"]), ("sonnet", str(Path(self.pf.home, "proj"))))
        self.assertIn("你怎么看", self.calls[-1][1])
        self.assertIn("没有操作用户其他电脑", self.calls[-1][1])   # 做不了的事说清原因，交给群主（#893）
        self.assertIn("群主「作者」", self.calls[-1][1])
        for targets in ([SONNET, WRITER], [WRITER]):   # 不和其他 Agent 混着问
            with self.assertRaises(ValueError):
                await multichat.send(self.pf, dict(id="g", text="拒绝", targets=targets, temporary=True))

    async def test_partial_failure(self):
        def submit(chat, task):
            task.finish({"opus": "error", "sonnet": "stopped"}.get(chat.b.entry["model"], "ok"), "结果")

        with patch.object(session.Chat, "submit", submit):
            await self.send([OPUS, SONNET, {"base": "codex", "model": "gpt-5.4"}], text="问题")
        self.assertEqual([r["state"] for r in self.log.read("t")[1:]], ["error", "stopped", "done"])
        self.assertFalse(self.pf.mentions.running)

    async def mention(self, text, *to, files=()):
        answer = await self.pf.mentions.send("t", text, list(to), files)
        await asyncio.gather(*self.pf.background)
        return answer

    async def test_new_member_sees_recipients_and_can_review_images(self):
        await self.send([OPUS, SONNET], text="出视觉稿")
        a, b = [r for r in self.log.read("t") if r["type"] == "mention"]
        img = Path(registry.pdir(self.pf.home), "a.png")
        img.write_bytes(b"x")
        self.log.append("t", {"type": "file", "path": str(img), "name": "a.png", "sub": a["chat"]})
        await self.send([OPUS], text="评价上面两份 UI", temporary=True)   # 和第一位同名
        prompt = self.calls[-1][1]
        self.assertIn("用户 → opus（另一位）、sonnet：出视觉稿", prompt)
        self.assertIn(f"〔opus（另一位） 已回答，编号 {a['id']}〕", prompt)
        self.assertNotIn(str(img), prompt)
        self.assertIn("用户 → 你、sonnet：出视觉稿", self.pf.mentions.shared("t", 0, a["chat"]))
        tool = next(t for t in self.calls[-1][0]._tool_list() if t.name == "read_group_reply")
        text = (await tool.handler({"id": a["id"]}))["content"][0]["text"]
        self.assertIn(str(img), text)
        self.assertNotIn(str(img), (await tool.handler({"id": b["id"]}))["content"][0]["text"])

    async def test_user_history_but_no_sibling_or_quoted_answer(self):
        agents.all_agents.return_value.update(editor={"name": "编辑", **SONNET}, artist={"name": "画师", **OPUS})
        path = Path(registry.pdir(self.pf.home), "uploads", "article.txt")
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text("内容")
        first = await self.mention("看看文章", "writer", files=[dict(key=str(path), name=path.name)])
        await self.mention("你怎么看", "editor")
        prompt = self.calls[-1][1]
        self.assertIn("用户 → 作者：看看文章", prompt)
        self.assertIn(str(path), prompt)
        self.assertIn(first["rids"][0], prompt)
        self.assertNotIn("答案 ", prompt)
        tool = next(t for t in self.calls[-1][0]._tool_list() if t.name == "read_group_reply")
        result = await tool.handler({"id": first["rids"][0]})
        self.assertIn("答案 ", result["content"][0]["text"])
        self.assertIsNone(self.pf.mentions.read_reply("other", first["rids"][0]))
        await self.mention("参考这段\n\n> 引用第一段\n> 引用第二段\n\n给出评论", "editor")
        self.assertIn("引用第二段", self.calls[-1][1])
        await self.mention("你呢", "artist")
        for current in [self.calls[-1][1], self.pf.mentions.unseen("t")]:
            self.assertNotIn("引用第一段", current)
            self.assertNotIn("引用第二段", current)
            self.assertNotIn("答案 ", current)
            self.assertIn("给出评论", current)
        self.assertFalse(self.pf.mentions.unseen("t"))

    async def test_temporary_efforts(self):
        out = await self.send([dict(OPUS, effort="medium"), dict(OPUS, effort="high")], text="分别回答")
        self.assertEqual([self.pf.meta(cid)["temp"]["effort"] for cid in out["chats"]], ["medium","high"])
        await self.send([dict(SONNET, effort="low")], text="你呢", temporary=True)
        self.assertIn("分别回答", self.calls[-1][1])
        self.assertNotIn("答案 ", self.calls[-1][1])
        with self.assertRaises(ValueError):
            await self.send([dict(OPUS, effort="no-such-level")], text="你呢", temporary=True)

    async def test_temporary_bases(self):
        targets = [dict(OPUS, effort="max"), {"base": "codex", "model": "gpt-5.4", "effort": "minimal"},
                   {"base": "dsh"}, {"base": "kimi"}]
        out = await self.send(targets, text="分别回答")
        for cid, target in zip(out["chats"], targets, strict=True):
            actual = self.pf.meta(cid)["temp"]
            self.assertEqual(actual["base"], target["base"])
            self.assertEqual(actual["model"], target.get("model"))
            self.assertEqual(actual["effort"], target.get("effort"))
        for base, level in (("codex", "max"), ("claude", "minimal"), ("kimi", "high")):
            with self.assertRaises(ValueError):
                await self.send([{"base": base, "effort": level}], text="不兼容", temporary=True)

    async def test_parallel_git_and_follow(self):
        import subprocess
        repo = Path(self.pf.home, "repo")
        repo.mkdir()
        def git(*args):
            return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()
        git("init", "-q")
        (repo / "article").write_text("原文")
        git("add", "article")
        git("-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-qm", "initial")
        agents.all_agents.return_value["editor"] = {"name": "编辑", **SONNET}
        chats = self.pf.chats()
        chats["t"]["temp"]["dir"] = str(repo)
        self.pf.store.write(chats)
        await self.mention("分别改一下", "writer", "editor")
        paths = [Path(c.b.path) for c,_ in self.calls]
        self.assertEqual(len(set(paths + [repo])), 3)
        for path in paths:
            self.assertEqual(git("-C", str(path), "rev-parse", "HEAD"), git("rev-parse", "HEAD"))
        (paths[0] / "article").write_text("改了")
        self.assertEqual((paths[1] / "article").read_text(), "原文")
        self.assertEqual((repo / "article").read_text(), "原文")
        await self.mention("接着改", "writer")
        self.assertEqual(Path(self.calls[-1][0].b.path), paths[0])
        await self.mention("/worktree 重新写", "writer")
        self.assertNotIn(Path(self.calls[-1][0].b.path), paths)
        self.assertNotIn("/worktree 重新写", self.calls[-1][1])

    async def test_worktree_must_not_fall_back_to_working_directory(self):
        with self.assertRaises(platform.Problem):
            await self.mention("/worktree 各做一份", "writer")
        self.assertFalse(self.calls)
        self.assertEqual(self.log.read("t"), [])

    async def test_quoted_reply_is_not_rebroadcast_on_append(self):
        self.log.append("t", dict(type="user", id="u1", text="> 仅给作者看的段落\n\n如何改写？", asked_model=OPUS))
        self.log.append("t", dict(type="answer", text="原答"))
        await self.send([SONNET], append="u1")
        self.assertNotIn("仅给作者看的段落", self.calls[-1][1])
        self.assertIn("如何改写？", self.calls[-1][1])

    async def test_solo_chat(self):
        for target, key in ((SONNET, "session_id"), ({"base": "codex", "model": "gpt-5.4"}, "codex_session_id"), ({"base": "kimi"}, "kimi_session_id")):
            with self.subTest(base=target["base"]):
                sub, other = (await self.send([target, OPUS], text="怎么看"))["chats"]
                self.log.append(sub, {"type": "user", "id": "u-s", "text": "怎么看"})
                self.log.append(sub, {"type": "answer", "text": "我的看法"})
                with self.assertRaises(platform.Problem):         # 没有会话可接
                    self.pf.solo_chat(sub)
                chats = self.pf.chats()
                chats[sub][key] = "sid"
                chats[other]["session_id"] = "sid2"
                self.pf.store.write(chats)
                new = self.pf.solo_chat(sub)["id"]
                m = self.pf.meta(new)
                self.assertEqual((m["temp"]["base"], m["temp"]["model"]), (target["base"], target.get("model")))
                self.assertEqual((m["fork_from"], m["temp"]["scratch"], m["split_from"]), ("sid", sub, "t"))
                self.assertEqual(m["title"], "怎么看")
                self.assertNotIn("multi", m)                      # 工具不再按临时 Agent 限制
                self.assertNotIn("mention_of", m)
                self.assertEqual(self.pf.bridges.get("temp:" + sub).path, self.pf._bridge(new).path)
                self.assertEqual(self.pf.solo_chat(sub)["id"], new)   # 再点打开同一个
                self.assertNotEqual(self.pf.solo_chat(other)["id"], new)   # 别的临时 Agent 各开各的
                await self.pf.send(new, "展开说说")
                first = self.calls[-1][1]
                self.assertIn("单独聊", first)
                self.assertEqual("我的看法" in first, target["base"] == "kimi")   # 会话分不了的底座把之前的问答写给它
                await self.pf.send(new, "继续")
                self.assertNotIn("单独聊", self.calls[-1][1])
        with self.assertRaises(platform.Problem):
            self.pf.solo_chat("t")

    async def test_follow_copied_answer_in_fork(self):
        sub = (await self.send([SONNET, OPUS], text="怎么看"))["chats"][0]
        self.log.append("t", {"type": "answer", "text": "主回答", "fork": {"sid": "s", "at": "x"}})
        chats = self.pf.chats()
        chats["t"]["session_id"] = "s"
        self.pf.store.write(chats)
        new = self.pf.fork_chat("t", len(self.log.read("t")) - 1)["id"]
        await self.send([{"sub": sub}], text="只在原来那边问的")
        out = await multichat.send(self.pf, dict(id=new, text="再说说", targets=[{"sub": sub}]))
        await asyncio.gather(*self.pf.background)
        chat, prompt = self.calls[-1]
        self.assertNotEqual(out["chats"][0], sub)
        self.assertEqual(self.pf.meta(out["chats"][0])["mention_of"], new)
        self.assertEqual(chat.b.entry["model"], "sonnet")
        self.assertIn("你此前收到的问题：怎么看", prompt)
        self.assertIn("答案 " + sub, prompt)
        self.assertNotIn("只在原来那边问的", prompt)
        await multichat.send(self.pf, dict(id=new, text="继续", targets=[{"sub": out["chats"][0]}]))
        await asyncio.gather(*self.pf.background)
        self.assertNotIn("你此前收到的问题", self.calls[-1][1])

    async def test_mention_chapter(self):
        await self.send([OPUS, SONNET], text="怎么看")
        r = self.log.read("t")[1]
        key = f"mention:{r['at']}"
        self.assertEqual(self.pf.set_chapter("t", key, "结论")["chapters"], {key: "结论"})
        self.assertEqual(self.pf.set_chapter("t", key, "")["chapters"], {})

    async def test_fork_group_keeps_members(self):
        agents.all_agents.return_value["editor"] = {"name": "编辑", **SONNET}
        chats = self.pf.chats()
        chats["g"] = {"type": "p2p", "agent": "writer", "members": ["editor"], "note": "说中文", "note_at": 1.0,
                      "note_seen": {"editor": 2.0}, "session_id": "s1", "cwd": self.pf.home}
        chats["m-g-editor"] = {"type": "p2p", "agent": "editor", "mention_of": "g", "model": "opus", "session_id": "s2"}
        self.pf.store.write(chats)
        self.log.append("g", {"type": "user", "id": "u1", "text": "开始"})
        self.log.append("g", {"type": "answer", "text": "好", "fork": {"sid": "s1", "at": "x"}})
        new = self.pf.fork_chat("g", 1)["id"]
        m = self.pf.meta(new)
        self.assertEqual((m["members"], m["note"], m["cwd"]), (["editor"], "说中文", self.pf.home))
        self.assertNotIn("note_seen", m)
        self.assertEqual(self.pf.meta(f"m-{new}-editor")["model"], "opus")
        self.assertNotIn("session_id", self.pf.meta(f"m-{new}-editor"))   # 成员在新群里从头看，不接旧会话
        self.assertEqual(self.pf.meta("g")["members"], ["editor"])
