"""Agent 页打开得快（#1195）：设置整页共用一份、分叉关系存到硬盘、没改过的记录不重查；在线但回得慢的电脑不说成离线。"""
import json, os, shutil, subprocess, tempfile, threading, unittest, uuid
from pathlib import Path
from unittest.mock import patch

from ccim import history, peers, platform, registry

ROOT = Path(__file__).resolve().parents[1]


def line(u, pad=0):
    return json.dumps({"type": "user", "uuid": u, "pad": "x" * pad}) + "\n"


class ForkCacheTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = t.name
        for p in (patch.object(registry, "HOME", os.path.join(t.name, "h")), patch.object(history, "SAVE_STEP", 1)):
            p.start()
            self.addCleanup(p.stop)
        self.path = os.path.join(t.name, "a.jsonl")
        self.ids = [str(uuid.uuid4()) for _ in range(5)]
        Path(self.path).write_text("".join(map(line, self.ids[:3])))
        self.restart()

    def restart(self):
        for d in (history._UUIDS, history._SAVED, history._PARENTS):
            d.clear()

    def test_restart_reads_only_new_part(self):
        history._uuids(self.path)
        self.restart()
        with open(self.path, "a") as f:
            f.write(line(self.ids[3]))
        end = os.path.getsize(self.path)
        loaded = history._load_uuids(self.path)
        self.assertEqual(loaded[1], self.ids[:3])
        self.assertLess(loaded[0], end)
        self.assertEqual(history._uuids(self.path)[1], self.ids[:4])

    def test_rewritten_file_is_read_again(self):
        history._uuids(self.path)
        self.restart()
        Path(self.path).write_text("".join(line(u, 50) for u in self.ids[2:]))   # 比原来长，内容换了
        self.assertEqual(history._uuids(self.path)[1], self.ids[2:])

    def test_broken_cache_is_ignored(self):
        history._uuids(self.path)
        for junk in (b"", b"[]\n", b"\xff\xfe", b"{}\nabc"):
            self.restart()
            Path(history._uuid_file(self.path)).write_bytes(junk)
            self.assertEqual(history._uuids(self.path)[1], self.ids[:3])

    def test_odd_ids_are_not_saved(self):
        Path(self.path).write_text(line("msg-1") + line(self.ids[0].upper()))
        history._uuids(self.path)
        self.assertFalse(os.path.exists(history._uuid_file(self.path)))

    def test_parents_same_after_restart_and_new_chat_recomputed(self):
        b = os.path.join(self.dir, "b.jsonl")
        Path(b).write_text("".join(map(line, self.ids[:2] + self.ids[4:])))
        os.utime(self.path, (1, 1))
        at = {"a": self.path, "b": b}
        with patch.object(history.handoff, "transcript_path", lambda sid, cwd=None: at.get(sid)):
            self.assertEqual(history.fork_parents(["a"]), {})
            first = history.fork_parents(["a", "b"])
            self.assertEqual(len(first), 1)
            self.restart()
            self.assertEqual(history.fork_parents(["a", "b"]), first)


class LogStatTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.logs = platform.Logs(t.name)

    def test_unchanged_is_not_checked_again(self):
        self.logs.append("a", {"type": "user", "text": "1"})
        self.logs.stat("a")
        with patch.object(platform.os, "stat", side_effect=AssertionError("又查了一次")):
            self.logs.stat("a")

    def test_outside_change_is_seen_after_a_while(self):
        self.logs.append("a", {"type": "user", "text": "1"})
        size = self.logs.stat("a").st_size
        with open(self.logs._f("a"), "a") as f:
            f.write("{}\n")
        with patch.object(platform.Logs, "STAT_TTL", 0):
            self.assertGreater(self.logs.stat("a").st_size, size)

    def test_every_write_is_seen(self):
        logs = self.logs
        self.assertTrue(logs.empty("a"))
        logs.append("a", {"type": "user", "text": "1"})
        self.assertFalse(logs.empty("a"))
        size = logs.stat("a").st_size
        logs.append("a", {"type": "user", "text": "2"})
        self.assertGreater(logs.stat("a").st_size, size)
        logs.replace("a", [])
        self.assertTrue(logs.empty("a"))
        logs.append("a", {"type": "user", "text": "3"})
        logs.stat("a")
        logs.rename("a", "b")
        self.assertRaises(OSError, logs.stat, "a")
        logs.stat("b")
        logs.remove("b")
        self.assertRaises(OSError, logs.stat, "b")


class SlowTests(unittest.TestCase):
    def hub(self):
        p = peers.Peers.__new__(peers.Peers)
        p.waiting, p.boxes, p.lock = {}, {}, threading.Lock()
        return p

    def test_picked_but_late_is_slow_not_offline(self):
        p = self.hub()

        def node():
            m = p._box("m").get()
            p.waiting[m["rid"]][2].set()      # 取走了，不回
        threading.Thread(target=node, daemon=True).start()
        with self.assertRaises(peers.Slow):
            p._to_node("m", "GET", "/api/agent", b"", {}, 0.05)

    def test_never_picked_is_offline(self):
        with patch.object(peers, "POLL_WAIT", -9.95), self.assertRaises(peers.Offline) as e:
            self.hub()._to_node("m", "GET", "/api/agent", b"", {}, 0.05)
        self.assertNotIsInstance(e.exception, peers.Slow)


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class SteadyReadTests(unittest.TestCase):
    def test_retry_only_when_online(self):
        html = (ROOT / "ccim/web.html").read_text(encoding="utf-8")
        code = html[html.index("const STEADY_WAITS"):html.index("function fetchAgentSide(")]
        script = r"""
const assert = require("node:assert/strict");
global.setTimeout = f => { queueMicrotask(f); };
const S = {me: "a"}, on = {a: true, b: false}, machineOf = id => ({online: on[id]});
const fail = status => Object.assign(new Error("x"), {status});
const flaky = (n, status) => { const f = async () => { if (++f.n <= n) throw fail(status); return "ok"; }; f.n = 0; return f; };
(async () => {
  let f = flaky(3, 504); assert.equal(await steadyRead(f, () => "a", () => true), "ok"); assert.equal(f.n, 4);
  f = flaky(1, 503); assert.equal(await steadyRead(f, () => null, () => true), "ok");
  f = flaky(1, 503); await assert.rejects(steadyRead(f, () => "b", () => true)); assert.equal(f.n, 1);     // 真离线马上报
  f = flaky(1, 404); await assert.rejects(steadyRead(f, () => "a", () => true)); assert.equal(f.n, 1);
  f = flaky(99, 504); await assert.rejects(steadyRead(f, () => "a", () => true)); assert.equal(f.n, 6);   // 不会一直试
  f = flaky(9, 504); await assert.rejects(steadyRead(f, () => "a", () => false)); assert.equal(f.n, 1);   // 离开这一页就停
})().catch(e => { console.error(e); process.exit(1); });
"""
        subprocess.run(["node", "-e", code + script], check=True, timeout=10)


if __name__ == "__main__":
    unittest.main()
