"""从 ccim 选的思考深度真的传到了 Codex（#1049）：真实的 Bridge → CodexChat → codex exec，模型接口换成本地的假服务，
看 Codex 发出去的请求。持续工作的请求里带 <persistent_mode>，max、ultra 不带；max 的 reasoning.effort 是 max，ultra 是 xhigh 加主动分派子 Agent。
本机没装 Codex 时跳过。"""
import asyncio, json, os, shutil, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from ccim import codex as cx, models, registry
from ccim.bridge import Bridge
from ccim.channels.base import Incoming
from tests.test_acp import FakeChannel

LEVELS = ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"]


class FakeResponses(BaseHTTPRequestHandler):
    seen = []
    hold = threading.Event()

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
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        FakeResponses.seen.append(raw.decode("utf-8", "replace"))
        if "做很久" in raw.decode("utf-8", "replace"):     # 模拟一直在干活：迟迟不回
            FakeResponses.hold.wait(60)
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2, "input_tokens_details": {"cached_tokens": 0},
                 "output_tokens_details": {"reasoning_tokens": 0}}
        for e in ({"type": "response.created", "response": {"id": "r1"}},
                  {"type": "response.output_item.done", "item": {"type": "message", "role": "assistant", "id": "m1",
                                                                 "content": [{"type": "output_text", "text": "好的"}]}},
                  {"type": "response.completed", "response": {"id": "r1", "usage": usage}}):
            self.wfile.write(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode())
            self.wfile.flush()


@unittest.skipUnless(cx.find_codex(), "这台电脑没装 Codex")
class CodexEffortE2E(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ccim-1049-")
        home, chome = os.path.join(self.tmp, "home"), os.path.join(self.tmp, "codex")
        os.makedirs(home)
        os.makedirs(chome)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeResponses)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        with open(os.path.join(chome, "config.toml"), "w") as f:
            f.write(f'model = "gpt-6.3-astra"\nmodel_provider = "fake"\napproval_policy = "never"\nsandbox_mode = "read-only"\n'
                    f'[model_providers.fake]\nname = "fake"\nbase_url = "http://127.0.0.1:{self.srv.server_port}/v1"\n'
                    f'wire_api = "responses"\nenv_key = "FAKE_KEY"\n')
        cache = os.path.join(chome, "models_cache.json")
        with open(cache, "w") as f:
            json.dump({"models": [{"slug": "gpt-6.3-astra", "visibility": "list",
                                   "supported_reasoning_levels": [{"effort": e} for e in LEVELS]}]}, f)
        real = os.path.expanduser
        models._CODEX[:] = [None, [], {}]
        FakeResponses.seen = []
        FakeResponses.hold = threading.Event()
        self.patches = [mock.patch.object(registry, "HOME", home),
                        mock.patch.object(registry, "REG", os.path.join(home, "registry.json")),
                        mock.patch.dict(os.environ, {"CODEX_HOME": chome, "FAKE_KEY": "x"}),
                        mock.patch("os.path.expanduser", lambda p: cache if p == "~/.codex/models_cache.json" else real(p)),
                        mock.patch.object(registry, "global_config", return_value={})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        FakeResponses.hold.set()
        for p in reversed(self.patches):
            p.stop()
        self.srv.shutdown()
        models._CODEX[:] = [None, [], {}]
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_effort_reaches_codex(self):
        async def go():
            proj = os.path.join(self.tmp, "proj")
            os.makedirs(proj)
            b = Bridge(proj, {"agent": "codex", "channel": "feishu", "owner_open_id": "u"})
            ch = FakeChannel()
            b.attach(ch)
            ended = asyncio.Event()
            orig = cx.CodexChat._finish

            async def fin(chat, t, result, error, reply_to):
                self.results.append((result, error))
                await orig(chat, t, result, error, reply_to)
                ended.set()

            n = 0

            async def send(cid, text, turn):
                nonlocal n
                n += 1
                ended.clear()
                await b.on_message(Incoming(chat_id=cid, chat_type="p2p", sender_id="u", message_id=f"in{n}", text=text))
                if turn:
                    await asyncio.wait_for(ended.wait(), 120)

            with mock.patch.object(cx.CodexChat, "_finish", fin):
                for level in ("persistent", "max", "ultra"):   # 各开一个对话：接着聊时以前那几轮的内容也在请求里
                    await send(level, "/model gpt-6.3-astra", False)
                    await send(level, f"/effort {level}", False)
                    await send(level, f"说一句：{level}", True)
            return ch

        self.results = []
        ch = asyncio.run(go())
        self.assertTrue(any("持续工作" in t and "/stop" in t for t in ch.texts), ch.texts)
        self.assertEqual([r[1] for r in self.results], [None] * 3, self.results)
        bodies = {}
        for raw in FakeResponses.seen:
            for level in ("persistent", "max", "ultra"):
                if f"说一句：{level}" in raw:
                    bodies[level] = raw
        self.assertIn("<persistent_mode>", bodies["persistent"])
        for level in ("max", "ultra"):
            self.assertNotIn("<persistent_mode>", bodies[level])
        self.assertEqual(json.loads(bodies["max"])["reasoning"]["effort"], "max")
        # ultra 在 Codex 里是 xhigh 再打开主动分派子 Agent
        self.assertEqual(json.loads(bodies["ultra"])["reasoning"]["effort"], "xhigh")
        self.assertIn("Proactive multi-agent delegation is active", bodies["ultra"])
        self.assertNotIn("Proactive multi-agent delegation is active", bodies["max"])

    def test_stop_persistent(self):
        """持续工作跑着时 /stop 能停下。"""
        async def go():
            proj = os.path.join(self.tmp, "proj")
            os.makedirs(proj)
            b = Bridge(proj, {"agent": "codex", "channel": "feishu", "owner_open_id": "u"})
            ch = FakeChannel()
            b.attach(ch)
            ended = asyncio.Event()
            orig = cx.CodexChat._finish

            async def fin(chat, t, result, error, reply_to):
                await orig(chat, t, result, error, reply_to)
                ended.set()
            with mock.patch.object(cx.CodexChat, "_finish", fin):
                for i, text in enumerate(("/model gpt-6.3-astra", "/effort persistent", "做很久")):
                    await b.on_message(Incoming(chat_id="c1", chat_type="p2p", sender_id="u", message_id=f"in{i}", text=text))
                for _ in range(100):           # 等请求发到模型那边
                    if any("做很久" in r for r in FakeResponses.seen):
                        break
                    await asyncio.sleep(0.1)
                self.assertTrue(any("<persistent_mode>" in r for r in FakeResponses.seen))
                start = asyncio.get_running_loop().time()
                await b.on_message(Incoming(chat_id="c1", chat_type="p2p", sender_id="u", message_id="stop", text="/stop"))
                await asyncio.wait_for(ended.wait(), 20)
                return asyncio.get_running_loop().time() - start, ch
        took, ch = asyncio.run(go())
        self.assertLess(took, 20)
        self.assertIn("正在停下。", ch.texts)


if __name__ == "__main__":
    unittest.main()
