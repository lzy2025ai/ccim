"""应用在用的接口、推送、嵌入消息的约定（#541）：照 contract/ 里的样例核对真实返回。

这里不过，说明改动会弄坏已经接入的应用：字段只加不改。要加新字段就在样例里加；真要改、要删，先和各应用的负责人说好。
平台是真的（临时主目录、真的 HTTP 接口），底座换成 fake_acp_agent.py。"""
import asyncio
import json
import os
import re
import shutil
import subprocess
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ccim import board
from ccim.board import refresh_brief
from ccim.session import Turn
from tests import contract
from tests.contract_env import BASE, PlatformCase

ROOT = Path(__file__).resolve().parents[1]
HTTP = {e["id"]: e for e in contract.load("http.json")["endpoints"]}
EVENTS = contract.load("events.json")["events"]


class RealTests(PlatformCase):
    """从登记到定时任务走一遍，每个接口都用样例里的请求。"""

    def setUp(self):
        super().setUp()
        self.http, self.push, self.done = contract.Book(), contract.Book(), set()
        for e in HTTP.values():
            if "response" in e:
                self.http.add(e["id"], e["response"], e)
        for e in EVENTS:
            self.push.add(e["id"], e["sample"], e)
        self.notes = os.path.join(self.home, "笔记库")
        os.makedirs(self.notes)
        self.swap = {"/Users/me/notes": self.notes}      # 样例里的编号、路径 → 真的

    def fill(self, v):
        if isinstance(v, dict):
            return {k: self.fill(x) for k, x in v.items()}
        if isinstance(v, list):
            return [self.fill(x) for x in v]
        if isinstance(v, str):
            for a, b in self.swap.items():
                v = v.replace(a, b)
        return v

    def send(self, spec, **over):
        """照样例发一次，返回 (状态码, 内容)。over 改掉 body 或 query 里的字段。"""
        q, b = self.fill(spec.get("query") or {}), self.fill(spec.get("body"))
        (q if b is None else b).update(over)
        from urllib.parse import urlencode
        path = spec["path"] + ("?" + urlencode(q) if q else "")
        return self.raw(spec.get("method") or "GET", path, spec["body_raw"].encode() if "body_raw" in spec else b, **(spec.get("headers") or {}))

    def go(self, id_, **over):
        e = HTTP[id_]
        st, d = self.send(e, **over)
        self.assertEqual(st, 200, (id_, d[:300]))
        self.done.add(id_)
        return self.http.check(id_, json.loads(d)) if "response" in e else d

    def answered(self, n):
        self.until(lambda: len([e for e in self.events if e.get("type") == "answer" and e.get("chat") == self.cid]) >= n, f"第 {n} 个回答")
        self.until(lambda: not self.pf.chats()[self.cid].get("busy"), "这一轮结束")

    def test_all(self):
        # 登记、底座和 Agent
        self.assertFalse(self.go("appconn-info")["connected"])
        self.key = self.go("appconn-connect")["key"]
        self.assertTrue(self.go("appconn-info")["connected"])
        self.swap["agent-1a2b"] = writer = self.go("agent-save", fields={**HTTP["agent-save"]["body"]["fields"], "base": BASE})["id"]
        self.swap["agent-3c4d"] = helper = self.agent("助理")
        self.listen()
        self.assertEqual(self.go("appagent-bind")["bound"], writer)
        self.assertEqual({a["id"] for a in self.go("appagent")["agents"]}, {writer, helper})
        self.assertEqual(self.go("appagent")["other_machines"], [])          # 只有这一台
        me = self.pf.peers.me["id"]
        far = HTTP["appagent"]["response"]["other_machines"][0]
        view = {"machines": [{"id": me, "name": "本机", "me": True, "online": True}, {"id": far["id"], "name": far["name"], "me": False, "online": True}],
                "agents": [{"id": writer, "name": "写手", "machine": me}, *[dict(a, machine=far["id"], cwd="/x") for a in far["agents"]]]}
        with patch.object(self.pf.peers, "machines", return_value=view["machines"]), \
                patch("ccim.platform.shared_state", lambda pf, acct, local: view):
            self.assertEqual(self.go("appagent")["other_machines"], [far])   # 别的电脑上的 Agent 按电脑分组（#1081）
        self.assertEqual(self.go("chat-new", temp={**self.fill(HTTP["chat-new"]["body"]["temp"]), "bound": True})["agent"], writer)
        self.assertIsNone(self.go("appagent-bind", agent=None)["bound"])

        # 临时对话：带附件发一句，边做边推进度，答完
        self.cid = self.swap["w-0123456789"] = self.go("chat-new", temp={**self.fill(HTTP["chat-new"]["body"]["temp"]), "base": BASE})["id"]
        up = self.go("upload")
        self.go("chat-send", files=[{k: up[k] for k in ("key", "name", "size")}], text="hello")
        self.answered(1)
        self.assertEqual(self.go("tasks")["fresh_total"], 1)        # 答完没看：算一条新回答
        # 干着活：改了文件、停一下、卡住、要批准
        with patch.object(Turn, "stalled", lambda t: ("s1", "运行：sleep 999", 180)):
            self.go("chat-send", text="slow", files=[])
            self.until(lambda: next((e for e in self.events if e.get("text") == "working" and e.get("stall")), None), "带 stall 的进度")
        Path(self.notes, "a.md").write_text("新\n", encoding="utf-8")
        self.assertTrue(self.go("chat")["busy"])
        self.assertEqual([r["id"] for r in self.go("tasks")["busy"]], [self.cid])
        with patch.dict(self.pf.channel.progress_of, {self.cid: {"state": "working", "steps": ["运行：make"]}}):
            self.assertEqual(self.go("tasks-detail")["busy"][0]["steps"], ["运行：make"])   # 带这一轮最近几步（#1095）
        self.go("chat-skip")
        self.assertTrue(self.go("chat-stop")["stopped"])
        self.answered(2)
        self.go("chat-send", text="narrate, please ask", files=[])
        card = self.until(lambda: next((e for e in self.events if e.get("type") == "card" and e.get("buttons")), None), "确认卡片")
        self.event("progress", chat=self.cid, steps=["运行：rm -rf build"], state="working")
        self.assertTrue(self.go("chat")["progress"])
        asking = self.go("tasks-detail")                            # 停在等批准上：算等你处理，不算在干活（#1028）
        self.assertEqual(([r["id"] for r in asking["busy"]], [(r["id"], r["attention"]) for r in asking["waiting"]]), ([], [(self.cid, "ask")]))
        self.go("chat-action", mid=card["id"], value=card["buttons"][0]["value"])
        self.answered(3)
        self.assertEqual(self.go("chat-action", mid=card["id"], value=card["buttons"][0]["value"])["toast"], "这个请求已经处理过了")
        # @ 别的 Agent：进度在它的子对话里
        self.go("chat-mention", text="@助理 narrate, please ask")
        sub = self.until(lambda: next((e for e in self.events if e.get("type") == "card" and e.get("sub") and e.get("buttons")), None), "群成员的确认卡片")
        self.event("progress", chat=sub["sub"], steps=["运行：rm -rf build"], state="working")
        self.assertTrue(self.go("chat")["sub_progress"])
        self.go("chat-action", mid=sub["id"], value=sub["buttons"][0]["value"])
        self.event("mention", state="done")
        # 文件、应用、聊天记录、要密码、起标题
        ch, Path_ = self.pf.channel, Path(self.notes, "报告.pdf")
        Path_.write_bytes(b"%PDF")

        async def extra():
            await ch.send_file(self.cid, str(Path_))
            await ch.send_app(self.cid, {"id": "todo", "name": "待办"})
            await ch.send_chatlog(self.cid, {"title": "群聊记录", "items": [{"name": "小明", "text": "好的"}]})
            await ch.send_text(self.cid, "额度用完了，刷新后接着做。")
            job = asyncio.ensure_future(ch.ask_secret(self.cid, "launchctl load x", "要开机启动", 5))
            await asyncio.sleep(0.05)
            return job
        self.pf.run(extra())

        async def named(*a, **kw):
            return "整理好了三篇", "整理笔记", None
        with patch.object(board, "make_brief", named), patch.object(board, "_brief_lock", None):
            self.pf.run(refresh_brief(self.pf, self.cid))
        self.event("brief")
        d = self.go("chat")
        self.assertIn(b"%PDF", self.go("file", path=str(Path_)))
        turn = next(r["turn"] for r in reversed(d["log"]) if r.get("turn"))
        self.assertTrue(self.go("turn-diff", turn=turn)["files"])
        Path(self.notes, "a.md").write_text("又改了\n", encoding="utf-8")
        self.go("turn-revert", turn=turn)

        # 列表、标记、设置
        self.go("chat-seen")
        self.go("chat-set", value="opus")
        self.go("chat-mark", changes={"title": "整理笔记", "pin": True})
        os.makedirs(os.path.join(self.notes, "资料"))
        self.go("chat-kb-dir")
        self.assertEqual([r["id"] for r in self.go("chats")["rows"]], [self.cid])
        self.assertEqual([r["id"] for r in self.go("tasks")["waiting"]], [self.cid])
        self.assertTrue(self.go("tasks-detail")["waiting"][0]["answer"])               # 带最近一条回答（#1095）
        self.go("chat-mark")                                       # 样例里的：后台任务、不在应用里显示
        self.assertEqual(self.go("tasks")["waiting"], [])          # 后台任务不进任务
        self.assertEqual(self.go("chats")["rows"], [])
        self.go("slash")
        skill = Path(self.notes, ".claude/skills/weekly/SKILL.md")
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: weekly\ndescription: 写周报\n---\n", encoding="utf-8")
        self.assertIn("weekly", [x["name"] for x in self.go("slash")["skills"]])
        seen = Path(self.home, ".claude/projects/x/s.jsonl")
        seen.parent.mkdir(parents=True)
        seen.write_text(json.dumps({"cwd": self.notes}) + "\n", encoding="utf-8")
        self.assertEqual(self.go("recent")["folders"][0]["path"], self.notes)
        self.go("global-dsh-key")
        self.go("avatar")

        # 定时任务
        self.swap["s0123456789"] = sid = self.go("schedule-save")["id"]
        self.go("schedule-toggle")
        self.assertFalse(self.go("schedule-list")["schedules"][0]["on"])
        self.go("schedule-toggle", on=True)
        self.go("schedule-run")
        self.until(lambda: self.go("schedule")["runs"][0]["state"] != "working", "定时任务跑完")
        logs, name = self.pf.channel.logs, self.pf.schedules._log(sid)
        logs.append(name, {"type": "run", "id": sid + ":r2", "state": "done", "at": time.time(), "done_at": time.time(), "elapsed": 3.2, "chat": "s-1", "text": "标题：早报",
                           "wrote": {"path": "早报.md", "block": "r-0a1b2c"}, "write_error": None, "write_note": "没找到这一行，写在了末尾"})
        self.go("schedule")
        ver = self.go("schedule-list")["ver"]
        self.go("schedule-list-same", ver=ver)
        self.go("schedule-delete")
        self.go("chat-delete")

        # 出错时
        for e in HTTP.values():
            if "error" in e:
                x = e["error"]
                st, d = self.send({**e, **{k: v for k, v in x.items() if k in ("path", "query", "body")}})
                self.assertEqual(st, x["status"], (e["id"], d))
                if "error" in x:
                    self.assertEqual(json.loads(d), {"error": x["error"]})
        self.assertEqual(self.api("GET", "/api/none"), (404, {"error": "not found"}))
        self.assertEqual(self.raw("GET", "/api/appagent?app=demo", **{"X-CCIM": ""})[0], 403)

        kinds = {e["id"] for e in EVENTS}
        for ev in list(self.events):
            if ev.get("type") in kinds:
                self.push.check(ev["type"], ev)
        self.assertEqual(self.http.problems + self.push.problems, [])
        self.assertEqual(set(HTTP) - self.done, set())
        self.assertEqual(self.http.missed() + self.push.missed(), [])       # 样例里写的每个字段都真的见到过


class EmbedTests(unittest.TestCase):
    """嵌入页和应用之间的消息。"""

    @classmethod
    def setUpClass(cls):
        cls.html = (ROOT / "ccim/web.html").read_text(encoding="utf-8")
        cls.embed = contract.load("embed.json")

    def cut(self, a, b):
        i = self.html.index(a)
        return self.html[i:self.html.index(b, i)]

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js")
    def test_messages(self):
        page = "\n".join([self.cut("const APP = {init: null", "// 顶上的薄栏"), self.cut("function appKeyHeader()", "\n"),
                          "function hostMicOf(){ " + self.cut("const hostMic =", "//") + " return hostMic; }"])
        js = (ROOT / "tests/embed_page.js").read_text(encoding="utf-8").replace("/*PAGE*/", page)
        p = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=30, env={**os.environ, "EMBED": json.dumps(self.embed)})
        self.assertEqual(p.returncode, 0, p.stderr[-3000:])
        r = json.loads(p.stdout)
        self.assertEqual(r["unread"], [])                          # 应用发来的每个字段页面都还在用
        book, live = contract.Book(), {m["type"] for m in r["said"]}
        for m in self.embed["to_app"]:
            if m["type"] in live:
                book.add(m["type"], m, {"nullable": self.embed["nullable"].get(m["type"])})
        for m in r["said"]:
            if m["type"] in book.shapes:
                book.check(m["type"], m)
        self.assertEqual(book.problems, [])
        self.assertEqual(book.missed(), [])
        self.assertEqual(live, {m["type"] for m in self.embed["to_app"]} - self.OTHERS)
        self.assertEqual(r["said"][0]["caps"], self.embed["caps"])

    OTHERS = {"open_file", "mic_stop", "turn_reverted", "kb_removed"}          # 从页面别处发的：看代码里写了哪些字段

    def test_every_type_listed(self):
        sent = re.findall(r'appSay\("(\w+)"(?:, \{([^}]*)\})?', self.html)
        self.assertEqual({t for t, _ in sent}, {m["type"] for m in self.embed["to_app"]})
        for m in self.embed["to_app"]:
            if m["type"] in self.OTHERS:
                for t, body in sent:
                    if t == m["type"]:
                        keys = {x.split(":")[0].strip() for x in body.split(",")}
                        self.assertEqual(set(m) - {"ccim", "type"} - keys, set(), t)
        got = set(re.findall(r'm\.type === "(\w+)"', self.cut("function appMsg(", "\n}\n"))) - {"mic_data"}
        self.assertEqual(got, {m["type"] for m in self.embed["to_page"]})

    def test_documented(self):
        """样例里的消息、字段、接口都写进了接入文档。"""
        doc = (ROOT / "docs/应用接入.md").read_text(encoding="utf-8")
        for m in self.embed["to_page"] + self.embed["to_app"]:
            for k in [m["type"], *(k for k in m if k not in ("ccim", "type"))]:
                self.assertTrue(f"`{k}" in doc, f"没写 {m['type']} 的 {k}")
        for k in self.embed["url"]:
            self.assertIn(f"`{k}", doc)
        for e in HTTP.values():
            self.assertTrue(e["path"].replace("01-navigator", "<名字>") in doc, f"没写 {e['path']}")
        for e in EVENTS:
            for k in e["sample"]:
                self.assertTrue(f"`{k}" in doc, f"没写推送 {e['id']} 的 {k}")


class OnlyGrowTests(unittest.TestCase):
    """样例只许加：和 main 上的比，少了字段、改了类型、一定有的变成不一定有都不行。"""

    def test_against_main(self):
        for name in sorted(p.name for p in contract.DIR.glob("*.json")):
            p = subprocess.run(["git", "show", f"origin/main:contract/{name}"], cwd=ROOT, capture_output=True, text=True)
            if p.returncode:                                       # main 上还没有这份，或者没有 git 记录
                continue
            self.assertEqual(contract.broken(contract.flat(json.loads(p.stdout)), contract.flat(contract.load(name))), [], name)

    def test_finds_breaks(self):
        """核对的工具自己要靠得住：改坏几种，都查得出来。"""
        for name in sorted(p.name for p in contract.DIR.glob("*.json")):
            self.assertEqual(contract.broken(contract.flat(contract.load(name)), contract.flat(contract.load(name))), [])

        def http(fn):
            d = contract.load("http.json")
            fn({e["id"]: e for e in d["endpoints"]}, d)
            return contract.broken(contract.flat(contract.load("http.json")), contract.flat(d))
        self.assertTrue(http(lambda e, d: d["endpoints"].pop()))
        self.assertTrue(http(lambda e, d: e["chat"]["response"]["log"][1].pop("steps")))
        self.assertTrue(http(lambda e, d: e["chat"]["response"].update(busy="yes")))
        self.assertTrue(http(lambda e, d: e["chats"]["nullable"].append("rows[].id")))
        self.assertTrue(http(lambda e, d: e["chat-send"].update(path="/api/chat/say")))
        self.assertTrue(http(lambda e, d: e["chat-new"]["body"]["temp"].pop("note")))
        self.assertEqual(http(lambda e, d: e["chat"]["response"].update(mood="好")), [])
        shape = contract.Shape({"a": 1, "log": [{"type": "x", "b": "s"}, {"type": "y", "c": [[0, "s"]]}]}, {"nullable": ["a"]}, set())
        self.assertEqual(shape.check({"a": None, "log": [{"type": "x", "b": "t", "more": 1}, {"type": "z"}], "new": 1}), [])
        self.assertEqual(len(shape.check({"log": [{"type": "x"}, {"type": "y", "c": [["0", "s"]]}]})), 3)


if __name__ == "__main__":
    unittest.main()
