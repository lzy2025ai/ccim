"""Codex 底座中途补充（#1057）：真实的 Bridge → CodexChat → codex app-server，模型接口换成本地的假服务。
第一个请求故意晚一点回，这期间发的消息应该 turn/steer 进同一轮：Codex 接着再问一次模型，请求里带着补充的话，
只答一次、不排队；/queue 发的照旧排到这一轮之后。本机没装 Codex 或版本太旧时跳过。"""
import asyncio, json, os, shutil, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from ccim import codex as cx, models, registry
from ccim.bridge import Bridge
from ccim.channels.base import Incoming
from tests.test_acp import FakeChannel


class FakeResponses(BaseHTTPRequestHandler):
    seen = []
    started = threading.Event()

    def log_message(self, *a):
        pass

    def do_GET(self):
        body = b'{"models": [], "data": []}'
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("content-length") or 0)).decode("utf-8", "replace")
        FakeResponses.seen.append(raw)
        text = "第一段"
        if "慢慢做" in raw and "补充：要香蕉" not in raw:
            FakeResponses.started.set()
            threading.Event().wait(3)          # 模型还在想：这期间用户补充
        elif "补充：要香蕉" in raw:
            text = "香蕉"
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2, "input_tokens_details": {"cached_tokens": 0},
                 "output_tokens_details": {"reasoning_tokens": 0}}
        for e in ({"type": "response.created", "response": {"id": "r1"}},
                  {"type": "response.output_item.done", "item": {"type": "message", "role": "assistant", "id": "m1",
                                                                 "content": [{"type": "output_text", "text": text}]}},
                  {"type": "response.completed", "response": {"id": "r1", "usage": usage}}):
            self.wfile.write(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode())
            self.wfile.flush()


def _steerable():
    exe = cx.find_codex()
    return exe and (cx._version(exe) or (0,)) >= cx.STEER_MIN


@unittest.skipUnless(_steerable(), "这台电脑没装 Codex 或版本太旧")
class CodexSteerE2E(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ccim-1057-")
        home, chome = os.path.join(self.tmp, "home"), os.path.join(self.tmp, "codex")
        os.makedirs(home)
        os.makedirs(chome)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeResponses)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        with open(os.path.join(chome, "config.toml"), "w") as f:
            f.write(f'model = "gpt-6.3-astra"\nmodel_provider = "fake"\napproval_policy = "never"\nsandbox_mode = "read-only"\n'
                    f'[model_providers.fake]\nname = "fake"\nbase_url = "http://127.0.0.1:{self.srv.server_port}/v1"\n'
                    f'wire_api = "responses"\nenv_key = "FAKE_KEY"\n')
        FakeResponses.seen = []
        FakeResponses.started = threading.Event()
        models._CODEX[:] = [None, [], {}]
        self.patches = [mock.patch.object(registry, "HOME", home),
                        mock.patch.object(registry, "REG", os.path.join(home, "registry.json")),
                        mock.patch.dict(os.environ, {"CODEX_HOME": chome, "FAKE_KEY": "x"}),
                        mock.patch.object(registry, "global_config", return_value={})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.srv.shutdown()
        models._CODEX[:] = [None, [], {}]
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_chat(self, msgs, turns):
        async def go():
            proj = os.path.join(self.tmp, "proj")
            os.makedirs(proj, exist_ok=True)
            b = Bridge(proj, {"agent": "codex", "channel": "feishu", "owner_open_id": "u"})
            ch = FakeChannel()
            reacted = []

            async def react(mid, *a, **k):
                reacted.append(mid)
            ch.add_reaction = react
            b.attach(ch)
            results = []
            orig = cx.CodexChat._finish

            async def fin(chat, t, result, error, reply_to):
                results.append((result, error, list(t.steps)))
                await orig(chat, t, result, error, reply_to)
            with mock.patch.object(cx.CodexChat, "_finish", fin):
                await b.on_message(Incoming(chat_id="c1", chat_type="p2p", sender_id="u", message_id="in0", text="慢慢做"))
                await asyncio.to_thread(FakeResponses.started.wait, 60)
                for i, text in enumerate(msgs, 1):
                    await b.on_message(Incoming(chat_id="c1", chat_type="p2p", sender_id="u", message_id=f"in{i}", text=text))
                for _ in range(600):
                    if len(results) >= turns and not b.chats["c1"].busy:
                        break
                    await asyncio.sleep(0.1)
            return results, ch, reacted
        return asyncio.run(go())

    def test_steer_joins_running_turn(self):
        results, ch, reacted = self.run_chat(["补充：要香蕉"], 1)
        self.assertEqual(len(results), 1, results)
        self.assertEqual(results[0][:2], ("香蕉", None))
        self.assertTrue(any(s.startswith("收到补充") for s in results[0][2]), results[0][2])
        self.assertFalse(any("做完就处理" in t for t in ch.texts), ch.texts)
        later = [r for r in FakeResponses.seen if "补充：要香蕉" in r]
        self.assertTrue(later and "慢慢做" in later[0])          # 同一轮里接着问，前面的话都在

    def test_queue_waits_for_next_turn(self):
        results, ch, reacted = self.run_chat(["/queue 补充：要香蕉"], 2)
        self.assertEqual([r[0] for r in results], ["第一段", "香蕉"], results)
        self.assertFalse(any(s.startswith("收到补充") for s in results[0][2]), results[0][2])

    def test_fork_whole_thread(self):
        """接着别处的对话聊（fork_from，没有 fork_at）：分出一个新对话，带着原来的内容，原来的不受影响。"""
        results, ch, _ = self.run_chat([], 1)
        async def go():
            proj = os.path.join(self.tmp, "proj")
            b = Bridge(proj, {"agent": "codex", "channel": "feishu", "owner_open_id": "u"})
            b.attach(FakeChannel())
            sid = b.saved("c1").get(cx.CodexChat.SID_KEY)
            self.assertTrue(sid)
            chat = cx.CodexChat(b, "c2", "p2p", fork_from=sid)
            out = []
            orig = cx.CodexChat._finish

            async def fin(c, t, result, error, reply_to):
                out.append((result, error))
                await orig(c, t, result, error, reply_to)
            with mock.patch.object(cx.CodexChat, "_finish", fin):
                await chat._turn_inner("接着说", None)
            return sid, chat.session_id, out
        sid, new, out = asyncio.run(go())
        self.assertEqual(out[0][1], None, out)
        self.assertTrue(new and new != sid)
        last = FakeResponses.seen[-1]
        self.assertIn("接着说", last)
        self.assertIn("慢慢做", last)                            # 原来那段对话的内容带过来了


if __name__ == "__main__":
    unittest.main()
