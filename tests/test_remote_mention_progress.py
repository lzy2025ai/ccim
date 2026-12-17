"""群聊里 @ 的成员在别的电脑上（#833）：取结果时带回这一轮的进度，群里看得到它在做哪一步，做完清掉。"""
import asyncio
import json
import tempfile
import time
import unittest
from types import SimpleNamespace

from ccim.mentions import Mentions
from ccim.platform import Logs, Platform


def _pf(folder):
    pf = object.__new__(Platform)
    evs = []
    pf.channel = SimpleNamespace(logs=Logs(folder), _emit=lambda *a: None, progress_of={},
                                 events=SimpleNamespace(publish=evs.append))
    pf.background = set()
    return pf, evs


class RemoteProgressTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.d.cleanup()

    def test_peer_result_carries_progress_while_working(self):
        pf, _ = _pf(self.d.name)
        sub = "m-w-g-cai"
        pf.peer_results, pf.peer_runs = {"t": None}, {"t": (sub, time.time())}
        self.assertNotIn("progress", pf.peer_result("t"))           # 还没开始：没有进度
        snap = {"state": "working", "steps": ["读：a.py"], "text": "", "said": []}
        pf.channel.progress_of[sub] = snap
        self.assertEqual(pf.peer_result("t")["progress"], snap)
        pf.peer_results["t"] = {"done": True, "text": "好了"}
        self.assertNotIn("progress", pf.peer_result("t"))           # 做完了不带

    def test_remote_member_progress_reaches_group_then_clears(self):
        pf, evs = _pf(self.d.name)
        m = pf.mentions = Mentions(pf)
        pf.chats = lambda: {"w-g": {}}
        cid, rid, sub = "w-g", "1:cai", "m-w-g-cai"
        p1 = {"state": "working", "steps": ["读：a.py"], "text": ""}
        p2 = {"state": "working", "steps": ["读：a.py", "运行：pytest"], "text": ""}
        seen = []
        replies = iter([{"token": "t"}, {"done": False, "progress": p1}, {"done": False, "progress": p1},
                        {"done": False, "progress": p2}, {"done": True, "text": "好了"}])

        def forward(*a):
            seen.append(dict(m.far_progress))
            return 200, "", json.dumps(next(replies)).encode()
        pf.peers = SimpleNamespace(me={"id": "mac-a"}, forward=forward)
        m.running.add(rid)
        sleep = asyncio.sleep
        asyncio.sleep = lambda *_: sleep(0)
        try:
            asyncio.run(m._run_remote(cid, rid, sub, "p", "mac-b", "cai", "群", "看下"))
        finally:
            asyncio.sleep = sleep
        fp = [e for e in evs if e.get("type") == "far_progress"]
        self.assertEqual([e["progress"] for e in fp], [p1, p2, None])   # 没变的不重复推，做完推一个清掉的
        self.assertTrue(all(e["chat"] == cid and e["sub"] == sub for e in fp))
        self.assertEqual(seen[-1], {sub: p2})                           # 做着的时候整体状态里也有
        self.assertEqual(m.far_progress, {})


if __name__ == "__main__":
    unittest.main()
