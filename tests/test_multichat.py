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

    async def test_member_passes_to_another_once(self):   # #1064
        out = await self.send([OPUS, SONNET], text="两位分工写文案")
        a, b = out["chats"]
        first = self.calls[-1][1]
        self.assertIn("pass_to_member", first)
        self.assertNotIn("交给别的 Agent", first)
        tool = next(t for t in self.calls[-1][0]._tool_list() if t.name == "pass_to_member")
        depths = []
        submit = session.Chat.submit

        def record(chat, task, *args):
            depths.append(getattr(task, "depth", None))
            return submit(chat, task, *args)

        with patch.object(session.Chat, "submit", record):
            with patch.object(self.pf._bridge(a).chat(a, "p2p"), "current", (SimpleNamespace(depth=0), None), create=True):
                chat_a = self.pf._bridge(a).chat(a, "p2p")
                tool = next(t for t in chat_a._tool_list() if t.name == "pass_to_member")
                res = await tool.handler({"to": "@Sonnet", "text": "接着写结尾"})
                await asyncio.gather(*self.pf.background)
        self.assertIn("已经在群里转给sonnet", res["content"][0]["text"])
        self.assertEqual(depths, [1])
        self.assertEqual(self.calls[-1][0].chat_id, b)
        prompt = self.calls[-1][1]
        self.assertIn("群成员「opus」在群里转给你的", prompt)
        self.assertIn("这一轮不能再转", prompt)
        self.assertNotIn("【独立回答】", prompt)
        row = [r for r in self.log.read("t") if r["type"] == "user"][-1]
        self.assertEqual((row["by_name"], row["by_chat"], row["text"]), ("opus", a, "接着写结尾"))
        self.assertEqual([r["chat"] for r in self.log.read("t") if r.get("msg") == row["id"]], [b])
        self.assertIn("你 → sonnet：接着写结尾", self.pf.mentions.shared("t", 0, a))
        self.assertIn("opus → 你：接着写结尾", self.pf.mentions.shared("t", 0, b))
        # 转过来的这一轮不能再转；找不到人、转给自己都报清楚
        chat_b = self.pf._bridge(b).chat(b, "p2p")
        with patch.object(chat_b, "current", (SimpleNamespace(depth=1), None), create=True):
            tool_b = next(t for t in chat_b._tool_list() if t.name == "pass_to_member")
            self.assertIn("不能再转", (await tool_b.handler({"to": "opus", "text": "你来"}))["content"][0]["text"])
        with self.assertRaisesRegex(ValueError, "群里没有「opus」，可以转给：sonnet"):
            await multichat.pass_to(self.pf, a, "opus", "自己", 1)
        with self.assertRaisesRegex(ValueError, "群里没有「gpt」"):
            await multichat.pass_to(self.pf, a, "gpt", "x", 1)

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

    async def test_more_chat_kinds(self):
        """应用开的、首页助理、侧边对话、定时任务的对话也能用（#1077）；页面助手、群成员子对话照旧不行。"""
        chats = self.pf.chats()
        ok = {"app": {"temp": dict(OPUS, app={"id": "x", "name": "应用"})}, "pocket": {"temp": OPUS, "pocket": True},
              "side": {"temp": OPUS, "side_of": "t"}, "sched": {"temp": OPUS, "schedule": "s1"},
              "agent_app": {"agent": "writer", "app": {"id": "ccim-pocket", "name": "桌面助理"}}}
        bad = {"helper": {"temp": OPUS, "helper": "skills"}, "member": {"temp": OPUS, "mention_of": "t"}}
        for cid, m in {**ok, **bad}.items():
            chats[cid] = {"type": "p2p", **m}
        self.pf.store.write(chats)
        for cid in ok:
            with self.subTest(cid=cid):
                out = await multichat.send(self.pf, dict(id=cid, text="问一下", targets=[SONNET], temporary=True))
                await asyncio.gather(*self.pf.background)
                self.assertEqual(self.pf.meta(out["chats"][0])["mention_of"], cid)
        for cid in bad:
            with self.subTest(cid=cid), self.assertRaises(ValueError):
                await multichat.send(self.pf, dict(id=cid, text="拒绝", targets=[SONNET], temporary=True))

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
        self.assertIsNone((await self.pf.mentions.read_reply("other", first["rids"][0]))[0])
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
        for base, level in (("codex", "persistent"), ("claude", "minimal"), ("kimi", "high")):   # 持续工作不能多个一起问（#1049）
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
        """以前分叉出来的：带过来的回答还指着原来那边的子会话。"""
        sub = (await self.send([SONNET, OPUS], text="怎么看"))["chats"][0]
        self.log.append("t", {"type": "answer", "text": "主回答", "fork": {"sid": "s", "at": "x"}})
        chats = self.pf.chats()
        chats["t"]["session_id"] = "s"
        self.pf.store.write(chats)
        with patch.object(multichat, "fork_subs", return_value={}):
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

    async def _group(self, target=SONNET, base="claude"):
        """群聊 g：群主答过一次，问过两位临时 Agent，追问过第一位，后来群主又答了一次。"""
        chats = self.pf.chats()
        key = registry.sid_key(base)
        agents.all_agents.return_value["editor"] = {"name": "编辑", "base": base, "model": None}
        chats["g"] = {"type": "p2p", "agent": "editor", "members": ["writer"], key: "main", "cwd": self.pf.home}
        self.pf.store.write(chats)
        fork = lambda at: {"fork": {"sid": "main", "at": at}} if base == "claude" else {}
        self.log.append("g", {"type": "user", "id": "h1", "text": "群主先说"})
        self.log.append("g", {"type": "answer", "text": "群主第一答", "state": "done", **fork("h-1")})
        send = lambda targets, **kw: self._send("g", targets, **kw)
        out = await send([target, OPUS], text="第一问")
        a, b = out["chats"]
        self._answer(a, "看法一", "n-1")
        self._answer(b, "另一份", "n-b")
        chats = self.pf.chats()
        chats[a][registry.sid_key(target["base"])] = "sub-a"
        chats[b]["session_id"] = "sub-b"
        self.pf.store.write(chats)
        await send([{"sub": a}], text="第二问")
        self._answer(a, "看法二", "n-2")
        self.log.append("g", {"type": "user", "id": "h2", "text": "群主再说"})
        self.log.append("g", {"type": "answer", "text": "群主第二答", "state": "done", **fork("h-2")})
        return a, b

    async def _send(self, cid, targets, **kw):
        out = await multichat.send(self.pf, dict(id=cid, targets=targets, temporary=True, **kw))
        await asyncio.gather(*self.pf.background)
        return out

    def _answer(self, sub, text, node):
        """假的 submit 不写子会话的回答：把群里那份改成真答过的样子。"""
        r = [r for r in self.log.read("g") if r.get("chat") == sub][-1]
        base = (self.pf.meta(sub).get("temp") or {}).get("base")
        self.log.append("g", {"type": "mention", "id": r["id"], "text": text,
                              **({"node": {"sid": "sub-" + ("b" if node == "n-b" else "a"), "at": node}} if base == "claude" else {})})

    def _mentions(self, cid):
        return [r for r in self.log.read(cid) if r["type"] == "mention"]

    async def test_fork_from_temp_answer(self):
        a, b = await self._group()
        first, _, second = self._mentions("g")
        got = self.pf.fork_chat("g", None, mention=first["id"])
        new, m = got["id"], self.pf.meta(got["id"])
        self.assertEqual((m["agent"], m["members"], m["parent"]), ("editor", ["writer"], "g"))   # 群还是群
        self.assertEqual((m["fork_from"], m["fork_at"]), ("main", "h-1"))                         # 群主接到这一问之前
        self.assertEqual([r["text"] for r in self.log.read(new)], ["群主先说", "群主第一答", "第一问", "看法一", "另一份"])
        subs = [r["chat"] for r in self._mentions(new)]
        self.assertEqual(subs[0], got["sub"])
        self.assertFalse({a, b} & set(subs))
        self.assertEqual([(self.pf.meta(s)["fork_from"], self.pf.meta(s)["fork_at"], self.pf.meta(s)["mention_of"]) for s in subs],
                         [("sub-a", "n-1", new), ("sub-b", "n-b", new)])
        # 每次点都另开一个；从后一份分就带到后一份
        two = self.pf.fork_chat("g", None, mention=second["id"])
        self.assertNotEqual(two["id"], new)
        self.assertEqual(self.pf.meta(two["sub"])["fork_at"], "n-2")
        # 「已分叉」标在临时 Agent 那条下面，不标到群主那条
        self.assertEqual([(f["uuid"], f["row"]) for f in self.pf._forks_of("g")], [(None, first["at"]), (None, second["at"])])
        # 在分出来的群里接着问：走它自己的会话，不用把问答写成文字；原来的群不受影响
        before = len(self.log.read("g"))
        await self._send(new, [{"sub": got["sub"]}], text="接着说")
        chat, prompt = self.calls[-1]
        self.assertEqual(chat.chat_id, got["sub"])
        self.assertEqual((chat.fork_from, chat.fork_at), ("sub-a", "n-1"))
        self.assertNotIn("你此前收到的问题", prompt)
        self.assertEqual(len(self.log.read("g")), before)
        # 分出来的群里还能再分
        again = self.pf.fork_chat(new, None, mention=self._mentions(new)[1]["id"])
        self.assertEqual(self.pf.meta(again["sub"])["fork_at"], "n-b")

    async def test_fork_temp_answer_other_bases(self):
        codex = {"base": "codex", "model": "gpt-5.4"}
        await self._group(codex, base="codex")
        first, _, second = self._mentions("g")
        got = self.pf.fork_chat("g", None, mention=first["id"])   # Codex 截不到中间：群主、临时 Agent 都写成文字
        self.assertIsNone(self.pf.meta(got["id"])["fork_from"])
        await self._send(got["id"], [{"sub": got["sub"]}], text="接着说")
        prompt = self.calls[-1][1]
        self.assertIn("看法一", prompt)
        self.assertNotIn("看法二", prompt)
        self.assertIn("群主先说", prompt)                          # 群里别的问题照样当背景带上
        await self.pf.send(got["id"], "群主怎么看", call=True)
        prompt = self.calls[-1][1]
        self.assertIn("群主第一答", prompt)
        self.assertNotIn("群主第二答", prompt)
        # 从最后一份分：接整个会话；分出来以后原来那边又问过，改成写文字
        for more in (False, True):
            got = self.pf.fork_chat("g", None, mention=second["id"])
            self.assertEqual(self.pf.meta(got["sub"])["fork_from"], "sub-a")
            if more:
                await self._send("g", [{"sub": second["chat"]}], text="第三问")
            await self._send(got["id"], [{"sub": got["sub"]}], text="接着说")
            chat, prompt = self.calls[-1]
            self.assertEqual((chat.fork_from, "看法二" in prompt), (None, True) if more else ("sub-a", False))
            self.assertNotIn("第三问", prompt)

    async def test_fork_temp_answer_keeps_round(self):
        """「再问其他模型」排在后来的问题后面，按问题归；没答完的不带；临时对话里没有群主回答也能分。"""
        out = await self.send([OPUS, SONNET], text="第一问")
        await self.send([OPUS, SONNET], text="第二问")
        await self.send([{"base": "codex", "model": "gpt-5.4"}], append=out["id"])
        late = self._mentions("t")[-1]
        self.log.append("t", {"type": "file", "path": "/x", "sub": late["chat"]})
        self.log.append("t", {"type": "mention", "id": out["id"] + ":慢", "msg": out["id"], "multi": True, "state": "queued", "chat": "m-t-multi-慢"})
        got = self.pf.fork_chat("t", None, mention=late["id"])
        rows = self.log.read(got["id"])
        self.assertEqual([r["text"] for r in rows if r["type"] == "user"], ["第一问"])
        self.assertEqual([r["type"] for r in rows], ["user", "mention", "mention", "mention", "file"])
        self.assertEqual(rows[-1]["sub"], got["sub"])
        self.assertEqual(self.pf.meta(got["id"])["temp"]["scratch"], "t")
        with self.assertRaises(platform.Problem):
            self.pf.fork_chat("t", None, mention=out["id"] + ":慢")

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
