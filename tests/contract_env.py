"""约定测试用的平台：临时主目录里起一个真的平台和它的 HTTP 接口，底座是 fake_acp_agent.py，不联网、不调用真实模型。"""
import asyncio
import http.client
import json
import os
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from ccim import acp, agents, appconn, dsh, registry, share
from tests.test_appconn import TmpHome

BASE = "hermes"
FAKE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_acp_agent.py")
MODELS = {"claude": [["opus", "Opus", "复杂任务", "claude-opus", "more"]], "codex": []}


class PlatformCase(TmpHome):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from ccim import platform
        cls.P = platform

    def setUp(self):
        super().setUp()
        home = self.home = os.path.realpath(self.tmp.name)
        P = self.P
        for p in (patch.dict(os.environ, {"HOME": home}), patch.object(acp, "ROOT", os.path.join(home, "acp")),
                  patch.object(dsh, "ROOT", os.path.join(home, "dsh")), patch.object(dsh, "KEY", os.path.join(home, "dsh", "api-key")),
                  patch.dict(acp.AGENTS, {BASE: {"cmd": [sys.executable, "-I", FAKE], "login": "fake"}}),
                  patch.object(P.bases, "status", lambda: {"claude": {"installed": True, "ready": False, "need": "login"},
                                                           BASE: {"installed": True, "ready": True, "need": None}}),
                  patch.object(P, "models_now", lambda: MODELS), patch.object(P, "_defaults", lambda b, p: (None, "high")),
                  patch.object(P.board_mod, "refresh_brief", lambda *a, **kw: None)):
            p.start()
            self.addCleanup(p.stop)
        h = os.path.join(home, "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18993}
        pf = self.pf = P.Platform(h, entry)
        ch = pf.channel = P.WebChannel(h, entry, None, {"platform": pf})
        ch.platform = pf
        ch.events.tag = lambda ev: share.tag(pf, ev)
        ch.events.on_publish.append(pf.rows.touch)
        pf.loop = asyncio.new_event_loop()
        threading.Thread(target=pf.loop.run_forever, daemon=True).start()
        self.addCleanup(pf.loop.call_soon_threadsafe, pf.loop.stop)
        from ccim.peers import Peers
        pf.peers = Peers(pf)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), P._handler(pf))
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.addCleanup(lambda: asyncio.run_coroutine_threadsafe(self._stop(), pf.loop).result(20))
        self.port, self.key, self.events = srv.server_address[1], None, []

    async def _stop(self):
        for b in list(self.pf.bridges.values()):
            await b.shutdown()

    def raw(self, method, path, body=None, **headers):
        """(状态码, 内容)。带着应用要带的头。"""
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
        c.request(method, path, data, {"X-CCIM": "1", "Host": "127.0.0.1", **({"X-CCIM-App": self.key} if self.key else {}), **headers})
        r = c.getresponse()
        out = r.status, r.read()
        c.close()
        return out

    def api(self, method, path, body=None, **headers):
        st, d = self.raw(method, path, body, **headers)
        return st, json.loads(d)

    def listen(self):
        """连上推送，收到的都放进 self.events。"""
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        c.request("GET", "/api/events", headers={"Host": "127.0.0.1"})
        r = c.getresponse()
        self.assertEqual((r.status, r.getheader("Content-Type"), r.readline()), (200, "text/event-stream", b": hi\n"))
        ready = threading.Event()

        def go():
            ready.set()
            try:
                while line := r.readline():
                    if line.startswith(b"data: "):
                        self.events.append(json.loads(line[6:]))
            except (OSError, ValueError, AttributeError):
                pass
        threading.Thread(target=go, daemon=True).start()
        ready.wait(5)

    def until(self, fn, what="", wait=20):
        end = time.monotonic() + wait
        while time.monotonic() < end:
            v = fn()
            if v:
                return v
            time.sleep(0.03)
        self.fail(f"等不到：{what}；收到的推送：{[(e.get('type'), e.get('state')) for e in self.events]}")

    def event(self, kind, **kw):
        return self.until(lambda: next((e for e in self.events if e.get("type") == kind and all(e.get(k) == v for k, v in kw.items())), None),
                          f"{kind} {kw}")

    def agent(self, name="写手", **kw):
        return agents.create(name=name, base=BASE, **kw)["id"]
