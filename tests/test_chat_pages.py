"""对话列表分页（#268）：整体状态只带最近 50 条和常驻的，更早的、已归档的按页取，搜索、群聊另取；不碰真实主目录。"""
import asyncio
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from ccim import agents, registry, share


def ts(n):
    """n 分钟前，和记录里 last_active 一样的写法。"""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - n * 60))


class ChatPageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = os.path.realpath(self.tmp.name)
        for p in (patch.object(registry, "HOME", os.path.join(home, ".ccim")),
                  patch.object(registry, "REG", os.path.join(home, ".ccim", "registry.json")),
                  patch.dict(os.environ, {"HOME": home})):
            p.start()
            self.addCleanup(p.stop)
        from ccim import platform
        from ccim.peers import Peers
        self.P = platform
        h = os.path.join(home, ".ccim", "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18977}
        pf = self.pf = platform.Platform(h, entry)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        pf.loop = asyncio.new_event_loop()
        threading.Thread(target=pf.loop.run_forever, daemon=True).start()
        self.addCleanup(pf.loop.call_soon_threadsafe, pf.loop.stop)
        pf.peers = Peers(pf)
        pf.external_chats = lambda *a, **k: []
        self.agent = agents.create(name="助手")["id"]
        # 120 个临时对话，第 i 个是 i 分钟前聊的；另外一些特别的
        chats = {f"w-{i:03d}": {"title": f"对话{i}", "last_active": ts(i), "created": ts(i)} for i in range(120)}
        chats["w-090"]["pin"] = -1                                       # 置顶的：很早也要带
        chats["w-095"]["pin"] = -2                                     # 星标合进置顶后（#347）也是置顶
        chats["w-099"]["busy"] = True                                    # 在干活
        chats["w-010"]["parent"] = "w-100"                               # 分叉出来的：原对话也带上
        chats["w-111"]["title"] = "很早的周报草稿"
        for i in (5, 115):                                               # 已归档的
            chats[f"w-{i:03d}"]["archived"] = True
        chats["w-200"] = {"title": "群聊", "agent": self.agent, "members": ["a2"], "last_active": ts(600), "created": ts(600)}
        chats["w-201"] = {"title": "和助手聊", "agent": self.agent, "last_active": ts(1), "created": ts(1)}
        chats["w-300"] = {"title": "访客的", "last_active": ts(0), "created": ts(0), "account": "a1"}
        registry.write_state(h, chats=chats)
        self.owners = patch.object(share, "owner_map", lambda pf: {cid: ("a1" if cid == "w-300" else None) for cid in chats})
        self.owners.start()
        self.addCleanup(self.owners.stop)

    def head(self):
        rows, more = self.pf.chat_head()
        return [r["id"] for r in rows], more

    def test_agent_becomes_mate(self):
        """转为 AI 员工（#900）：最近聊过的那个对话进个人空间，群聊、别的对话不动；再转一次不会多放。"""
        pf, aid = self.pf, self.agent
        for cid in ("w-201", "w-200"):
            pf.channel.logs.append(cid, {"type": "user", "text": "你好", "at": time.time()})
        self.P.save_agent(pf, aid, {"mate": True, "post": " 公众号  写作 "})
        a = agents.get(aid)
        self.assertEqual((a["mate"], a["post"]), (True, "公众号 写作"))
        self.assertEqual([c for c, m in pf.chats().items() if m.get("space_chat")], ["w-201"])
        self.P.save_agent(pf, aid, {"mate": False})
        self.P.save_agent(pf, aid, {"mate": True})
        self.assertEqual([c for c, m in pf.chats().items() if m.get("space_chat")], ["w-201"])

    def test_head_keeps_recent_and_resident(self):
        ids, more = self.head()
        recent = [f"w-{i:03d}" for i in range(52) if i != 5][:50]       # 没归档的最近 50 条
        self.assertTrue(set(recent) <= set(ids))
        for cid in ("w-090", "w-095", "w-099", "w-100"):                  # 置顶、在干活、分叉前的原对话
            self.assertIn(cid, ids)
        self.assertNotIn("w-111", ids)
        self.assertNotIn("w-201", ids)                                    # 和 Agent 的对话（没在干活）不带
        self.assertNotIn("w-300", ids)                                    # 访客的不占主人的名额
        self.assertEqual(more["archived"], 2)
        self.assertEqual(more["older"], 120 - 2 - 50 - 4)                 # 去掉归档、最近 50、常驻带上的 4 个

    def test_pages_cover_everything_once(self):
        ids, more = self.head()
        got, nxt, pages = set(ids), more["next"], 0
        while nxt:
            pg = self.pf.chat_page(None, nxt)
            self.assertLessEqual(len(pg["rows"]), self.P.CHAT_PAGE)
            got |= {r["id"] for r in pg["rows"]}
            nxt, pages = pg["next"], pages + 1
        got |= {r["id"] for r in self.pf.chat_page(None, None, True)["rows"]}
        listed = {f"w-{i:03d}" for i in range(120)}
        self.assertEqual(listed - got, set())
        self.assertEqual(pages, 2)

    def test_completed_page_uses_completion_time(self):
        chats = registry.read_state(self.pf.home)["chats"]
        for i in range(105):
            chats[f"w-{i:03d}"].update(archived=True, archived_at=100 + i // 3)
        chats["w-115"]["archived_at"] = 134.001
        registry.write_state(self.pf.home, chats=chats)
        ids, before = [], None
        for _ in range(3):
            page = self.pf.chat_page(archived=True, before=before)
            ids.extend(r["id"] for r in page["rows"])
            before = page["next"]
        self.assertIsNone(before)
        self.assertEqual(ids, ["w-115"] + [f"w-{i:03d}" for i in reversed(range(105))])

    def test_same_second_not_lost(self):
        chats = registry.read_state(self.pf.home)["chats"]
        for i in range(48, 54):                                           # 第 50 条前后几条同一秒
            chats[f"w-{i:03d}"]["last_active"] = chats["w-050"]["last_active"]
        registry.write_state(self.pf.home, chats=chats)
        ids, more = self.head()
        got = set(ids) | {r["id"] for r in self.pf.chat_page(None, more["next"])["rows"]}
        self.assertTrue({f"w-{i:03d}" for i in range(48, 54)} <= got)

    def test_search_groups_and_guest(self):
        self.assertEqual([r["id"] for r in self.pf.chat_page(None, q="周报 草稿")["rows"]], ["w-111"])
        self.assertEqual([r["id"] for r in self.pf.chat_page(None, groups=True)["rows"]], ["w-200"])
        rows, more = self.pf.chat_head("a1")
        self.assertEqual([r["id"] for r in rows], ["w-300"])
        self.assertEqual(more["older"], 0)

    def test_board_open_and_day_reviews(self):
        """等你处理（#390）：没标完成、回答过的都在，不管多早；在干活的、标完成的、没回答过的不在；
        定时任务的对话你没在里面说过话的不算。轮数只数你自己发的。"""
        from ccim import board
        chats = registry.read_state(self.pf.home)["chats"]
        chats["w-202"] = {"title": "10月25日 复盘", "agent": self.agent, "review": "2026-10-25", "last_active": ts(5000)}
        chats["s-x-" + self.agent] = {"title": "日报", "agent": self.agent, "schedule": "x", "last_active": ts(3)}
        chats["s-y-" + self.agent] = {"title": "周报", "agent": self.agent, "schedule": "y", "last_active": ts(3)}
        registry.write_state(self.pf.home, chats=chats)
        logs = self.pf.channel.logs
        for cid in ("w-111", "w-099", "w-115", "w-201", "s-x-" + self.agent, "s-y-" + self.agent):
            logs.append(cid, {"type": "user", "text": "定时", "sched": "x"} if cid.startswith("s-") else {"type": "user", "text": "做一下"})
            logs.append(cid, {"type": "answer", "text": "好了", "state": "done"})
        logs.append("w-111", {"type": "user", "text": "再改改"})
        logs.append("w-111", {"type": "user", "text": "转来的", "from_chat": "w-001"})
        logs.append("w-111", {"type": "answer", "text": "改好了", "state": "done"})
        logs.append("s-y-" + self.agent, {"type": "user", "text": "这周的再细一点"})
        logs.append("w-050", {"type": "user", "text": "还没回答"})
        rows = {r["id"]: r for r in board.open_rows(self.pf, self.pf.chats())}
        self.assertEqual(rows["w-111"]["rounds"], 2)                     # 很早的也在；转来的不算一轮
        self.assertIn("w-201", rows)                                      # 和 Agent 的对话也在
        self.assertIn("s-y-" + self.agent, rows)                          # 定时任务的对话，你在里面说过话
        for cid in ("w-099", "w-115", "w-050", "s-x-" + self.agent):     # 在干活、标完成、没回答过、没说过话的定时任务
            self.assertNotIn(cid, rows)
        self.assertTrue(rows["w-111"]["answered"])
        self.assertFalse(self.pf.chat_view("s-x-" + self.agent)["answered"])
        self.assertEqual([r["id"] for r in board.day(self.pf, "2026-10-25")["reviews"]], ["w-202"])

    def test_board_reuses_summary_only_within_one_request(self):
        from ccim import board
        logs = self.pf.channel.logs
        for turn in (1, 2):
            logs.append("w-111", {"type": "user", "text": "再改改"})
            logs.append("w-111", {"type": "answer", "text": "改好了", "state": "done"})
            with patch.object(board, "summary", wraps=board.summary) as read:
                result = board.stats(self.pf, everything=False)
                self.assertCountEqual([c.args[1] for c in read.call_args_list], self.pf.chats().keys())
            row = next(r for r in result["open"] if r["id"] == "w-111")
            self.assertEqual(row["rounds"], turn)

    def test_board_settings_cached_only_within_page(self):
        from ccim import board
        pf = self.pf
        ids = ("w-200", "w-201")
        for cid in ids:
            pf.channel.logs.append(cid, {"type": "user", "text": "问题"})
            pf.channel.logs.append(cid, {"type": "answer", "text": "回答", "state": "done"})
        with patch.object(self.P, "_defaults", side_effect=[("old", None), ("new", None)]) as defaults:
            for i, model in enumerate(("old", "new"), 1):
                rows = board.open_rows(pf, pf.chats(), lambda cid: cid in ids)
                self.assertEqual([r["model"] for r in rows], [model, model])
                self.assertEqual(defaults.call_count, i)

    def test_seen_refreshes_after_wait_and_preserves_other_writes(self):
        from ccim import peers
        pf = self.pf
        server = pf.serve()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        original, cid = pf.call, "w-002"

        def queued(fn, *args, **kwargs):
            def update():
                chats = pf.chats()
                chats[cid]["title"] = "排队期间的标题"
                pf.store.write(chats)
                registry.write_state(pf.home, heartbeat="保留")
            original(update)
            return original(fn, *args, **kwargs)

        with patch.object(pf, "call", side_effect=queued):
            code, _, _ = peers.local_request(pf, "POST", "/api/chat/seen", json.dumps({"id": cid}).encode())
        self.assertEqual(code, 200)
        st = registry.read_state(pf.home)
        self.assertEqual(st["heartbeat"], "保留")
        self.assertEqual(st["chats"][cid]["title"], "排队期间的标题")
        self.assertGreater(st["chats"][cid]["seen_at"], 0)

    def test_seen_reads_once_in_each_thread(self):
        from ccim import peers
        pf = self.pf
        server = pf.serve()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        state, parse, reads = registry.state_path(pf.home), registry._state_copy, []

        def count(path):              # 解析过的按文件版本缓存（#821）：这里数的是取了几份能改的副本
            if path == state:
                reads.append(threading.get_ident())
            return parse(path)

        with patch.object(registry, "_state_copy", count):
            code, _, _ = peers.local_request(pf, "POST", "/api/chat/seen", b'{"id":"w-001"}')
        self.assertEqual(code, 200)
        # 写之前权限检查和主循环各读一次；写完后请求线程再读一次，取改后的那一行（#789）
        self.assertEqual(len(reads), 3)
        self.assertNotEqual(reads[0], reads[1])
        self.assertEqual(reads[0], reads[2])

    def serve(self):
        server = self.pf.serve()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def call(self, method, path, body=None):
        from ccim import peers
        code, _, data = peers.local_request(self.pf, method, path, json.dumps(body).encode() if body is not None else b"")
        return code, json.loads(data or b"{}")

    def test_mark_returns_head_changes(self):
        """标完成、置顶之后（#789）：响应里带列表首页谁进谁出和分页计数，网页不用整份重取。"""
        pf = self.pf
        self.serve()
        have = [r["id"] for r in pf.chat_head()[0]]

        def apply(head):
            nonlocal have
            self.assertFalse(set(r["id"] for r in head["enter"]) & set(have))
            self.assertTrue(set(head["leave"]) <= set(have))
            have = [i for i in have if i not in head["leave"]] + [r["id"] for r in head["enter"]]
            rows, more = pf.chat_head()
            self.assertEqual(set(have), {r["id"] for r in rows})      # 和整份重取的结果一样
            self.assertEqual(head["more"], more)

        code, r = self.call("POST", "/api/chat/mark", {"id": "w-000", "changes": {"archived": True, "pin": None}, "have": have})
        self.assertEqual((code, r["id"], r["archived"]), (200, "w-000", True))
        self.assertEqual(r["head"]["leave"], ["w-000"])
        self.assertEqual(len(r["head"]["enter"]), 1)                   # 下一条补进首页，带完整的行
        self.assertEqual(r["head"]["enter"][0]["title"], pf.chat_view(r["head"]["enter"][0]["id"])["title"])
        apply(r["head"])
        code, r = self.call("POST", "/api/chat/mark", {"id": "w-000", "changes": {"archived": None}, "have": have})
        self.assertEqual([x["id"] for x in r["head"]["enter"]], ["w-000"])
        self.assertEqual(len(r["head"]["leave"]), 1)
        apply(r["head"])
        code, r = self.call("POST", "/api/chat/mark", {"id": "w-110", "changes": {"pin": True}, "have": have})   # 很早的对话置顶：进首页
        self.assertEqual(([x["id"] for x in r["head"]["enter"]], r["head"]["leave"]), (["w-110"], []))
        apply(r["head"])
        code, r = self.call("POST", "/api/chat/mark", {"id": "w-110", "changes": {"pin": None}, "have": have})
        self.assertEqual((r["head"]["enter"], r["head"]["leave"]), ([], ["w-110"]))
        apply(r["head"])
        code, r = self.call("POST", "/api/chat/mark", {"id": "w-001", "changes": {"title": "改个名"}})   # 没带 have：照旧只回这一行
        self.assertEqual((code, r["title"]), (200, "改个名"))
        self.assertNotIn("head", r)

    def test_delete_and_head_sync(self):
        pf = self.pf
        self.serve()
        have = [r["id"] for r in pf.chat_head()[0]]
        code, r = self.call("POST", "/api/chat/delete", {"id": "w-001", "have": have})
        self.assertEqual((code, r["head"]["leave"]), (200, ["w-001"]))
        self.assertEqual(len(r["head"]["enter"]), 1)
        now = {x["id"] for x in pf.chat_head()[0]}
        self.assertEqual((set(have) - {"w-001"}) | {r["head"]["enter"][0]["id"]}, now)
        # 批量操作之后单独对一次（任务面板一次标完成好几个）：手上的和现在的一样就是空的
        from urllib.parse import quote
        code, r = self.call("GET", "/api/chats?head=1&have=" + quote(json.dumps(sorted(now))))
        self.assertEqual((code, r["enter"], r["leave"]), (200, [], []))
        code, r = self.call("GET", "/api/chats?head=1&have=" + quote(json.dumps(["w-000", "gone", 7])))
        self.assertEqual((r["leave"], {x["id"] for x in r["enter"]}), (["gone"], now - {"w-000"}))
        self.assertEqual(self.call("GET", "/api/chats?head=1&have=oops")[0], 400)
        self.assertEqual(self.call("GET", "/api/chats?head=1")[0], 400)

    def test_head_diff_only_own(self):
        d = self.pf.chat_head_diff([], "a1")                          # 访客只拿到自己的
        self.assertEqual([r["id"] for r in d["enter"]], ["w-300"])
        d = self.pf.chat_head_diff(["w-300", "w-000"], "a1")
        self.assertEqual((d["enter"], d["leave"]), ([], ["w-000"]))
        self.assertNotIn("w-300", {r["id"] for r in self.pf.chat_head_diff([])["enter"]})

    def test_seen_returns_row(self):
        pf = self.pf
        self.serve()
        cid = "w-003"
        pf.channel.logs.append(cid, {"type": "user", "text": "问题"})
        pf.channel.logs.append(cid, {"type": "answer", "text": "回答", "state": "done"})
        self.assertTrue(pf.chat_view(cid)["unread"])
        code, r = self.call("POST", "/api/chat/seen", {"id": cid})
        self.assertEqual((code, r["id"], r["unread"], r["attention"]), (200, cid, False, None))
        self.assertEqual(self.call("POST", "/api/chat/seen", {"id": "nope"}), (200, {}))

    def test_chat_and_file_read_state_once_per_request(self):
        from ccim import peers, filesend
        from urllib.parse import urlencode
        pf = self.pf
        server = pf.serve()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        path = os.path.join(self.tmp.name, "sample.bin")
        with open(path, "wb") as f:
            f.write(b"abcdef")
        cid = "w-001"
        pf.channel.logs.append(cid, {"type": "file", "path": path})
        state = registry.state_path(pf.home)
        parse = registry._state_copy
        reads = []

        def counted(p):
            if p == state:
                reads.append(p)
            return parse(p)

        def get(url):
            reads.clear()
            with patch.object(registry, "_state_copy", counted):
                status, _, data = peers.local_request(pf, "GET", url)
            self.assertEqual(status, 200)
            self.assertLessEqual(len(reads), 1, url)
            return data

        url = "/api/chat?id=" + cid
        self.assertEqual(json.loads(get(url))["title"], "对话1")
        chats = pf.chats()
        chats[cid]["title"] = "更新后的标题"
        pf.store.write(chats)
        self.assertEqual(json.loads(get(url))["title"], "更新后的标题")
        part = "/api/file/part?" + urlencode(dict(chat=cid, path=path, start=2, len=3))
        self.assertEqual(filesend.parse_part(get(part))[1], b"cde")
        self.assertEqual(peers.local_request(pf, "GET", url, headers={"X-Account": "other"})[0], 403)
        self.assertEqual(peers.local_request(pf, "GET", part, headers={"X-Account": "other"})[0], 403)

    def test_message_inbox(self):
        pf = self.pf
        self.assertEqual(pf.inbox_rows()["rows"], [])
        self.assertEqual(pf.inbox_rows("a1")["rows"], [])
        other = agents.create(name="设计师")["id"]
        a = pf.new_chat(agent=self.agent, space={})
        regular = pf.new_chat(agent=self.agent)
        pf.channel.logs.append(regular, dict(type="user", text="普通对话"))
        pf.channel.logs.append(a, dict(type="user", text="定时运行", sched="s1"))
        self.assertEqual(pf.inbox_rows()["rows"], [])
        pf.channel.logs.append(a, dict(type="user", text="你好"))
        g = pf.new_chat(agent=self.agent, space={"name": "设计群", "members": [other], "icon": 0})
        rows = {r["id"]: r for r in pf.inbox_rows()["rows"]}
        self.assertEqual(set(rows), {a, g})
        self.assertEqual(rows[g]["members"], [other])
        self.assertEqual(rows[g]["space_icon"], 0)
        self.assertTrue(pf.chat_view(a)["space_started"])
        self.assertEqual(pf.inbox_rows("a1")["rows"], [])
        self.assertEqual(rows[a]["ask"], "你好")
        pf.channel.logs.append(a, dict(type="answer", text="嗯"))
        pf.channel.logs.append(a, dict(type="user", text="提醒 Boss 登录", sched="s1"))   # 定时任务那一轮的提示不进预览（#1076）
        self.assertEqual({r["id"]: r for r in pf.inbox_rows()["rows"]}[a]["ask"], "")

    def test_space_group_hush(self):
        """个人空间的群（#1097）：网页上手动发、没 @ 谁的话只记下；定时任务这类不带 typed 的照常交给群主。"""
        pf, P = self.pf, self.P
        other = agents.create(name="设计师")["id"]
        g = pf.new_chat(agent=self.agent, space={"name": "设计群", "members": [other], "icon": 0})
        a = pf.new_chat(agent=self.agent, space={})
        self.assertTrue(P.space_group(pf.meta(g)))
        self.assertFalse(P.space_group(pf.meta(a)))
        seen = []
        async def fake(cid, text, *args, **kw):
            seen.append((cid, kw.get("hush"), kw.get("call")))
        with patch.object(pf, "send", fake), patch.object(pf, "bg", lambda c: asyncio.run_coroutine_threadsafe(c, pf.loop).result(5)):
            P.send(pf, g, "你们怎么看", [], typed=True)
            P.send(pf, g, "@群主 你说", [], typed=True, call=True)
            P.send(pf, g, "定时任务", [])
            P.send(pf, a, "单聊", [], typed=True)
        self.assertEqual(seen, [(g, True, False), (g, True, True), (g, False, False), (a, False, False)])

    def test_http(self):
        server = self.pf.serve()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]

        def get(path):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
            c.request("GET", path, headers={"X-CCIM": "1", "Host": f"127.0.0.1:{port}"})
            r = c.getresponse()
            out = r.status, json.loads(r.read() or b"{}")
            c.close()
            return out
        st, inbox = get("/api/space?inbox=1")
        self.assertEqual(st, 200)
        self.assertTrue(inbox["inbox"])
        self.assertEqual(inbox["rows"], [])
        st, s = get("/api/state?local=1")
        self.assertEqual(st, 200)
        self.assertLess(len(s["chats"]), 60)
        self.assertTrue(s["chat_more"]["next"])
        st, pg = get("/api/chats?before=" + s["chat_more"]["next"].replace(" ", "%20").replace("|", "%7C"))
        self.assertEqual((st, len(pg["rows"])), (200, 50))
        st, ar = get("/api/chats?archived=1")
        self.assertEqual(sorted(r["id"] for r in ar["rows"]), ["w-005", "w-115"])


if __name__ == "__main__":
    unittest.main()
