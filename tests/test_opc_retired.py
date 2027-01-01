"""一人公司下线之后（#945）：以前留下的数据原样留着。大群、和员工的固定窗口不进各个列表；
标成员工的 Agent 和别的 Agent 一样；整体状态里照样带着这台电脑主人的名字。不碰真实主目录。"""
import asyncio
import http.client
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

from ccim import agents, board, desk, jobs, multichat, people, registry, search, share

WEB = Path(__file__).resolve().parents[1] / "ccim/web.html"


class FakeBridge:
    def __init__(self):
        self.chats, self.got = {}, []

    async def on_message(self, inc):
        self.got.append(inc)


class OpcRetiredTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = os.path.realpath(self.tmp.name)
        ps = [patch.object(registry, "HOME", os.path.join(home, ".ccim")),
              patch.object(registry, "REG", os.path.join(home, ".ccim", "registry.json")),
              patch.dict(os.environ, {"HOME": home})]
        for p in ps:
            p.start()
            self.addCleanup(p.stop)
        from ccim import platform
        from ccim.peers import Peers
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
        pf.peers = Peers(pf)
        pf.external_chats = lambda *a, **k: []
        self.server = pf.serve()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]
        pf._bridge = lambda cid: FakeBridge()
        self.seed()

    def seed(self):
        """以前留下的：一家公司、大群、一个标成员工的 Agent 和它的固定窗口、它在大群里被 @ 的子对话；另有平常的 Agent 和对话。"""
        pf = self.pf
        self.dev = agents.create(name="写代码的")["id"]
        self.staff = agents.create(name="小林", role="管需求")["id"]
        with agents._locked():                # 现在的接口已经写不进 staff：照老数据的样子直接写文件
            data = agents._read()
            data[self.staff]["staff"] = True
            agents._write(data)
        self.plain = self.chat("修登录", agent=self.dev)
        self.temp = self.chat("随便聊聊")
        self.group = self.chat("琼光科技 大群", company="opc", members=[self.staff], title_auto=False)
        self.window = self.chat("小林", agent=self.staff, staff=self.staff, title_auto=False)
        self.sub = self.chat("小林", agent=self.staff, mention_of=self.group, ask={"from_chat": self.group})   # 大群里 @ 它的那一轮
        self.company = {"name": "琼光科技", "rules": "每天收工前在大群说进展", "group": self.group, "created": registry.now(),
                        "members": {self.staff: {"kind": "ai", "title": "产品经理", "boss": "", "chat": self.window,
                                                 "created": registry.now()}}}
        registry.write_state(pf.home, opc=self.company)

    def chat(self, title, agent=None, ask=None, **meta):
        """建一个对话，带一问一答（回答还没看过：平常的对话这样会进「等你处理」）。"""
        pf = self.pf
        cid = pf.call(pf.new_chat, agent=agent, title=title)
        if meta:
            chats = pf.chats()
            chats[cid].update(meta)
            pf.call(pf.store.write, chats)
        at = time.time() - 600
        pf.channel.logs.append(cid, {"type": "user", "id": "u1", "text": "周报写三句话", "at": at, **(ask or {})})
        pf.channel.logs.append(cid, {"type": "answer", "text": "好的，周报记下了", "at": at + 60, "done_at": at + 60})
        return cid

    def req(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        h = {"X-CCIM": "1", "Host": f"127.0.0.1:{self.port}", "Content-Type": "application/json"}
        c.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=h)
        r = c.getresponse()
        raw = r.read()
        c.close()
        try:
            return r.status, json.loads(raw or b"{}")
        except ValueError:
            return r.status, {}

    def ids(self, rows):
        return {r["id"] for r in rows}

    def test_left_chats_stay_out_of_lists(self):
        pf, left = self.pf, {self.group, self.window, self.sub}
        st, state = self.req("GET", "/api/state")
        self.assertEqual(st, 200, state)
        got = self.ids(state["chats"])
        self.assertTrue({self.plain, self.temp} <= got)                 # 平常的对话照常
        self.assertFalse(left & got)
        # 翻页、已完成、按标题搜、按标签取：都没有
        for q in ("", "?archived=1", "?q=" + quote("大群"), "?q=" + quote("小林"), "?groups=1", "?tag=*"):
            st, page = self.req("GET", "/api/chats" + q)
            self.assertEqual(st, 200, page)
            self.assertFalse(left & self.ids(page["rows"]), q)
        # 任务面板「等你处理」：平常的在，留下的不在
        st, b = self.req("GET", "/api/board")
        self.assertEqual(st, 200, b)
        self.assertTrue({self.plain, self.temp} <= self.ids(b["open"]))
        self.assertFalse(left & self.ids(b["open"]))
        self.assertEqual(board.board_kind(pf.channel.logs, self.group, pf.chats()[self.group]), None)
        self.assertEqual(board.board_kind(pf.channel.logs, self.window, pf.chats()[self.window]), None)
        st, t = self.req("GET", "/api/tasks?limit=50")                  # 给应用的任务接口（#1040）：同一个口径
        self.assertEqual(st, 200, t)
        got = json.dumps(t)
        self.assertIn(self.plain, got)
        self.assertFalse([c for c in left if c in got])
        self.assertEqual(pf.task_index.verify(), [])
        text = pf.call(board.overview, pf)                              # 总台、Agent 看的 overview
        self.assertIn("修登录", text)
        self.assertNotIn("大群", text)
        self.assertNotIn("小林", text)
        # 这个 Agent 的页面：固定窗口不列；现在和它新开的对话照常列
        new = pf.call(pf.new_chat, agent=self.staff, title="新开的")
        st, a = self.req("GET", "/api/agent?id=" + quote(self.staff))
        self.assertEqual(st, 200, a)
        self.assertEqual(self.ids(a["chats"]), {new})
        st, recent = self.req("GET", "/api/agent/recent?id=" + quote(self.staff))
        self.assertEqual(st, 200, recent)
        self.assertFalse(left & self.ids(recent["rows"]))
        # 搜对话：总台搜全部、这个 Agent 搜自己的，都搜不到；平常的搜得到
        self.assertFalse(left & set(search.sources(pf, search.ALL, None)))
        self.assertIn(self.plain, search.sources(pf, search.ALL, None))
        self.assertEqual(set(search.sources(pf, self.staff, None)), {new})
        # 推给网页的那一行：按不在列表里的算
        self.assertTrue(pf.rows.row(self.group).get("gone"))
        self.assertTrue(pf.rows.row(self.window).get("gone"))
        self.assertTrue(pf.rows.row(self.plain).get("row"))

    def test_data_left_untouched(self):
        pf = self.pf
        self.req("GET", "/api/state")
        self.req("GET", "/api/board")
        chats = pf.chats()
        self.assertEqual(chats[self.group].get("company"), "opc")
        self.assertEqual(chats[self.group].get("members"), [self.staff])
        self.assertEqual(chats[self.window].get("staff"), self.staff)
        self.assertEqual(registry.read_state(pf.home).get("opc"), self.company)
        self.assertTrue(agents.get(self.staff)["staff"])
        agents.update(self.staff, name="小林二号")                       # 改别的设置：老标记还在
        self.assertTrue(agents.get(self.staff)["staff"])
        self.assertNotIn("staff", agents.create(name="新来的", staff=True))   # 新的写不进这个标记
        for cid in (self.group, self.window):                           # 知道地址还能打开看
            st, d = self.req("GET", "/api/chat?id=" + quote(cid))
            self.assertEqual(st, 200, d)
            self.assertEqual([r["type"] for r in d["log"]], ["user", "answer"])

    def test_staff_agent_is_a_normal_agent(self):
        st, state = self.req("GET", "/api/state")
        self.assertEqual(st, 200, state)
        self.assertEqual({a["id"] for a in state["agents"]}, {self.dev, self.staff})
        self.assertIn(self.staff, [aid for aid, _, _ in desk.local_agents()])          # 总台能派给它
        self.assertEqual(multichat._target({"agent": self.staff})["agent"], self.staff)   # 能拉来一起回答
        self.assertTrue(jobs.takes(self.pf, self.staff))                                  # 能接别的 Agent 派的任务（#960）
        self.assertTrue(jobs.can_dispatch(self.pf.chats()[self.window]))                  # 留下的窗口打开后是普通对话，也能往外派
        html = WEB.read_text(encoding="utf-8")
        self.assertNotIn("S.staff", html)                               # 网页不再把它们从 Agent 列表里拆出去
        self.assertNotIn("a.staff", html)

    def test_owner_name_in_state(self):
        from ccim import platform
        st, state = self.req("GET", "/api/state")
        self.assertEqual(st, 200, state)
        self.assertEqual(state["owner_name"], people.owner_name())
        self.assertTrue(state["owner_name"])
        self.assertNotIn("opc", state)
        self.assertNotIn("opcs", state)
        guest = share.filter_state(self.pf, {"agents": [], "chats": [], "owner_name": "主人"}, "g1")
        self.assertNotIn("owner_name", guest)                           # 访客拿不到主人的名字
        self.assertEqual(platform.state(self.pf, None)["owner_name"], people.owner_name())

    def test_old_api_gone(self):
        for method, path in (("POST", "/api/opc/save"), ("POST", "/api/opc/hire"), ("GET", "/api/opc/people")):
            st, _ = self.req(method, path, {"fields": {"name": "x"}} if method == "POST" else None)
            self.assertEqual(st, 404, path)
        self.assertEqual(registry.read_state(self.pf.home).get("opc"), self.company)


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class OpcRetiredWebTests(unittest.TestCase):
    def setUp(self):
        self.html = WEB.read_text(encoding="utf-8")

    def test_account_name(self):
        """「当前账号」叫什么：服务器上的账号名 > 当前这台电脑主人的名字 > 「我」；访客不拿主人的名字。"""
        i = self.html.index("const accountName =")
        code = self.html[i:self.html.index("function meSet(", i)]
        subprocess.run(["node", "-e", "let S = {};\nconst ME = {nick: ''};\n" + code + """
const assert = require("node:assert/strict");
assert.equal(accountName(), "我");
S = {me: "m1", owner_name: "李雷"};
assert.equal(accountName(), "李雷");
assert.equal(myName(), "李雷");
ME.nick = "小李"; assert.equal(myName(), "小李"); ME.nick = "";
S = {me: "m2", owner_name: "李雷", machine_info: {m1: {owner_name: "李雷"}, m2: {owner_name: "韩梅梅"}}};
assert.equal(accountName(), "韩梅梅");                 // 服务器上打开：当前那台电脑的
S = {me: "m2", machine_info: {m2: {owner_name: "韩梅梅"}}, account: {id: "a1", name: "小王"}};
assert.equal(accountName(), "小王");
S.account.name = ""; assert.equal(accountName(), "韩梅梅");
S = {me: "m1", guest: {root: "/tmp"}, owner_name: "李雷"};
assert.equal(accountName(), "我");
S = {me: "m2", machine_info: {m2: {guest: {root: "/tmp"}}}};
assert.equal(accountName(), "我");
"""], check=True)

    def test_page_gone(self):
        html = self.html
        self.assertNotRegex(html, r"(?<!/)\bopc[A-Z(]")                        # 后来加的代码里也没有再用它的
        for gone in ("renderOpc", "opcMe", "/api/opc", "一人公司（#470）"):
            self.assertNotIn(gone, html)
        self.assertIn('if (/^#\\/opc(\\/|\\?|$)/.test(location.hash)) history.replaceState(null, "", "#/agents");', html)   # 老地址转去 AI 员工页
        i = html.index("const projAgents =")
        code = html[i:html.index("const agentOf =", i)]
        subprocess.run(["node", "-e", code + """
const assert = require("node:assert/strict");
const S = {agents: [{id: "dev"}, {id: "old", staff: true}, {id: "mate", mate: true}]};
assert.deepEqual(projAgents().map(a => a.id), ["dev", "old"]);      // 以前标成员工的：在「AI 员工」页里
"""], check=True)


if __name__ == "__main__":
    unittest.main()
