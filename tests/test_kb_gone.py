"""知识库拿掉以后（#948）：磁盘上留着的库、对话里记的 kbs、设置里的开关都原样不动，带着它们的老对话照常用；
平台 Skill 在几台电脑之间照样同步，和还没升级的电脑之间互相叫对方同步也还通。不跑真实对话，不碰真实主目录。"""
import asyncio
import http.client
import inspect
import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from ccim import agents, bridge, registry, share, skills

LIB = "k0000000001"
NEW, OLD = "/api/skills/sync_now", "/api/kb/sync_now"


def stand_in(mod, **over):
    """模块的替身：只换掉 over 里的名字，别的照旧。只挂在 platform 模块上，不动全局的。"""
    class StandIn:
        def __getattr__(self, k):
            return getattr(mod, k)
    s = StandIn()
    for k, v in over.items():
        setattr(s, k, v)
    return s


class Inline:
    """平台里另起线程做的事，测试里当场做完。"""
    def __init__(self, target=None, **kw):
        self.target = target

    def start(self):
        self.target()


class FakePeers:
    def __init__(self, machines, reply):
        self.all, self.reply, self.calls = machines, reply, []

    def machines(self, *a, **k):
        return self.all

    def forward(self, mid, method, path, body=b"", headers=None):
        self.calls.append((mid, method, path))
        return self.reply(mid, method, path, body)


class KbGoneTests(unittest.TestCase):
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
        from ccim.peers import Peers
        self.platform = platform
        h = os.path.join(home, ".ccim", "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18992}
        pf = self.pf = platform.Platform(h, entry)
        self.on_change = skills.ON_CHANGE[-1]          # 这个平台登记的「Skill 改了以后要做的事」
        self.addCleanup(skills.ON_CHANGE.remove, self.on_change)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        pf.channel.events.tag = lambda ev: share.tag(pf, ev)
        pf.loop = asyncio.new_event_loop()
        threading.Thread(target=pf.loop.run_forever, daemon=True).start()
        self.addCleanup(pf.loop.call_soon_threadsafe, pf.loop.stop)
        pf.peers = Peers(pf)
        pf.external_chats = lambda *a, **k: []
        pf.sync_wake = threading.Event()
        self.aid = agents.create(name="写代码的")["id"]
        self.kept = self.old_data()

    # ----- 以前留下的东西 -----

    def old_data(self):
        """磁盘上留着的知识库：一个库、一条内容、删除记录，设置里开关还开着。返回 {文件: 内容}。"""
        d = os.path.join(registry.HOME, "kb")
        files = {os.path.join(d, LIB, "_lib.json"): json.dumps({"name": "踩坑记录", "desc": "", "color": "qing", "created": 1, "updated": 2}),
                 os.path.join(d, LIB, "e0000000001.md"): '<!-- ccim {"id": "e0000000001", "title": "端口被占", "updated": 3} -->\n# 端口被占\n\n换一个\n',
                 os.path.join(d, "_tombstones.json"): json.dumps({"k0000000002": 4})}
        for path, text in files.items():
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
        registry.set_global(kb="on")
        return files

    def assert_old_data_kept(self):
        for path, text in self.kept.items():
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(), text, path)
        self.assertEqual(sorted(os.listdir(os.path.join(registry.HOME, "kb", LIB))), ["_lib.json", "e0000000001.md"])
        self.assertEqual(registry.global_config().get("kb"), "on")

    def old_chat(self, **new):
        """以前挂过知识库的对话：meta 里还记着 kbs。"""
        at = time.time() - 600
        cid = self.pf.call(self.pf.new_chat, **new)
        logs = self.pf.channel.logs
        logs.append(cid, {"type": "user", "id": "u1", "text": "第一个问题", "at": at})
        logs.append(cid, {"type": "answer", "text": "一", "at": at + 10, "fork": {"sid": "s1", "at": "uuid-1"}})
        chats = self.pf.chats()
        chats[cid].update(session_id="s1", title="老对话", kbs=[LIB])
        self.pf.store.write(chats)
        return cid, at

    def serve(self):
        server = self.pf.serve()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_address[1]

    def req(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        h = {"X-CCIM": "1", "Host": f"127.0.0.1:{self.port}", "Content-Type": "application/json"}
        c.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=h)
        r = c.getresponse()
        out = r.status, json.loads(r.read() or b"{}")
        c.close()
        return out

    # ----- 带着 kbs 的老对话 -----

    def test_old_chat_opens_forks_and_sides(self):
        pf = self.pf
        cid, at = self.old_chat(agent=self.aid)
        self.serve()
        self.assertNotIn("kbs", pf.chat_view(cid))
        st, d = self.req("GET", f"/api/chat?id={cid}")
        self.assertEqual(st, 200, d)
        self.assertEqual([r["type"] for r in d["log"]], ["user", "answer"])
        self.assertNotIn("kbs", d)
        st, s = self.req("GET", "/api/state?local=1")
        self.assertEqual(st, 200, s)
        new = pf.fork_chat(cid, 1, at=at + 10)["id"]                  # 分叉
        self.assertEqual(pf.chats()[new]["fork_from"], "s1")
        side = pf.run(pf.side_chat(cid))                              # 侧边对话
        self.assertEqual(pf.chats()[side]["side_of"], cid)
        self.assertEqual(self.req("GET", f"/api/chat?id={new}")[0], 200)
        self.assertEqual(pf.chats()[cid]["kbs"], [LIB])               # 原来记的不动
        self.assert_old_data_kept()

    def test_old_chat_talks_and_becomes_agent(self):
        pf = self.pf
        cid, _ = self.old_chat(temp={"base": "claude"})
        got = []

        async def on_message(self_b, inc):
            got.append(inc.text)
        with patch.object(bridge.Bridge, "on_message", on_message):
            pf.run(pf.send(cid, "接着说"), 10)
        self.assertEqual(got, ["接着说"])
        self.assertEqual(pf.channel.logs.read(cid)[-1]["text"], "接着说")
        pf.run(pf.adopt_chat(cid, self.aid))                          # 保存为 Agent
        m = pf.chats()[cid]
        self.assertEqual((m["agent"], m["kbs"]), (self.aid, [LIB]))
        self.assertNotIn("kbs", pf.chat_view(cid))
        self.assert_old_data_kept()

    # ----- 接口没了，留下的数据不动 -----

    def test_endpoints_are_gone(self):
        cid, _ = self.old_chat(agent=self.aid)
        self.serve()
        for path in ("/api/kb", f"/api/kb/lib?id={LIB}", f"/api/kb/entry?lib={LIB}&id=e0000000001", "/api/kb/search?q=x"):
            self.assertEqual(self.req("GET", path), (404, {"error": "not found"}), path)
        for path, body in (("/api/kb/lib/save", {"name": "新的"}), ("/api/kb/lib/delete", {"id": LIB}),
                           ("/api/kb/entry/save", {"lib": LIB, "title": "x", "content": "y"}),
                           ("/api/kb/entry/delete", {"lib": LIB, "id": "e0000000001"}),
                           ("/api/chat/kbs", {"id": cid, "kbs": []}), ("/api/kb_on", {"on": False})):
            self.assertEqual(self.req("POST", path, body), (404, {"error": "not found"}), path)
        self.assertEqual(self.pf.chats()[cid]["kbs"], [LIB])
        self.assert_old_data_kept()

    def test_old_peers_asking_for_the_list_get_no_list(self):
        """还没升级的电脑每 30 秒来要一次知识库清单：回的不是 200，它那头就跳过这一次，什么都不拉、不删。"""
        self.serve()
        st, out = self.req("GET", "/api/kb/manifest")
        self.assertEqual(st, 404)
        self.assertFalse({"items", "tombs"} & set(out))
        self.assertEqual(self.req("POST", "/api/kb/export", {"keys": [LIB]})[0], 404)
        self.assert_old_data_kept()

    # ----- 平台 Skill 照样同步 -----

    def skill_on_another_machine(self, name):
        """另一台电脑上装了一个 Skill：返回它的清单和整包内容。"""
        d = os.path.join(self.home, "src", name)
        os.makedirs(d)
        with open(os.path.join(d, "SKILL.md"), "w", encoding="utf-8") as f:
            f.write(f"---\nname: {name}\ndescription: {name} 的说明\n---\n正文")
        with patch.object(registry, "HOME", os.path.join(self.home, "另一台", ".ccim")), patch.object(skills, "ON_CHANGE", []):
            skills.import_path(d)
            return skills.manifest(), skills.export([name])

    def one_pass(self):
        """同步循环跑一遍就停。"""
        class Stop(Exception):
            pass

        class Once:
            def wait(self, timeout=None):
                raise Stop

            def clear(self):
                pass
        self.pf.sync_wake = Once()
        with patch.object(self.platform, "time", stand_in(time, sleep=lambda s: None)):
            with self.assertRaises(Stop):
                self.pf._skill_sync_loop()

    def test_skill_sync_still_pulls(self):
        manifest, blob = self.skill_on_another_machine("demo")
        self.assertEqual(skills.listing(), [])

        def reply(mid, method, path, body):
            if (method, path) == ("GET", "/api/skills/manifest"):
                return 200, "application/json", json.dumps(manifest).encode()
            if (method, path) == ("POST", "/api/skills/export"):
                self.assertEqual(json.loads(body), {"keys": ["demo"]})
                return 200, "application/json", json.dumps(blob).encode()
            return 404, "application/json", b'{"error": "not found"}'
        pf = self.pf
        pf.peers = FakePeers([{"id": "me", "name": "这台", "me": True, "online": True},
                              {"id": "m2", "name": "另一台", "me": False, "online": True},
                              {"id": "m3", "name": "关着的", "me": False, "online": False}], reply)
        q = pf.channel.events.subscribe()
        self.one_pass()
        self.assertEqual(pf.peers.calls, [("m2", "GET", "/api/skills/manifest"), ("m2", "POST", "/api/skills/export")])
        self.assertEqual([m["name"] for m in skills.listing()], ["demo"])
        self.assertEqual(q.get(timeout=2)["type"], "skills")
        pf.peers.calls.clear()
        self.one_pass()                                               # 已经一样了：只问清单
        self.assertEqual(pf.peers.calls, [("m2", "GET", "/api/skills/manifest")])
        self.assert_old_data_kept()

    def test_skill_sync_is_started_with_the_platform(self):
        self.assertIn("target=self._skill_sync_loop", inspect.getsource(self.platform.Platform.attach))

    def test_skill_change_wakes_other_machines(self):
        """新版本的电脑认新名字；还没升级的只认老名字，新名字不通就换老名字再叫一次。"""
        def reply(mid, method, path, body):
            ok = path in (NEW, OLD) if mid == "new" else path == OLD
            return (200, "application/json", b"{}") if ok else (404, "application/json", b'{"error": "not found"}')
        pf = self.pf
        pf.peers = FakePeers([{"id": "me", "name": "这台", "me": True, "online": True},
                              {"id": "new", "name": "升级了的", "me": False, "online": True},
                              {"id": "old", "name": "没升级的", "me": False, "online": True},
                              {"id": "off", "name": "关着的", "me": False, "online": False}], reply)
        with patch.object(self.platform, "threading", stand_in(threading, Thread=Inline)), \
                patch.object(skills, "ON_CHANGE", [self.on_change]):      # 别的测试留下的平台不跟着跑
            skills.changed()
        self.assertEqual(pf.peers.calls, [("new", "POST", NEW), ("old", "POST", NEW), ("old", "POST", OLD)])

    def test_other_machines_can_wake_this_one(self):
        """别的电脑改了 Skill 来叫这台马上同步：新名字、没升级的电脑用的老名字都认。"""
        self.serve()
        for path in (OLD, NEW):
            self.pf.sync_wake.clear()
            self.assertEqual(self.req("POST", path, {}), (200, {}))
            self.assertTrue(self.pf.sync_wake.is_set(), path)


if __name__ == "__main__":
    unittest.main()
