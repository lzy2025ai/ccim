"""定时任务的结果写进笔记（#847）：认结果、块的格式、写在任务行下面的规则（和 Obsidian 插件一致），
等后台任务做完才写、没有「标题：」不写，执行记录、按仓库过滤和版本号。不跑真实对话（会话换成假的）。"""
import asyncio
import datetime as dt
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from ccim import agents, bridge, notewrite, registry, schedules, share

T = "^t-ab12"


def put(doc, body="标题：好消息\n正文一\n\n正文二", agent="写手"):
    a, b, ins, found = notewrite.placement(doc, "t-ab12", notewrite.callout(agent, body, "任务"))
    return doc[:a] + ins + doc[b:], found


class PlacementTests(unittest.TestCase):
    def test_result_of(self):
        self.assertIsNone(notewrite.result_of("Waiting on 破局 to come back."))
        self.assertEqual(notewrite.result_of("先说两句\n**标题：** 周报\n内容"), "**标题：** 周报\n内容")

    def test_callout(self):
        self.assertEqual(notewrite.callout("写|手]", "**标题：周报**\n\n一\n\n二\n", "x"),
                         "> [!agent|写手|new]- 周报\n> 一\n>\n> 二")

    def test_list_child_spaces(self):
        doc, found = put(f"- [ ] @写手 每天 08:30 看消息 {T}\n- 下一项\n")
        self.assertTrue(found)
        self.assertEqual(doc, f"- [ ] @写手 每天 08:30 看消息 {T}\n  > [!agent|写手|new]- 好消息\n  > 正文一\n"
                              "  >\n  > 正文二\n- 下一项\n")
        self.assertNotIn("\t", doc)

    def test_replace_same_agent(self):
        doc, _ = put(f"- 任务 {T}\n- 下一项\n")
        doc, _ = put(doc, "标题：新的\n第二次")
        self.assertEqual(doc, f"- 任务 {T}\n  > [!agent|写手|new]- 新的\n  > 第二次\n- 下一项\n")
        doc, _ = put(doc, "标题：别人的", agent="助理")          # 别的 Agent 另起一块
        self.assertIn("[!agent|写手|new]- 新的", doc)
        self.assertIn("[!agent|助理|new]- 别人的", doc)

    def test_paragraph(self):
        doc, _ = put(f"任务 {T}\n后面的话\n")
        self.assertEqual(doc, f"任务 {T}\n> [!agent|写手|new]- 好消息\n> 正文一\n>\n> 正文二\n\n后面的话\n")
        doc, _ = put(doc, "标题：再来")
        self.assertEqual(doc, f"任务 {T}\n> [!agent|写手|new]- 再来\n\n后面的话\n")

    def test_missing_task_goes_to_end(self):
        doc, found = put("别的内容\n")
        self.assertFalse(found)
        self.assertTrue(doc.startswith("别的内容\n\n> [!agent|写手|new]- 好消息"))

    def test_day_name(self):
        d = dt.datetime(2026, 3, 5)
        self.assertEqual(notewrite.day_name("YYYY-MM-DD", d), "2026-03-05")
        self.assertEqual(notewrite.day_name("YYYY/M/D [日记]", d), "2026/3/5 日记")

    def test_dest_checks(self):
        with self.assertRaises(ValueError):
            notewrite.clean_dest({"kind": "append", "vault": "/v", "path": "../x.md"})
        with self.assertRaises(ValueError):
            notewrite.clean_dest({"kind": "below", "vault": "/v", "path": "a.md"})
        self.assertEqual(notewrite.clean_dest({"kind": "below", "vault": "/v/", "path": "/a/b", "block": "^t-ab12"}),
                         {"kind": "below", "vault": "/v", "path": "a/b.md", "block": "t-ab12"})

    def test_write_kinds(self):
        with tempfile.TemporaryDirectory() as v:
            now = dt.datetime(2026, 12, 18, 8, 30)
            w = notewrite.write({"kind": "daily", "vault": v, "daily": {"folder": "日记", "format": "YYYY-MM-DD"}},
                                "写手", "标题：早报\n内容", "早报", now)
            self.assertEqual(w["path"], "日记/2026-12-18.md")
            self.assertTrue(w["block"].startswith("r-"))
            w2 = notewrite.write({"kind": "append", "vault": v, "path": "日记/2026-12-18.md"}, "写手", "标题：再一条", "x", now)
            text = open(os.path.join(v, w["path"]), encoding="utf-8").read()
            self.assertEqual(text, f"> [!agent|写手|new]- 早报\n> 内容\n\n^{w['block']}\n\n> [!agent|写手|new]- 再一条\n\n^{w2['block']}\n")
            os.makedirs(os.path.join(v, "收件"))
            a = notewrite.write({"kind": "folder", "vault": v, "path": "收件"}, "写手", "标题：一", "看/消息", now)
            b = notewrite.write({"kind": "folder", "vault": v, "path": "收件"}, "写手", "标题：二", "看/消息", now)
            self.assertEqual((a["path"], b["path"]), ("收件/看 消息 2026-12-18 0830.md", "收件/看 消息 2026-12-18 0830 2.md"))
            with self.assertRaises(notewrite.WriteError):
                notewrite.write({"kind": "below", "vault": v, "path": "没有.md", "block": "t-ab12"}, "写手", "标题：x", "x", now)

    def test_daily_template(self):
        with tempfile.TemporaryDirectory() as v:
            now = dt.datetime(2026, 12, 18, 8, 5)
            os.makedirs(os.path.join(v, "000-日记", "模板"))
            with open(os.path.join(v, "000-日记", "模板", "日记模板.md"), "w", encoding="utf-8") as f:
                f.write("# {{title}}\n日期 {{date}} {{time}} · {{date:YYYY年M月D日}} {{ time:HH时 }}\n<% tp.date.now() %>\n## 记录\n")
            dest = notewrite.clean_dest({"kind": "daily", "vault": v,
                                         "daily": {"folder": "000-日记", "format": "YYYY-MM-DD", "template": "000-日记/模板/日记模板"}})
            self.assertEqual(dest["daily"]["template"], "000-日记/模板/日记模板.md")
            w = notewrite.write(dest, "写手", "标题：早报", "早报", now)
            self.assertIsNone(w["note"])
            with open(os.path.join(v, w["path"]), encoding="utf-8") as f:
                text = f.read()
            self.assertEqual(text, "# 2026-12-18\n日期 2026-12-18 08:05 · 2026年12月18日 08时\n<% tp.date.now() %>\n## 记录\n\n"
                                   f"> [!agent|写手|new]- 早报\n\n^{w['block']}\n")
            w2 = notewrite.write(dest, "写手", "标题：午报", "午报", now)     # 已经有了：照旧追加，不再套模板
            with open(os.path.join(v, w2["path"]), encoding="utf-8") as f:
                self.assertEqual(f.read().count("# 2026-12-18"), 1)
            gone = dict(dest, daily=dict(dest["daily"], template="没有的模板.md"))
            w3 = notewrite.write(gone, "写手", "标题：x", "x", now + dt.timedelta(days=1))
            self.assertEqual(w3["note"], "找不到日记模板，建了空白日记")
            with open(os.path.join(v, w3["path"]), encoding="utf-8") as f:
                self.assertTrue(f.read().startswith("> [!agent|写手|new]- x"))
            with self.assertRaises(ValueError):
                notewrite.clean_dest({"kind": "daily", "vault": v, "daily": {"format": "YYYY-MM-DD", "template": "../外面.md"}})


class FakeChat:
    """先停下来说一句「等后台」（后台任务还在），过一会儿后台做完，再交出带「标题：」的结果。"""
    script = []

    def __init__(self, b, chat_id, chat_type, fork_from=None):
        self.b, self.chat_id = b, chat_id
        self.busy, self.worker = False, None

    async def stop(self):
        return False

    def submit(self, task, reply_to=None, message_id=None):
        self.b.save(self.chat_id, session_id="S-" + self.chat_id)
        FakeChat.prompt = str(task)

        async def run():
            ch = self.b.channel
            first, later = FakeChat.script
            await ch.progress(self.chat_id, {"state": "done", "steps": [], "elapsed": 1, "said": []})
            if later is not None:
                ch.bg_of[self.chat_id] = [{"desc": "查破局", "start": 1}]
            await ch.send_text(self.chat_id, first)
            task.finish("ok", first)
            if later is not None:
                await asyncio.sleep(0.3)
                ch.bg_of.pop(self.chat_id, None)       # 后台做完，Claude 自己又开一轮交出结果
                await ch.progress(self.chat_id, {"state": "done", "steps": [], "elapsed": 1, "said": []})
                await ch.send_text(self.chat_id, later)
        asyncio.ensure_future(run())
        return 0


class ScheduleNoteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = os.path.realpath(self.tmp.name)
        ps = [patch.object(registry, "HOME", os.path.join(home, ".ccim")),
              patch.object(registry, "REG", os.path.join(home, ".ccim", "registry.json")),
              patch.dict(os.environ, {"HOME": home}),
              patch.object(bridge.Bridge, "chat_class", lambda self: FakeChat),
              patch.object(schedules, "SETTLE_GAP", 0.1), patch.object(schedules, "SETTLE_POLL", 0.05)]
        for p in ps:
            p.start()
            self.addCleanup(p.stop)
        from ccim import platform
        self.P = platform
        h = os.path.join(home, ".ccim", "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18984}
        pf = self.pf = platform.Platform(h, entry)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        pf.channel.events.tag = lambda ev: share.tag(pf, ev)
        pf.loop = asyncio.new_event_loop()
        threading.Thread(target=pf.loop.run_forever, daemon=True).start()
        self.addCleanup(pf.loop.call_soon_threadsafe, pf.loop.stop)
        self.aid = agents.create(name="写手", dir=home)["id"]
        self.vault = os.path.join(home, "笔记库")
        os.makedirs(self.vault)
        self.note = os.path.join(self.vault, "计划.md")
        with open(self.note, "w", encoding="utf-8") as f:
            f.write(f"- [ ] @写手 每天 08:30 看消息 {T}\n- 下一项\n")

    def save(self, **kw):
        pf = self.pf
        f = dict({"name": "看消息", "prompt": "看看有没有新消息", "freq": "daily", "time": "08:30", "app": "obsidian",
                  "target": {"kind": "agent", "id": self.aid},
                  "dest": {"kind": "below", "vault": self.vault, "path": "计划.md", "block": "t-ab12"},
                  "origin": {"vault": self.vault, "path": "计划.md", "block": "t-ab12"}}, **kw)
        return pf.call(pf.schedules.save, None, f)["id"]

    def go(self, sid, rid="r1"):
        pf = self.pf
        s = pf.call(pf.schedules.get, sid)

        async def go():
            pf.channel.logs.append(pf.schedules._log(sid), {"type": "run", "id": f"{sid}:{rid}", "state": "working", "at": time.time()})
            await pf.schedules._run(sid, f"{sid}:{rid}", s)
        asyncio.run_coroutine_threadsafe(go(), pf.loop).result(10)
        return pf.call(pf.schedules.detail, sid)["runs"][0]

    def test_waits_for_background_then_writes(self):
        FakeChat.script = ["Waiting on 破局 to come back.", "标题：群里 3 条新消息\n第一条"]
        sid = self.save()
        r = self.go(sid)
        self.assertIn("标题：", FakeChat.prompt)
        self.assertEqual(r["state"], "done")
        self.assertEqual(r["wrote"], {"path": "计划.md", "block": "t-ab12"})
        text = open(self.note, encoding="utf-8").read()
        self.assertIn("  > [!agent|写手|new]- 群里 3 条新消息\n  > 第一条\n- 下一项", text)
        self.assertNotIn("Waiting", text)
        self.assertTrue(r["chat"].startswith(f"s-{sid}-"))
        FakeChat.script = ["标题：第二天\n只有一条", None]          # 第二天：换掉任务行下面那块
        self.go(sid, "r2")
        text = open(self.note, encoding="utf-8").read()
        self.assertEqual(text.count("[!agent|写手"), 1)
        self.assertIn("第二天", text)

    def test_no_title_not_written(self):
        FakeChat.script = ["我查完了，没什么新的。", None]
        r = self.go(self.save())
        self.assertEqual((r["state"], r["write_error"], r["text"]), ("error", "没拿到结果", "没拿到结果"))
        self.assertNotIn("[!agent", open(self.note, encoding="utf-8").read())

    def test_missing_note(self):
        FakeChat.script = ["标题：x", None]
        sid = self.save(dest={"kind": "below", "vault": self.vault, "path": "改名了.md", "block": "t-ab12"})
        r = self.go(sid)
        self.assertEqual(r["state"], "error")
        self.assertIn("找不到这篇笔记", r["write_error"])

    def test_save_rules(self):
        pf = self.pf
        cid = pf.call(pf.new_chat, agent=self.aid)
        with self.assertRaises(schedules.Problem):
            self.save(target={"kind": "chat", "id": cid})
        sid = self.save(session="same")
        self.assertEqual(pf.schedules.all()[sid]["session"], "new")
        f = {k: v for k, v in pf.schedules.all()[sid].items() if k not in ("dest", "origin", "app")}
        f["prompt"] = "改一下要做的事"
        pf.call(pf.schedules.save, sid, f)                          # 网页的编辑表单不带写入位置：留着
        self.assertEqual(pf.schedules.all()[sid]["dest"]["path"], "计划.md")
        with self.assertRaises(schedules.Problem):
            pf.call(pf.schedules.save, sid, dict(f, target={"kind": "chat", "id": cid}))
        pf.call(pf.schedules.save, sid, dict(f, dest=None))          # 传 null 去掉
        self.assertIsNone(pf.schedules.all()[sid]["dest"])

    def test_list_vault_and_ver(self):
        pf = self.pf
        a = self.save()
        b = pf.call(pf.schedules.save, None, {"name": "别的", "prompt": "做点事", "freq": "daily", "time": "09:00",
                                              "target": {"kind": "agent", "id": self.aid}})["id"]
        full = self.P.schedule_list(pf, None, {})
        self.assertEqual({x["id"] for x in full["schedules"]}, {a, b})
        mine = self.P.schedule_list(pf, None, {"vault": self.vault + "/"})
        self.assertEqual([x["id"] for x in mine["schedules"]], [a])
        self.assertEqual(mine["schedules"][0]["origin"]["block"], "t-ab12")
        self.assertEqual(self.P.schedule_list(pf, None, {"ver": full["ver"]}), {"ver": full["ver"], "same": True})
        pf.call(pf.schedules.toggle, a, False)
        self.assertIn("schedules", self.P.schedule_list(pf, None, {"ver": full["ver"]}))

    def test_keeps_recent_runs(self):
        pf = self.pf
        sid = self.save()
        with patch.object(schedules, "RUN_RECORDS", 3):
            for i in range(5):
                FakeChat.script = [f"标题：第 {i} 次", None]
                self.go(sid, f"r{i}")
        runs = pf.call(pf.schedules.detail, sid)["runs"]
        self.assertEqual([r["id"].split(":")[1] for r in runs], ["r4", "r3", "r2"])


if __name__ == "__main__":
    unittest.main()
