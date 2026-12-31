"""定时任务的预检命令和不出声的运行（#1060）：预检没输出就不开会话、有输出拼进提示词、出错和没新情况分开记；
不出声的那次跑完删掉会话、不占 RUN_KEEP。不跑真实对话（会话换成假的，同 test_sched_fresh）。"""
import asyncio
import time
import unittest
from unittest.mock import patch

from ccim import precheck, schedules
from tests import test_sched_fresh as fresh


class PrecheckTests(unittest.TestCase):
    setUp = fresh.FreshTests.setUp
    run_task = fresh.FreshTests.run_task

    def save(self, **kw):
        pf = self.pf
        f = dict({"name": "看消息", "prompt": "看看有没有新消息", "freq": "every", "every": 60,
                  "target": {"kind": "chat", "id": self.cid}, "quiet": True}, **kw)
        return pf.call(pf.schedules.save, None, f)["id"]

    def fire(self, sid, force=False):
        pf = self.pf

        async def go():
            pf.schedules.fire(sid, pf.schedules.get(sid), force=force)
            while pf.schedules.running:
                await asyncio.sleep(0.02)
        asyncio.run_coroutine_threadsafe(go(), pf.loop).result(20)

    def runs(self, sid):
        return [r for r in self.pf.channel.logs.read(self.pf.schedules._log(sid)) if r.get("type") == "run"]

    def test_no_output_skips(self):
        sid = self.save(precheck="true")
        self.fire(sid)
        self.fire(sid)
        self.assertEqual(fresh.FakeChat.made, {})                               # 没开会话
        self.assertEqual(self.runs(sid), [])                              # 不写运行记录
        self.assertEqual(self.pf.channel.logs.read(self.cid), [])         # 原对话里什么都没有
        pre = self.pf.schedules.all()[sid]["pre"]
        self.assertEqual(pre["skips"], 2)
        self.assertTrue(pre["at"] and pre["ok_at"])

    def test_output_goes_into_prompt(self):
        sid = self.save(precheck={"command": 'echo "新消息：周报已发布"; echo "last=$CCIM_PRECHECK_LAST sid=$CCIM_SCHEDULE"'})
        self.fire(sid)
        got = fresh.FakeChat.made[f"s-{sid}-{self.runs(sid)[0]['id'].split(':')[1]}"].got[0]
        self.assertIn("看看有没有新消息", got)
        self.assertIn("新消息：周报已发布", got)
        self.assertIn(f"last= sid={sid}", got)                            # 第一次没有上次成功的时间
        self.assertEqual(self.runs(sid)[-1]["state"], "done")
        self.fire(sid)                                                    # 第二次带上上次成功的时间
        got = [c.got[0] for c in fresh.FakeChat.made.values()][-1]
        self.assertRegex(got, r"last=\d{10} ")

    def test_error_is_not_silent(self):
        sid = self.save(precheck={"command": "echo 连不上 >&2; exit 3"})
        for _ in range(schedules.PRE_ALERT - 1):
            self.fire(sid)
        self.assertEqual(self.runs(sid), [])
        self.assertEqual(self.pf.call(self.pf.schedules.feed, [sid])["failing"], [])
        pre = self.pf.schedules.all()[sid]["pre"]
        self.assertEqual(pre["fail"], schedules.PRE_ALERT - 1)
        self.assertIn("退出码 3：连不上", pre["error"])
        self.assertNotIn("skips", pre)                                    # 出错不算「没新情况」
        self.fire(sid)                                                    # 到了次数：动态顶上提醒、记一条出错
        self.fire(sid)                                                    # 再错也只记一条
        runs = self.runs(sid)
        self.assertEqual([(r["state"], r.get("precheck")) for r in runs], [("error", True)])
        self.assertIn("连不上", runs[0]["text"])
        failing = self.pf.call(self.pf.schedules.feed, [sid])["failing"]
        self.assertEqual([f["id"] for f in failing], [sid])
        self.assertEqual(self.pf.call(self.pf.schedules.summary)[0]["unseen"], 1)
        self.assertEqual(fresh.FakeChat.made, {})
        self.pf.call(self.pf.schedules.save, sid, dict(self.pf.schedules.get(sid), precheck="true"))
        self.fire(sid)                                                    # 恢复了：提醒没了
        self.assertEqual(self.pf.call(self.pf.schedules.feed, [sid])["failing"], [])

    def test_timeout(self):
        with patch.object(precheck, "TIMEOUT", 1):
            kind, text = asyncio.run(precheck._local("sleep 5; echo 晚了", 1, {}))
        self.assertEqual((kind, text), ("error", "超时：1 秒还没跑完"))

    def test_run_now_always_runs(self):
        sid = self.save(precheck="true")
        self.pf.call(self.pf.schedules.run_now, sid)
        for _ in range(200):
            if not self.pf.schedules.running:
                break
            time.sleep(0.02)
        self.assertEqual(len(fresh.FakeChat.made), 1)
        self.assertEqual(self.runs(sid)[-1]["state"], "done")

    def test_other_machine(self):
        """指定了别的电脑：经 peers.forward 交给那台执行，环境变量写在命令前面；连不上算出错。"""
        import json
        from ccim.peers import Offline
        sent = []

        class Peers:
            me = {"name": "这台"}

            def machines(self, own=False):
                return [{"id": "m1", "name": "另一台"}, {"id": "me", "name": "这台", "me": True}]

            def forward(self, mid, method, path, body, headers):
                sent.append((mid, path, json.loads(body)))
                if mid == "off":
                    raise Offline()
                return 200, "application/json", json.dumps({"code": 0, "stdout": "有新消息\n", "stderr": ""}).encode()
        peers = Peers()
        self.assertEqual(precheck.clean({"command": "x", "machine": "另一台"}, peers)["machine"], "另一台")
        self.assertNotIn("machine", precheck.clean({"command": "x", "machine": "这台"}, peers))   # 就是这台：本机跑
        pf = type("P", (), {"peers": peers})()
        kind, text = asyncio.run(precheck.run(pf, "s1", {"command": "check.sh", "machine": "另一台", "timeout": 30}, 1700000000))
        self.assertEqual((kind, text), ("new", "有新消息"))
        mid, path, body = sent[0]
        self.assertEqual((mid, path, body["timeout"]), ("m1", "/api/remote/exec", 30))
        self.assertEqual(body["command"], "export CCIM_SCHEDULE=s1; export CCIM_PRECHECK_LAST=1700000000; check.sh")
        peers.machines = lambda own=False: [{"id": "off", "name": "另一台"}]
        self.assertEqual(asyncio.run(precheck.run(pf, "s1", {"command": "x", "machine": "另一台"}))[0], "error")

    def test_clean(self):
        pf = self.pf
        self.assertEqual(precheck.clean({"command": " x ", "timeout": 9999}, None), {"command": "x", "timeout": 600})
        self.assertIsNone(precheck.clean("  ", None))
        with self.assertRaises(schedules.Problem):
            self.save(precheck={"command": "x", "machine": "没有这台"})
        with self.assertRaises(schedules.Problem):                        # 共享电脑上的访客不能设
            self.save(precheck="x", account="guest1")
        sid = self.save(precheck="x")
        pf.call(pf.schedules.save, sid, {k: v for k, v in pf.schedules.get(sid).items() if k != "precheck"})
        self.assertEqual(pf.schedules.all()[sid]["precheck"]["command"], "x")   # 网页表单不带：不动
        with patch("ccim.remote.allowed", return_value=False), self.assertRaises(schedules.Problem):
            pf.call(pf.schedules.save, sid, dict(pf.schedules.get(sid), precheck="y"), True)   # 别的电脑转来的看开关
        pf.call(pf.schedules.save, sid, dict(pf.schedules.get(sid), precheck=None))
        self.assertIsNone(pf.schedules.all()[sid]["precheck"])

    # ----- 不出声的运行 -----

    def test_quiet_session_deleted(self):
        pf = self.pf
        sid = self.run_task(prompt="安静一点", quiet=True)
        self.assertNotIn(f"s-{sid}-run1", pf.chats())
        r = self.runs(sid)[-1]
        self.assertEqual((r["state"], r.get("run_chat"), r["chat"]), ("quiet", None, self.cid))
        self.assertEqual([x["type"] for x in pf.channel.logs.read(self.cid)], ["file"])   # 发过的文件照样在原对话里

    def test_quiet_not_counted(self):
        pf = self.pf
        sid = self.run_task(run="done1")
        s = pf.schedules.all()
        s[sid]["prompt"] = "安静一点"
        pf.schedules._write(s)
        for i in range(3):
            self.run_task(sid=sid, run=f"q{i}")
        # 以前留下的不出声的会话：清理时删掉，也不占名额
        chats = pf.chats()
        chats[f"s-{sid}-old"] = dict(chats.get(f"s-{sid}-done1"), run=f"{sid}:old", created="2099-01-01 00:00:00")
        pf.store.write(chats)
        pf.channel.logs.append(pf.schedules._log(sid), {"type": "run", "id": f"{sid}:old", "state": "quiet",
                                                        "chat": self.cid, "run_chat": f"s-{sid}-old"})
        with patch.object(schedules, "RUN_KEEP", 1), patch.object(schedules, "FEED_DAYS", 100000):
            asyncio.run_coroutine_threadsafe(pf.schedules._prune(sid), pf.loop).result(5)
        left = sorted(k for k, m in pf.chats().items() if m.get("schedule") == sid)
        self.assertEqual(left, [f"s-{sid}-done1"])                        # 有结果的那次还在
        old = next(r for r in self.runs(sid) if r["id"] == f"{sid}:old")
        self.assertIsNone(old["run_chat"])

    def test_agent_quiet_deleted(self):
        pf = self.pf
        sid = pf.call(pf.schedules.save, None, {"name": "巡查", "prompt": "安静一点", "freq": "daily", "time": "09:00",
                                                "target": {"kind": "agent", "id": self.aid}, "quiet": True})["id"]
        self.fire(sid)
        r = self.runs(sid)[-1]
        self.assertEqual((r["state"], r.get("chat")), ("quiet", None))
        self.assertFalse([k for k, m in pf.chats().items() if m.get("schedule") == sid])

if __name__ == "__main__":
    unittest.main()
