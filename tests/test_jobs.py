"""群主给不在群里的 Agent 派任务（#960）：卡片、交回、接着做、卡住了告诉群主、别的电脑、重启后接上。不跑真实对话。"""
import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from ccim import groups, jobs, owed, people, session
from ccim.mentions import Mentions
from ccim.platform import Logs, Platform, Problem

HTML = os.path.join(os.path.dirname(__file__), "..", "ccim", "web.html")
AGENTS = {"boss": {"name": "群主"}, "mem": {"name": "成员"}, "dev": {"name": "开发"}, "comp": {"name": "员工", "staff": True}}


class FakeChat:
    def __init__(self):
        self.queue, self.current = [], None

    def submit(self, task):
        self.queue.append(task)


def platform(home, chats, me="pro"):
    pf = object.__new__(Platform)
    pf.meta_, pf.objs, pf.approvals = chats, {}, SimpleNamespace(pending={})
    pf.channel = SimpleNamespace(logs=Logs(home), progress_of={}, secrets={}, _emit=lambda cid, rec: None)
    pf.chats = pf.chats_view = lambda: pf.meta_
    pf.meta = lambda cid: pf.meta_.get(cid) or {}
    pf.store = SimpleNamespace(write=lambda c: None)
    pf.background, pf.works, pf.inbox, pf.held, pf.born = set(), set(), {}, {}, 0

    def bridge(cid):
        c = pf.objs.setdefault(cid, FakeChat())
        return SimpleNamespace(chat=lambda c_, t: c, chats={cid: c})
    pf._bridge = bridge
    pf.bridges = {"b": SimpleNamespace(approvals=pf.approvals, chats={})}
    n = iter(range(100))

    def new_chat(agent=None, title=None, parent=None, **kw):
        cid = f"w-{me}{next(n)}"
        pf.meta_[cid] = {"agent": agent, "title": title}
        return cid
    pf.new_chat = new_chat
    pf.chat_view = lambda cid: {"title": (pf.meta_.get(cid) or {}).get("title")}
    pf.peers = SimpleNamespace(cache={}, me={"id": me, "name": me}, machines=lambda: [{"id": me, "name": me, "me": True, "online": True}])
    pf.mentions = Mentions(pf)
    return pf


class JobTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dirs = [tempfile.TemporaryDirectory(), tempfile.TemporaryDirectory()]
        self.pf = platform(self.dirs[0].name, {"w-g": {"agent": "boss", "members": ["mem"], "title": "群"}})
        self.here = dict(AGENTS)
        for p in (mock.patch("ccim.agents.all_agents", lambda: self.here),
                  mock.patch("ccim.agents.get", lambda aid: dict(self.here[aid], id=aid) if aid in self.here else None),
                  mock.patch("ccim.agents.cwd", lambda a: "/tmp"), mock.patch("ccim.share.owner_map", lambda pf: {}),
                  mock.patch.object(people, "visible_map", lambda pf: {}),
                  mock.patch.object(jobs, "POLL", .02), mock.patch.object(jobs, "FAR_POLL", .02),
                  mock.patch.object(jobs, "SOON", .05), mock.patch.object(jobs, "GAP", 0)):
            p.start()
            self.addCleanup(p.stop)

    async def asyncTearDown(self):
        for t in list(self.pf.background):
            t.cancel()
        for d in self.dirs:
            d.cleanup()

    def tool(self, name, cid="w-g", depth=0):
        cur = session.Task("x")
        cur.depth = depth
        chat = SimpleNamespace(chat_id=cid, chat_type="p2p", b=SimpleNamespace(entry={}), _guest=lambda: None,
                               turn=SimpleNamespace(works=0, asks=0), current=(cur, None))
        return next(t for t in [session._start_work(chat, self.pf)] + session._ask_agent(chat, self.pf) if t.name == name)

    async def call(self, name, args, **k):
        r = await self.tool(name, **k).handler(args)
        return r.get("is_error"), r["content"][0]["text"]

    def rows(self, kind, cid="w-g", pf=None):
        return [r for r in (pf or self.pf).channel.logs.read(cid) if r.get("type") == kind]

    def approve(self, cid):
        p = SimpleNamespace(id="a1", chat_id=cid, name="Bash", inp={"command": "git push"}, future=asyncio.get_running_loop().create_future())
        self.pf.approvals.pending["a1"] = p
        return p

    async def test_ask_agent_sends_outsiders_to_start_work(self):
        self.pf.mentions.send = mock.AsyncMock(return_value={"rids": []})
        err, text = await self.call("ask_agent", {"to": ["开发"], "text": "看看"})
        self.assertTrue(err)
        self.assertIn("start_work", text)
        self.pf.mentions.send.assert_not_called()
        err, _ = await self.call("ask_agent", {"to": ["成员"], "text": "看看"})
        self.assertFalse(err)                                                   # 群成员照旧
        self.pf.meta_["m-w-g-mem"] = {"agent": "mem", "mention_of": "w-g"}
        err, text = await self.call("ask_agent", {"to": ["开发"], "text": "看看"}, cid="m-w-g-mem")
        self.assertTrue(err)
        self.assertIn("交给群主", text)
        self.pf.meta_["w-t"] = {"agent": "boss", "dispatched_from": "w-g"}       # 派不了任务的对话：照旧
        err, _ = await self.call("ask_agent", {"to": ["开发"], "text": "看看"}, cid="w-t")
        self.assertFalse(err)

    async def test_card_hand_back_and_follow_up(self):
        err, text = await self.call("start_work", {"agent": "开发", "text": "活动页用什么框架", "title": "选框架"})
        self.assertFalse(err, text)
        card, = self.rows("work")
        cid = card["chat"]
        self.assertIn(cid, text)
        self.assertEqual((card["agent"], card["state"], groups.known(self.pf.meta_["w-g"])), ("dev", "working", ["mem"]))
        self.pf.channel.logs.append(cid, {"type": "answer", "text": "用 Vue", "job": card["id"]})
        self.pf.channel.logs.append(cid, {"type": "file", "name": "a.png", "path": "/tmp/a.png", "job": card["id"]})
        self.pf.objs[cid].queue[0].finish("ok", "用 Vue")
        await asyncio.sleep(.1)
        self.assertEqual(self.rows("work")[0]["state"], "done")
        self.assertNotIn("jobs", self.pf.meta_["w-g"])
        self.assertTrue(self.pf.meta_[cid]["seen_at"])                          # 群主会说，任务对话不再标没看过
        t = self.pf.objs["w-g"].queue[0].on_start()
        self.assertIn("用 Vue", t)
        self.assertIn(cid, t)
        rep, = self.rows("report")
        self.assertEqual((rep["work"], rep["files"][0]["name"]), (card["id"], "a.png"))
        # 接着同一件
        err, text = await self.call("start_work", {"task": cid, "text": "改用 React 再比一下"})
        self.assertFalse(err, text)
        self.assertEqual(len(self.pf.objs[cid].queue), 2)
        self.assertIn("接着交代", self.pf.objs[cid].queue[1])
        self.assertEqual([(c["chat"], c["title"], c["state"]) for c in self.rows("work")], [(cid, "选框架", "done"), (cid, "选框架", "working")])
        self.pf.objs[cid].queue[1].finish("ok", "还是 Vue")
        await asyncio.sleep(.1)
        self.assertIn("还是 Vue", self.pf.objs["w-g"].queue[1].on_start())
        err, _ = await self.call("start_work", {"task": "w-别人的", "text": "x"})
        self.assertTrue(err)

    async def test_stuck_tells_main_once(self):
        await self.call("start_work", {"agent": "开发", "text": "推代码", "title": "推代码"})
        cid = self.rows("work")[0]["chat"]
        p = self.approve(cid)
        await asyncio.sleep(.3)
        self.assertEqual(self.rows("work")[0]["stuck"], "等你批准")
        self.assertEqual(len(self.pf.objs["w-g"].queue), 1)                      # 只说一次
        t = self.pf.objs["w-g"].queue[0].on_start()
        self.assertIn("git push", t)
        self.assertIn("卡住了", t)
        self.assertNotIn("交回", t)
        self.assertEqual(self.rows("report")[0]["state"], "stuck")
        p.future.set_result("allow")
        await asyncio.sleep(.1)
        self.assertIsNone(self.rows("work")[0]["stuck"])
        self.pf.objs[cid].queue[0].finish("ok", "推好了")
        await asyncio.sleep(.1)
        self.assertIn("已经过去了", self.pf.objs["w-g"].queue[-1].on_start())

    async def test_stuck_solved_before_main_speaks(self):
        await self.call("start_work", {"agent": "开发", "text": "推代码"})
        p = self.approve(self.rows("work")[0]["chat"])
        await asyncio.sleep(.2)
        p.future.set_result("allow")
        await asyncio.sleep(.1)
        self.assertIsNone(self.pf.objs["w-g"].queue[0].on_start())              # 用户已经点了：不说了
        self.assertEqual(self.rows("report"), [])

    async def test_quick_click_is_not_told(self):
        with mock.patch.object(jobs, "SOON", 5):
            await self.call("start_work", {"agent": "开发", "text": "推代码"})
            self.approve(self.rows("work")[0]["chat"])
            await asyncio.sleep(.15)
            self.assertEqual(self.rows("work")[0]["stuck"], "等你批准")          # 卡片马上标，群主先不说
            self.assertNotIn("w-g", self.pf.objs)

    async def test_hidden_from_other_people(self):
        with mock.patch.object(people, "visible_map", lambda pf: {"w-g": {"guest"}}):
            await self.call("start_work", {"agent": "开发", "text": "推代码"})
            self.approve(self.rows("work")[0]["chat"])
            await asyncio.sleep(.2)
            self.assertNotIn("git push", self.pf.objs["w-g"].queue[0].on_start())

    async def test_restart(self):
        await self.call("start_work", {"agent": "开发", "text": "跑长任务"})
        card = self.rows("work")[0]
        for t in list(self.pf.background):
            t.cancel()
        await asyncio.sleep(0)
        new = platform(self.dirs[0].name, self.pf.meta_)                        # 重启：内存里的都没了
        new.born = time.time()
        self.pf = new
        jobs.recover(new)
        await asyncio.sleep(.1)
        self.assertIn(card["id"], new.works)                                    # 还没人接着做，先等着
        again = session.Task("接着做")
        jobs.resumed(new, card["chat"], again, card["id"])
        again.finish("ok", "跑完了")
        await asyncio.sleep(.15)
        self.assertEqual(self.rows("work")[0]["state"], "done")
        self.assertIn("跑完了", new.objs["w-g"].queue[0].on_start())

    async def test_restart_nobody_resumes(self):
        await self.call("start_work", {"agent": "开发", "text": "跑长任务"})
        owed.book(self.pf).live.clear()
        await asyncio.sleep(.15)
        self.assertEqual(self.rows("work")[0]["state"], "lost")
        self.assertIn("没做完", self.pf.objs["w-g"].queue[0].on_start())

    # ----- 别的电脑 -----

    def link(self):
        """开发在 air 上：两个平台，请求直接转过去。"""
        far = platform(self.dirs[1].name, {}, me="air")
        there = {"dev": self.here.pop("dev")}
        loop, self.offline = asyncio.get_running_loop(), False
        from ccim.peers import Offline

        def forward(mid, method, path, body=b"", headers=None):
            async def run():
                mine, self.here = self.here, there                              # 那台只有开发
                try:
                    fn = {"/api/peer/job": lambda b: jobs.begin_far(far, b),
                          "/api/peer/job_state": lambda b: jobs.state(far, b["id"], b["chat"])}[path]
                    return 200, "", json.dumps(fn(json.loads(body))).encode()
                except Problem as e:
                    return 400, "", json.dumps({"error": str(e)}).encode()
                finally:
                    self.here = mine
            if self.offline:
                raise Offline()
            return asyncio.run_coroutine_threadsafe(run(), loop).result(5)
        self.pf.peers.forward = forward
        self.pf.peers.cache = {"air": {"caps": [jobs.CAP], "agents": [{"id": "dev", "name": "开发"}]}}
        self.pf.peers.machines = lambda: [{"id": "pro", "name": "pro", "me": True, "online": True},
                                          {"id": "air", "name": "Air", "me": False, "online": True}]
        far.peers.machines = lambda: [{"id": "pro", "name": "Pro"}, {"id": "air", "name": "Air"}]
        return far

    async def test_far(self):
        far = self.link()
        err, text = await self.call("start_work", {"agent": "开发", "text": "看看日志", "title": "看日志"})
        self.assertFalse(err, text)
        card, = self.rows("work")
        cid = card["chat"]
        self.assertEqual(card["machine"], "air")
        self.assertEqual((far.meta_[cid]["dispatched_from"], far.meta_[cid]["dispatched_machine"]), ("w-g", "pro"))
        self.assertIn("在「Pro」上", far.objs[cid].queue[0])
        self.offline = True                                                     # 断一会儿网：接着等
        await asyncio.sleep(.1)
        self.offline = False
        p = SimpleNamespace(id="a7", chat_id=cid, name="Bash", inp={"command": "sudo x"}, future=asyncio.get_running_loop().create_future())
        far.approvals.pending["a7"] = p
        await asyncio.sleep(.4)
        self.assertEqual(self.rows("work")[0]["stuck"], "等你批准")
        self.assertIn("sudo x", self.pf.objs["w-g"].queue[0].on_start())
        p.future.set_result("allow")
        far.objs[cid].queue[0].finish("ok", "日志没问题")
        await asyncio.sleep(.3)
        self.assertEqual(self.rows("work")[0]["state"], "done")
        self.assertIn("日志没问题", self.pf.objs["w-g"].queue[1].on_start())
        self.assertEqual(self.rows("report")[-1]["machine"], "air")
        err, text = await self.call("start_work", {"task": cid, "text": "再看一遍"})
        self.assertFalse(err, text)
        self.assertEqual(len(far.objs[cid].queue), 2)

    async def test_far_same_id_twice(self):
        far = self.link()
        body = {"id": "k-0123456789", "agent": "dev", "title": "t", "text": "做", "of": "w-g", "machine": "pro"}
        self.here = {"dev": AGENTS["dev"]}
        self.assertEqual(jobs.begin_far(far, body), jobs.begin_far(far, body))
        self.assertEqual(len(far.meta_), 1)
        for bad in ({"id": "x"}, {"of": "../x"}, {"text": ""}, {"agent": "nobody"}, {"again": "w-air0", "machine": "other"}):
            with self.assertRaises(Problem):
                jobs.begin_far(far, dict(body, **{"id": "k-aaaaaaaaaa", **bad}))

    async def test_old_machine_uses_ask_agent(self):
        self.link()
        self.pf.peers.cache["air"]["caps"] = []
        err, text = await self.call("start_work", {"agent": "开发", "text": "看看"})
        self.assertTrue(err)
        self.assertIn("ask_agent", text)
        self.pf.mentions.send = mock.AsyncMock(return_value={"rids": []})
        err, _ = await self.call("ask_agent", {"to": ["开发"], "text": "看看"})
        self.assertFalse(err)


@unittest.skipUnless(shutil.which("node"), "没有 node")
class WebTests(unittest.TestCase):
    def test_note_and_card(self):
        src = open(HTML, encoding="utf8").read()
        defs = "\n".join(re.search(p, src, re.S | re.M).group(0) for p in (
            r"^function workCard\(.*?^\}", r"^function reportHtml\(.*?^\}", r"^function taskNote\(.*?^\}"))
        js = r"""
const assert=require("node:assert/strict");
const agentFor=()=>({name:"开发",base:"claude"}), agName=a=>a.name, seal=()=>"", esc=s=>String(s), q=JSON.stringify, ICON={chev:""}, S={me:"m"}, ctxMachine="m";
const md=s=>s, workFiles=(f,c,m)=>`FILES ${c} ${m}`, chatById=()=>null, avHov=()=>"", timeActs=()=>"";
const work={type:"work",id:"k",chat:"w-t",title:"选框架",state:"working",task:true,stuck:"等你批准"};
const detail={log:[work]};
""" + defs + r"""
assert.match(workCard(work,"msg","m"),/卡住了：等你批准/);
assert.match(workCard({...work,stuck:null},"msg","m"),/进行中/);
const stuck={type:"report",task:true,work:"k",state:"stuck",stuck:"等你批准",chat:"w-t",title:"选框架"};
assert.match(reportHtml(stuck),/卡住了：等你批准/);
work.stuck=null; assert.match(reportHtml(stuck),/已经接着做了/);
const done=reportHtml({type:"report",task:true,work:"k",state:"done",chat:"w-t",title:"选框架",text:"原话原话",machine:"air",files:[{name:"a"}]});
assert.match(done,/已交付/); assert.doesNotMatch(done,/原话/); assert.match(done,/FILES w-t air/);
const near={type:"report",task:true,work:"k",state:"done",chat:"w-t",title:"选框架"};
detail.log=[work,{type:"answer"},near]; assert.equal(reportHtml(near),"");                              // 卡片就在上面：不重复
near.files=[{name:"a"}]; assert.match(reportHtml(near),/^<div class="msg task-note"><div class="work-out">FILES/); near.files=[];
detail.log=[work,{type:"user"},near]; assert.match(reportHtml(near),/已交付/);
assert.match(reportHtml({type:"report",chat:"w-o",title:"别的对话",text:"原话"}),/原话/);      // 别的对话发来的照旧
"""
        subprocess.run(["node", "-e", js], check=True)


if __name__ == "__main__":
    unittest.main()
