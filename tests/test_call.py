"""和总台语音通话（#1139）：对着假的语音服务走完整通电话——接通、字幕、交代事情、补充、查进度、取消、做完汇报、挂断、手机不见了。
假服务照百炼 Qwen-Audio-Live 文档的事件格式收发；真的语音服务没在这里测。"""
import asyncio
import json
import os
import threading
import time
import unittest

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from ccim import agents, call
from tests.contract_env import PlatformCase

OFFER = "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n"


class FakeLive:
    """假的语音服务：记下收到的，测试里主动发事件。"""

    def __init__(self):
        self.got, self.head, self.ws, self.mode, self.n = [], None, None, "ok", 0
        self.loop = asyncio.new_event_loop()
        ready = threading.Event()

        async def main():
            async def check(conn, req):
                self.head = req.headers
                if req.headers.get("Authorization") != "Bearer sk-right-key-0001":
                    return conn.respond(401, "no")
            self.srv = await serve(self.on, "127.0.0.1", 0, process_request=check)
            self.port = self.srv.sockets[0].getsockname()[1]
            ready.set()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        asyncio.run_coroutine_threadsafe(main(), self.loop)
        ready.wait(10)

    async def on(self, ws):
        self.ws = ws
        async for raw in ws:
            m = json.loads(raw)
            self.got.append(m)
            if m["type"] == "session.update":
                if self.mode == "error":
                    await ws.send(json.dumps({"type": "error", "event_id": "x", "error": {"message": "bad sdp"}}))
                elif self.mode == "ok":
                    await ws.send(json.dumps({"type": "session.updated", "event_id": "u1", "session": {
                        "id": "s", "transport": {"type": "rtc", "sdp": "v=0\no=answer\n"}}}))
            elif m["type"] == "session.close":
                try:
                    await ws.send(json.dumps({"type": "session.closed", "event_id": "c1", "usage": {"active_seconds": 3}}))
                except ConnectionClosed:
                    pass

    def send(self, kind, **body):
        self.n += 1
        ev = {"type": kind, "event_id": body.pop("event_id", f"e{self.n}"), **body}
        asyncio.run_coroutine_threadsafe(self.ws.send(json.dumps(ev)), self.loop).result(5)

    def find(self, kind, **want):
        return [m for m in self.got if m["type"] == kind and all(m.get(k) == v for k, v in want.items())]

    def stop(self):
        self.loop.call_soon_threadsafe(self.loop.stop)


class CallTests(PlatformCase):
    def setUp(self):
        super().setUp()
        self.live = FakeLive()
        self.addCleanup(self.live.stop)
        call.save({"key": "sk-right-key-0001", "workspace": "ws-1"})
        c = call.config()
        c["url"] = f"ws://127.0.0.1:{self.live.port}/live"
        with open(call._path(), "w") as f:
            json.dump(c, f)
        self.dev = agents.create(name="开发", base="hermes")
        self.dev = self.dev["id"] if isinstance(self.dev, dict) else self.dev
        self.asked, self.stopped, self.reply = [], [], None
        pf = self.pf
        real = pf._bridge

        class Chat:
            def __init__(s, cid):
                s.cid = cid

            def submit(s, task):
                self.asked.append((s.cid, str(task)))
                asyncio.ensure_future(self._desk(s.cid, task))
        pf._bridge = lambda cid: type("B", (), {"chats": {}, "chat": lambda s, c, t, *a: Chat(c)})() if cid else real(cid)

        async def stop(cid):
            self.stopped.append(cid)
            return True
        pf.stop_chat = stop

    async def _desk(self, cid, task):
        """总台的替身：按 self.reply 派一件活，然后回答。"""
        await asyncio.sleep(0.05)
        ans = "好了"
        if self.reply:
            ans = self.reply(cid)
        ch = self.pf.channel
        ch._emit(cid, ch.logs.append(cid, {"type": "answer", "text": ans, "state": "ok"}))
        task.finish("ok", ans)

    def until(self, fn, secs=8):
        t = time.time()
        while time.time() - t < secs:
            v = fn()
            if v:
                return v
            time.sleep(0.02)
        self.fail("等不到")

    def dial(self):
        st, d = self.api("POST", "/api/call/start", {"sdp": OFFER})
        self.assertEqual(st, 200, d)
        self.call = next(iter(self.pf.calls.values()))
        self.desk = d["desk"]
        return d

    def work(self, title="修登录"):
        cid = self.pf.new_chat(agent=self.dev, title=title)
        rec = {"type": "work", "id": "k-" + title, "chat": cid, "agent": self.dev, "title": title, "state": "working", "desk": "new", "start": time.time()}
        self.pf.works.add(rec["id"])
        self.pf.channel._emit(self.desk, self.pf.channel.logs.append(self.desk, rec))
        return rec

    def new(self, op="d1", text="让开发修一下登录", said="让开发修下登录"):
        self.live.send("session.delegation.created", delegation_id=op, summary=text,
                       context={"summary": "", "messages": [{"role": "user", "content": said}]})

    # 接通

    def test_start(self):
        d = self.dial()
        self.assertEqual(d["sdp"], "v=0\r\no=answer\r\n")
        s = self.live.find("session.update")[0]["session"]
        self.assertEqual(s["transport"], {"type": "rtc", "sdp": OFFER})
        self.assertEqual(s["delegation"], {"type": "client"})
        self.assertEqual([t["name"] for t in s["tools"]], ["progress", "show"])
        self.assertIn("没有等用户处理的事", s["instructions"])
        self.assertTrue(self.live.head["X-Session-Id"].startswith("sess_"))

    def test_greets_once_after_audio_is_up(self):
        d = self.dial()
        self.api("POST", "/api/call/ping", {"id": d["id"]})
        self.assertFalse(self.live.find("session.commentary.append"))
        for _ in range(2):
            self.api("POST", "/api/call/ping", {"id": d["id"], "on": True})
        self.until(lambda: self.live.find("session.commentary.append", content=call.HELLO))
        time.sleep(0.1)
        self.assertEqual(len(self.live.find("session.commentary.append")), 1)

    def test_wrong_key(self):
        call.save({"key": "sk-wrong-key-0001"})
        st, d = self.api("POST", "/api/call/start", {"sdp": OFFER})
        self.assertEqual(st, 400)
        self.assertIn("API Key", d["error"])
        self.assertEqual(self.pf.calls, {})

    def test_service_refuses(self):
        self.live.mode = "error"
        st, d = self.api("POST", "/api/call/start", {"sdp": OFFER})
        self.assertEqual(st, 400)
        self.assertIn("bad sdp", d["error"])
        self.assertEqual(self.pf.calls, {})

    def test_no_key(self):
        call.save({"key": ""})
        self.assertIn("语音通话", self.api("POST", "/api/call/start", {"sdp": OFFER})[1]["error"])

    def test_second_call_replaces_first(self):
        a = self.dial()
        b = self.dial()
        self.assertNotEqual(a["id"], b["id"])
        self.assertEqual(self.api("POST", "/api/call/ping", {"id": a["id"]})[0], 400)
        self.assertEqual(self.api("POST", "/api/call/ping", {"id": b["id"]})[0], 200)

    # 字幕

    def test_captions_join_and_sort(self):
        self.dial()
        t = lambda who, text, a, b: self.live.send(f"session.{who}_transcript.delta", delta=text, start_ms=a, end_ms=b)
        t("output", "你好，", 0, 500)
        t("output", "有两件事等你。", 500, 1500)
        t("output", "头图改好了。", 4000, 5000)
        t("input", "先说头图", 2000, 3000)            # 迟到的：插回它说的那个时候
        self.until(lambda: len(self.call.lines) == 3)
        self.assertEqual([(x["who"], x["text"]) for x in self.call.lines],
                         [("desk", "你好，有两件事等你。"), ("me", "先说头图"), ("desk", "头图改好了。")])

    def test_same_event_once(self):
        self.dial()
        for _ in range(2):
            self.live.send("session.input_transcript.delta", event_id="same", delta="喂", start_ms=0, end_ms=10)
        self.live.send("session.output_transcript.delta", delta="在", start_ms=20, end_ms=30)
        self.until(lambda: len(self.call.lines) == 2)
        self.assertEqual(self.call.lines[0]["text"], "喂")

    # 交代事情

    def test_delegate_and_report(self):
        self.dial()
        rec = {}

        def reply(cid):
            rec.update(self.work())
            return "交给开发了"
        self.reply = reply
        self.new()
        self.until(lambda: self.live.find("session.commentary.append", delegation_id="d1", content="交给开发了"))
        cid, prompt = self.asked[0]
        self.assertEqual(cid, self.desk)
        self.assertIn("让开发修一下登录", prompt)
        self.assertIn("让开发修下登录", prompt)                # 原话也带上，总结漏了还能看
        self.assertEqual([w["title"] for w in self.call._cards()], ["修登录"])
        # 做完了：总台自己汇报一轮，念给用户，只念一次
        ch = self.pf.channel
        self.pf.call(lambda: ch._emit(self.desk, ch.logs.append(self.desk, dict(rec, state="done", done_at=time.time()))))
        self.pf.call(lambda: ch._emit(self.desk, ch.logs.append(self.desk, {"type": "answer", "text": "登录修好了", "state": "ok"})))
        self.until(lambda: self.live.find("session.commentary.append", delegation_id="d1", content="登录修好了"))
        time.sleep(0.8)
        self.assertEqual(len([m for m in self.live.find("session.commentary.append") if m["content"] in ("交给开发了", "登录修好了")]), 2)

    def test_same_operation_once(self):
        self.dial()
        self.new()
        self.new()
        self.until(lambda: self.live.find("session.commentary.append", delegation_id="d1"))
        time.sleep(0.2)
        self.assertEqual(len(self.asked), 1)

    def test_update_goes_to_same_matter(self):
        self.dial()
        self.reply = lambda cid: (self.work(), "交给开发了")[1]
        self.new()
        self.until(lambda: self.call.works)
        self.reply = None
        self.live.send("session.delegation.update", delegation_id="d2", target_delegation_id="d1", summary="顺便改注册")
        self.until(lambda: self.live.find("session.commentary.append", delegation_id="d2"))
        self.assertIn("让开发修一下登录", self.asked[1][1])
        self.assertIn("顺便改注册", self.asked[1][1])
        self.live.send("session.delegation.get", delegation_id="d3", target_delegation_ids=["d2"])   # 问补充的那次，也是这件事
        got = self.until(lambda: self.live.find("session.commentary.append", delegation_id="d3"))[0]
        self.assertIn("「修登录」正在做", got["content"])

    def test_cancel(self):
        self.dial()
        rec = {}
        self.reply = lambda cid: (rec.update(self.work()), "交给开发了")[1]
        self.new()
        self.until(lambda: self.call.works)
        self.live.send("session.delegation.cancel", delegation_id="d2", target_delegation_id="d1")
        got = self.until(lambda: self.live.find("session.commentary.append", delegation_id="d2"))[0]
        self.assertEqual(self.stopped, [rec["chat"]])
        self.assertNotIn("error", got)
        # 已经做完的停不了：要说清楚，不能当成取消成功
        ch = self.pf.channel
        self.pf.call(lambda: ch.logs.append(self.desk, dict(rec, state="done", done_at=time.time())))
        self.live.send("session.delegation.cancel", delegation_id="d3", target_delegation_id="d1")
        got = self.until(lambda: self.live.find("session.commentary.append", delegation_id="d3"))[0]
        self.assertEqual(got["error"], {"outcome": "rejected"})
        self.assertIn("停不了", got["content"])

    def test_progress_and_show(self):
        self.dial()
        fn = lambda name, args, cid: self.live.send("session.event", event={"type": "response.output_item.done", "item": {
            "type": "function_call", "name": name, "call_id": cid, "arguments": json.dumps(args)}})
        self.call.items = [{"chat": "w-1", "title": "头图", "agent": None, "line": "等你看"}]
        fn("show", {"n": 1}, "c1")
        self.until(lambda: self.live.find("session.item.create"))
        self.assertEqual(self.call.focus["title"], "头图")
        fn("show", {"n": 9}, "c2")
        fn("progress", {}, "c3")
        out = self.until(lambda: [m["item"] for m in self.live.find("session.item.create") if m["item"]["call_id"] == "c3"])[0]
        self.assertIn("没有在做的事", out["output"])
        self.assertEqual(self.call.focus["title"], "头图")

    # 挂断

    def test_hang_up_leaves_record(self):
        d = self.dial()
        self.api("POST", "/api/call/ping", {"id": d["id"], "on": True})
        self.live.send("session.input_transcript.delta", delta="喂", start_ms=0, end_ms=10)
        self.until(lambda: self.call.lines)
        self.assertEqual(self.api("POST", "/api/call/end", {"id": d["id"]})[0], 200)
        self.assertTrue(self.live.find("session.close"))
        rec = [r for r in self.pf.channel.logs.read(self.desk) if r["type"] == "call"]
        self.assertEqual(len(rec), 1)
        self.assertEqual(rec[0]["lines"], [["me", "喂"]])
        self.assertEqual(self.pf.calls, {})
        self.assertEqual(self.api("POST", "/api/call/end", {"id": d["id"]})[0], 200)      # 再挂一次不报错

    def test_never_connected_leaves_nothing(self):
        d = self.dial()
        self.api("POST", "/api/call/end", {"id": d["id"]})
        self.assertFalse([r for r in self.pf.channel.logs.read(self.desk) if r["type"] == "call"])

    def test_phone_gone_hangs_up(self):
        self.dial()
        self.call.seen = time.time() - call.LOST - 1
        self.until(lambda: self.live.find("session.close"), 10)
        self.until(lambda: not self.pf.calls)

    def test_service_drops(self):
        self.dial()
        asyncio.run_coroutine_threadsafe(self.live.ws.close(), self.live.loop).result(5)
        self.until(lambda: not self.pf.calls)

    # 设置

    def test_settings_hide_key(self):
        st, d = self.api("POST", "/api/call/settings", {})
        self.assertEqual((d["ready"], d["key_tail"]), (True, "0001"))
        self.assertNotIn("sk-right", json.dumps(d))
        self.assertEqual(self.api("POST", "/api/call/settings", {"workspace": "a b"})[0], 400)
        self.assertEqual(self.api("POST", "/api/call/settings", {"voice": "nope"})[0], 400)
        self.assertEqual(self.api("POST", "/api/call/settings", {"voice": "wanfeng"})[1]["voice"], "wanfeng")
        self.assertEqual(os.stat(call._path()).st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
