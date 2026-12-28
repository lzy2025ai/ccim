"""/cn2en（#973）：单个对话、群聊里开关中英翻译，可以指定底座；群里 @ 的成员也翻译。不调用真实模型。"""
import asyncio
import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ccim import agents, commands, registry, translate
from ccim.session import Speaker, Task


class OwnTests(unittest.TestCase):
    def test_lookup(self):
        chats = {"g": {"translate": {"on": True}}, "m": {"mention_of": "g"}, "s": {"side_of": "g"},
                 "m2": {"mention_of": "g", "translate": {"on": False}}, "x": {}, "群": {"translate": {"on": True}}}
        self.assertEqual([translate.own(chats.get, c) for c in ("g", "m", "s", "m2", "x", "没有", "群|话题")],
                         [{"on": True}, {"on": True}, {"on": True}, {"on": False}, None, None, {"on": True}])

    def test_tag_keeps_type(self):
        for p in (Speaker("说明\n改一下", "a1"), "说明\n改一下"):
            q = translate.said(p, "改一下", "u-1", app={"on": True})
            self.assertEqual((q, translate.want(q).raw), ("说明\n改一下", "改一下"))
        self.assertEqual(translate.said(Speaker("改一下", "a1"), "改一下", app={"on": True}).fence, "a1")
        self.assertIsNone(translate.want(translate.said("改一下", "改一下", app={"on": False})))
        self.assertEqual(commands._bases_in("claude code、codex"), ["claude", "codex"])
        self.assertIsNone(commands._bases_in("codex 看下这个"))


class PlatformTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = os.path.realpath(self.tmp.name)
        for p in (patch.object(registry, "HOME", os.path.join(home, ".ccim")), patch.dict(os.environ, {"HOME": home}),
                  patch.object(registry, "REG", os.path.join(home, ".ccim", "registry.json"))):
            p.start()
            self.addCleanup(p.stop)
        translate._done.clear()
        from ccim import platform
        from ccim.peers import Peers
        h = os.path.join(home, ".ccim", "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18979}
        pf = self.pf = platform.Platform(h, entry)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        pf.loop = asyncio.new_event_loop()
        threading.Thread(target=pf.loop.run_forever, daemon=True).start()
        self.addCleanup(pf.loop.call_soon_threadsafe, pf.loop.stop)
        pf.peers = Peers(pf)
        self.main, self.cx, self.cc = (agents.create(name=n, base=b)["id"] for n, b in (("主", "claude"), ("码", "codex"), ("克", "claude")))
        self.asked = []

        async def ask(prompt, text):
            self.asked.append(text)
            return "Look at this" if translate.HAN.search(text) else "看完了，没有问题。"
        for p in (patch.object(translate, "_ask", ask), patch("ccim.dsh.read_key", lambda: "")):   # 不碰这台电脑上真的 Key
            p.start()
            self.addCleanup(p.stop)
        self.cid = pf.call(pf.new_chat, agent=self.main)

    def cmd(self, text, cid=None):
        cid, out = cid or self.cid, []

        async def go():
            b = self.pf._bridge(cid)

            async def say(s):
                out.append(s)
            self.assertTrue(await commands.handle(b, b.chat(cid, "p2p"), text, None, say=say))
        self.pf.run(go())
        return out[0]

    def on(self, cid=None, base=None):
        return self.pf.channel.tr_on(cid or self.cid, base)

    def test_one_chat(self):
        other = self.pf.call(self.pf.new_chat, agent=self.main)
        self.assertFalse(self.on())
        self.assertIn("已打开这个对话", self.cmd("/cn2en"))
        self.assertEqual((self.on(), self.on(other)), (True, False))
        self.assertIn("已关掉", self.cmd("/中译英"))
        translate.save({"on": True})                      # 设置里打开了：这个对话单独关着
        self.assertEqual((self.on(), self.on(other)), (False, True))
        self.assertIn("跟随设置，现在是开", self.cmd("/cn2en 默认"))
        self.assertTrue(self.on())
        self.assertIn("已关掉", self.cmd("/cn2en"))   # 跟随设置开着的，直接发就是关
        self.assertIn("没有改", self.cmd("/cn2en codex"))
        self.assertFalse(self.on())
        self.assertIn("没看懂", self.cmd("/cn2en 帮我看看"))
        self.assertIn("已打开", self.cmd("/cn2en Claude Code"))
        self.assertEqual(self.pf.chat_detail(self.cid)["translate"],
                         {"on": True, "bases": ["claude"], "show": "zh", "own": True})

    def test_app_chat_left_alone(self):
        chats = self.pf.chats()
        chats[self.cid]["app"] = {"id": "x", "name": "应用"}
        self.pf.store.write(chats)
        self.assertIn("由应用决定", self.cmd("/cn2en"))
        self.assertFalse(self.on())

    def group(self):
        from ccim import groups
        self.pf.call(groups.set_members, self.pf, self.cid, [self.cx, self.cc], []) if hasattr(groups, "set_members") else None
        chats = self.pf.chats()
        chats[self.cid]["members"] = [self.cx, self.cc]
        self.pf.store.write(chats)
        tasks = {}

        class Fake:
            """成员的会话：记下交给它的内容，按译好的英文答一句。"""
            turn = current = None

            def __init__(s, sub):
                s.sub = sub

            def submit(s, task):
                async def go():
                    w = translate.want(task)
                    en = await w.start() if w else None
                    if w:
                        self.pf.channel.translated(w.chat, w.mid, {"en": en})
                    tasks[s.sub] = w.put(task, en) if w else str(task)
                    text = "I read it and everything is fine." if w else "看完了。"
                    self.pf.channel.logs.append(s.sub, {"type": "answer", "text": text, "steps": [], "state": "done"})
                    task.finish("ok", text)
                asyncio.ensure_future(go())
        real = self.pf._bridge

        def bridge(cid):
            b = real(cid)
            return b if not str(cid).startswith("m-") else SimpleNamespace(chat=lambda sub, kind: Fake(sub), chats={}, saved=b.saved)
        return tasks, patch.object(self.pf, "_bridge", bridge)

    def ask(self, text, to):
        r = self.pf.run(self.pf.mentions.send(self.cid, text, to))
        for _ in range(100):
            rows = {x["agent"]: x for x in self.pf.channel.logs.read(self.cid) if x.get("type") == "mention" and x["msg"] == r["id"]}
            if len(rows) == len(to) and all(x["state"] != "queued" and not (x.get("tr") or {}).get("wait") for x in rows.values()):
                break
            time.sleep(0.05)
        return rows, next(x for x in self.pf.channel.logs.read(self.cid) if x.get("id") == r["id"])

    def test_group_members(self):
        tasks, p = self.group()
        with p, patch.object(self.pf.mentions, "sync_perm", lambda *a: asyncio.sleep(0)), \
                patch.object(self.pf.mentions, "workspaces", lambda *a, **k: asyncio.sleep(0, {})):
            rows, q = self.ask("看下这个", [self.cx, self.cc])
            self.assertTrue(all("tr" not in r for r in rows.values()))
            self.assertIn("群里", self.cmd("/cn2en"))
            rows, q = self.ask("再看下这个", [self.cx, self.cc])
            self.assertEqual({r["tr"]["zh"] for r in rows.values()}, {"看完了，没有问题。"})
            self.assertEqual(q["tr"], {"en": "Look at this"})
            self.assertEqual(self.asked.count("再看下这个"), 1)     # @ 了两个人只译一次
            self.assertTrue(all(t.startswith(translate.HEAD) and "Look at this" in t for t in tasks.values()))
            self.assertIn("只对 Codex 生效", self.cmd("/cn2en codex"))
            rows, q = self.ask("第三次看", [self.cx, self.cc])
            self.assertEqual((rows[self.cx]["tr"], "tr" in rows[self.cc]), ({"zh": "看完了，没有问题。"}, False))
            self.assertIn("第三次看", tasks[self.pf.mentions.sub(self.cid, self.cc)])

    def test_member_alone(self):
        sub = self.pf.call(self.pf.mentions._ensure, self.cid, self.cx, None, "群")
        self.group()
        self.assertFalse(self.pf.mentions._tr_on(self.cid, self.cx, sub))
        self.assertIn("「码」的中英翻译：", self.cmd("/cn2en", sub))
        self.assertEqual([self.pf.mentions._tr_on(self.cid, a, s) for a, s in ((self.cx, sub), (self.cc, None))], [True, False])
        self.cmd("/cn2en 关")                          # 对整个群重新设：它单独设的不再算
        self.assertFalse(self.pf.mentions._tr_on(self.cid, self.cx, sub))
        translate.save({"on": True})
        self.cmd("/cn2en 默认")
        self.assertTrue(self.pf.mentions._tr_on(self.cid, self.cc))
        self.assertFalse(self.pf.mentions._tr_on(self.cid, self.cc, crowd=True))   # 几个人的群聊只看群里有没有打开
        self.cmd("/cn2en 开")
        self.assertTrue(self.pf.mentions._tr_on(self.cid, self.cc, crowd=True))

    def test_carry(self):
        async def go():
            old = translate.said("改一下", "改一下", app={"on": True})
            return translate.want(translate.carry(Task("说明 " + old), old)).raw, translate.want(translate.carry(Task("x"), "x"))
        self.assertEqual(asyncio.run(go()), ("改一下", None))


if __name__ == "__main__":
    unittest.main()
