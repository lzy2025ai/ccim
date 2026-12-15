import asyncio
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from ccim import perf, registry, share


class PerfTests(unittest.TestCase):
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

    def rows(self):
        return perf._read(0)

    def serve(self):
        from ccim import platform
        from ccim.peers import Peers
        h = os.path.join(registry.HOME, "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18978}
        pf = platform.Platform(h, entry)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        pf.channel.events.tag = lambda ev: share.tag(pf, ev)
        pf.loop = asyncio.new_event_loop()
        threading.Thread(target=pf.loop.run_forever, daemon=True).start()
        self.addCleanup(pf.loop.call_soon_threadsafe, pf.loop.stop)
        pf.peers = Peers(pf)
        pf.external_chats = lambda *a, **k: []
        server = pf.serve()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def req(self, port, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        h = {"X-CCIM": "1", "Host": f"127.0.0.1:{port}", "Content-Type": "application/json"}
        c.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=h)
        r = c.getresponse()
        out = r.status, json.loads(r.read() or b"{}"), r.getheader("Server-Timing")
        c.close()
        return out

    def test_track_records_and_catches_slow_stack(self):
        with perf.Track("api", "GET /fast"):
            pass
        with perf.Track("api", "GET /slow", q={"id": "x"}) as t:
            time.sleep(1.3)
            t.status = 200
        fast, slow = self.rows()
        self.assertEqual(fast["n"], "GET /fast")
        self.assertNotIn("stacks", fast)
        self.assertEqual((slow["st"], slow["q"]), (200, {"id": "x"}))
        self.assertGreaterEqual(slow["ms"], 1300)
        self.assertTrue(slow["id"] and slow["stacks"])
        self.assertTrue(any("test_perf" in line for line in slow["stacks"][0]["stack"]))

        s = perf.summary(1)
        names = {g["n"]: g for g in s["groups"]}
        self.assertEqual(names["GET /slow"]["slow"], 1)
        self.assertEqual(s["slowest"][0]["n"], "GET /slow")
        self.assertTrue(s["hotspots"])

    def test_web_items_are_checked(self):
        perf.web([{"k": "state", "n": "取整体状态", "ms": 120, "server": 80},
                  {"k": "chat", "n": "打开对话", "ms": 2500, "ctx": {"chat": "w-1", "msgs": 40}},
                  {"k": "nope", "n": "x", "ms": 1}, {"k": "api", "n": "x", "ms": "bad"}, "junk"], machine="m1")
        a, b = self.rows()
        self.assertEqual((a["k"], a["server"]), ("web.state", 80))
        self.assertNotIn("chat", a)
        self.assertEqual((b["k"], b["chat"], b["from"]), ("web.chat", "w-1", "m1"))

    def test_menu_timing(self):
        perf.web([{"k": "nav", "n": "菜单 · 定时", "ms": 183}])
        row, = self.rows()
        self.assertEqual((row["k"], row["n"], row["ms"]), ("web.nav", "菜单 · 定时", 183))

    def test_ui_summary(self):
        perf.web([{"k": "ui", "n": "重画消息区", "ms": 84, "c": 12, "sum": 431, "w": 2},
                  {"k": "long", "n": "长任务 · 其他", "ms": 120, "c": True, "sum": "x"}])
        a, b = self.rows()
        self.assertEqual((a["k"], a["ms"], a["c"], a["sum"], a["w"]), ("web.ui", 84, 12, 431, 2))
        self.assertEqual(b["k"], "web.long")
        self.assertNotIn("c", b)
        self.assertNotIn("sum", b)

    def test_rotation(self):
        with patch.object(perf, "MAX_BYTES", 200):
            for i in range(40):
                with perf.Track("api", f"GET /x{i}"):
                    pass
        self.assertTrue(os.path.exists(perf._file(1)) and os.path.exists(perf._file(2)))
        self.assertFalse(os.path.exists(perf._file(3)))
        self.assertLess(os.path.getsize(perf._file()), 400)

    def test_http_timing(self):
        port = self.serve()
        st, r, timing = self.req(port, "GET", "/api/board/day?d=2026-10-20")
        self.assertEqual(st, 200, r)
        self.assertRegex(timing or "", r"^app;dur=[\d.]+$")
        st, r, _ = self.req(port, "POST", "/api/perf", {"items": [{"k": "load", "n": "打开网页", "ms": 900}]})
        self.assertEqual(st, 200, r)
        time.sleep(0.2)
        st, r, timing = self.req(port, "GET", "/api/perf?hours=1")
        self.assertIsNone(timing)                    # 看性能数据本身不记
        names = {g["n"] for g in r["groups"]}
        self.assertIn("GET /api/board/day", names)
        self.assertIn("打开网页", names)
        self.assertNotIn("GET /api/perf", names)
        self.assertNotIn("POST /api/perf", names)

        from ccim import board
        orig = board.day

        def slow_day(*a, **k):
            time.sleep(1.4)               # 抓调用栈的线程 0.25 秒看一次、满 1 秒才抓：1.2 秒会偶尔错过
            return orig(*a, **k)
        with patch.object(board, "day", slow_day):
            self.req(port, "GET", "/api/board/day?d=2026-10-21")
        for _ in range(50):                          # 响应发出去之后才写记录
            got = [x for x in self.rows() if x.get("q", {}).get("d") == "2026-10-21"]
            if got:
                break
            time.sleep(0.05)
        r = got[0]
        self.assertTrue(any("platform.py" in line for line in r["stacks"][0]["stack"]), r)

    def test_parts_and_working(self):
        with perf.part("outside"):                   # 不在请求里：不记，也不出错
            pass
        with patch.object(perf, "working", lambda: 3):
            with perf.Track("api", "GET /a") as outer:
                with perf.part("x"):
                    time.sleep(0.02)
                with perf.part("x"):                 # 同名的累加
                    time.sleep(0.02)
                with perf.Track("api", "GET /inner"):
                    with perf.part("y"):
                        pass
                perf.add("z", 5)                     # 里面那个结束后回到外面这个
                threading.Thread(target=perf.add, args=("far", 7, outer)).start()   # 别的线程替它做的
                time.sleep(0.05)
        inner, a = self.rows()
        self.assertEqual((inner["n"], list(inner["parts"])), ("GET /inner", ["y"]))
        self.assertEqual((a["w"], a["parts"]["z"], a["parts"]["far"]), (3, 5, 7))
        self.assertGreaterEqual(a["parts"]["x"], 40)
        self.assertNotIn("y", a["parts"])
        with patch.object(perf, "working", lambda: 1 / 0):   # 数不出来不影响请求
            with perf.Track("api", "GET /b"):
                pass
        self.assertNotIn("w", self.rows()[-1])

    def test_tally(self):
        with patch.object(perf, "TALLY_EVERY", 0.2), patch.object(perf, "working", lambda: 2), \
                patch.object(perf, "_tally_at", time.monotonic()), patch.dict(perf._tally, clear=True):
            perf.tally("主循环 · 写对话状态", 30)
            perf.tally("主循环 · 写对话状态", 50)
            perf.tally("主循环 · 读对话状态", 20)
            self.assertEqual(self.rows(), [])                # 还没到汇总的时候
            time.sleep(0.25)
            perf.tally("主循环 · 读对话状态", 10)
            rows = {r["n"]: r for r in self.rows()}
            self.assertEqual({k: rows["主循环 · 写对话状态"][k] for k in ("k", "ms", "c", "sum", "w")},
                             {"k": "tally", "ms": 50, "c": 2, "sum": 80, "w": 2})
            self.assertEqual((rows["主循环 · 读对话状态"]["c"], rows["主循环 · 读对话状态"]["sum"]), (2, 30))
            perf.tally("x", 1)                               # 汇总过就清掉，重新攒
            self.assertEqual(len(self.rows()), 2)

    def test_store_tally_tells_loop_from_request_thread(self):
        from ccim import platform
        seen = []
        store = platform.Store("/nowhere")
        with patch.object(perf, "tally", lambda name, ms: seen.append(name)):
            store._tally("读对话状态", time.monotonic() - 0.01)

            async def on_loop():
                store._tally("写对话状态", time.monotonic() - 0.01)
            asyncio.run(on_loop())
            store._tally("读对话状态", time.monotonic())       # 快照里没重读的：不到 1 毫秒，不记
        self.assertEqual(seen, ["请求线程 · 读对话状态", "主循环 · 写对话状态", "主循环 · 写对话状态 · on_loop"])   # 主循环上的再按是谁调的记一份

    def test_shared_wait(self):
        from ccim.peers import Shared
        shared, entered, release = Shared(), threading.Event(), threading.Event()

        def slow():
            entered.set()
            release.wait(5)
            return 1

        def first():
            with perf.Track("api", "GET /first"):
                shared.get("k", slow)

        def second():
            with perf.Track("api", "GET /second"):
                shared.get("k", slow)
        a = threading.Thread(target=first)
        a.start()
        self.assertTrue(entered.wait(2))
        b = threading.Thread(target=second)
        b.start()
        time.sleep(0.1)
        release.set()
        a.join(5), b.join(5)
        rows = {r["n"]: r for r in self.rows()}
        self.assertNotIn("parts", rows["GET /first"])
        self.assertGreaterEqual(rows["GET /second"]["parts"]["wait"], 80)

    def test_http_parts(self):
        port = self.serve()
        st, r, _ = self.req(port, "GET", "/api/state?local=1")
        self.assertEqual(st, 200, r)
        st, r, _ = self.req(port, "GET", "/api/board")
        self.assertEqual(st, 200, r)
        st, r, _ = self.req(port, "POST", "/api/chat/mark", {"id": "nope", "changes": {"pin": True}})
        self.assertEqual(st, 400, r)
        for _ in range(50):
            rows = {x["n"]: x for x in self.rows()}
            if len(rows) == 3:
                break
            time.sleep(0.05)
        state, board, mark = rows["GET /api/state"], rows["GET /api/board"], rows["POST /api/chat/mark"]
        self.assertEqual(state["w"], 0)
        for k in ("chats", "agents", "schedules", "projects", "opc", "ccim", "bases", "models", "filter", "json", "send"):
            self.assertIn(k, state["parts"])
        for k in ("summaries", "owners", "count", "tokens", "done", "json"):
            self.assertIn(k, board["parts"])
        self.assertLessEqual(sum(v for k, v in state["parts"].items() if k != "send"), state["ms"] + 1)
        for k in ("guest", "loop_wait", "loop_run"):
            self.assertIn(k, mark["parts"])


if __name__ == "__main__":
    unittest.main()
