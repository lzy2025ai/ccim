"""对话之间转交（#714）：侧边对话、侧边对话里被 @ 的也能 send_to_chat，只能转给同一个 Agent，转交来的那一轮不能再转；
同一个对话再连一次工具清单不变；Agent 运行的命令发来的、以用户身份操作对话的请求被拒绝。不跑真实对话。"""
import asyncio
import json
import os
import subprocess
import sys
import unittest

from ccim import session

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # 引用别的测试文件：按模块名跑、按目录发现都要找得到
import test_share
import test_side_mention


class RelaySideTests(unittest.TestCase):
    setUp = test_side_mention.SideMentionTests.setUp
    group = test_side_mention.SideMentionTests.group

    def chats(self):
        pf = self.pf
        main = self.group()
        side = pf.run(pf.side_chat(main))
        sat = pf.mentions._ensure(side, self.helper, None, "写公众号", side=True)
        return main, side, sat

    def names(self, cid):
        async def go():
            chat = self.real_bridge(cid).chat(cid, "p2p")
            return [t.name for t in chat._tool_list()], [t.name for t in chat._tool_list()]
        return asyncio.run_coroutine_threadsafe(go(), self.pf.loop).result(20)

    def test_side_chats_get_send_to_chat(self):
        main, side, sat = self.chats()
        for cid in (main, side, sat):
            first, again = self.names(cid)
            self.assertIn("send_to_chat", first, cid)
            self.assertEqual(first, again, cid)                       # 再连一次（工具在连接时算）清单不变
        side_names = set(self.names(side)[0])
        self.assertNotIn("ask_agent", side_names)                     # 侧边对话照旧不给的
        self.assertIn("search_chats", side_names)
        prompt = self.real_bridge(side).entry["role"]
        self.assertIn("send_to_chat", prompt)
        self.assertIn("不是工具丢了", prompt)
        self.assertIn("send_to_chat", self.real_bridge(sat).entry["role"])

    def relay(self, src, target, cur=None):
        pf = self.pf
        chats = pf.chats()
        chats[target]["session_id"] = "s-" + target
        pf.store.write(chats)

        async def go():
            chat = self.real_bridge(src).chat(src, "p2p")
            chat.current = (cur,)
            tool = next(t for t in chat._tool_list() if t.name == "send_to_chat")
            return await tool.handler({"id": target, "text": "把这段交过去"})
        return asyncio.run_coroutine_threadsafe(go(), pf.loop).result(20)

    def test_relay_from_side_chats(self):
        pf = self.pf
        main, side, sat = self.chats()
        other = pf.call(pf.new_chat, agent=self.main_agent, title="另一个对话")
        out = self.relay(side, other)                                 # 侧边对话转给同一个 Agent 的另一个对话
        self.assertFalse(out.get("is_error"), out)
        self.assertEqual(self.tasks[-1][0], other)
        self.assertTrue(self.tasks[-1][1].relayed)
        rec = [r for r in pf.channel.logs.read(other) if r.get("type") == "user"][-1]
        self.assertTrue(rec["relay"])
        self.assertEqual(rec["from_chat"], side)

        mine = pf.call(pf.new_chat, agent=self.helper, title="开发助手自己的对话")
        out = self.relay(sat, mine)                                   # 侧边对话里被 @ 的：转给它自己的对话
        self.assertFalse(out.get("is_error"), out)
        self.assertEqual(self.tasks[-1][0], mine)

        out = self.relay(sat, other)                                  # 别的 Agent 的对话不行
        self.assertTrue(out.get("is_error"))
        self.assertIn("同一个 Agent", out["content"][0]["text"])

        n = len(self.tasks)
        out = self.relay(side, other, cur=self.tasks[-1][1])          # 转交来的那一轮不能再转
        self.assertTrue(out.get("is_error"))
        self.assertEqual(len(self.tasks), n)


class AgentOriginTests(unittest.TestCase):
    setUp = test_share.ShareTests.setUp

    def post(self, path, body, agent, key=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith("CCIM_")}
        if agent:
            env.update(CCIM_TOKEN="t", CCIM_CHAT="w-1")
        code = ("import json,sys,urllib.request,urllib.error\n"
                "r=urllib.request.Request(sys.argv[1],data=sys.argv[2].encode(),method='POST',"
                "headers=dict({'X-CCIM':'1','Content-Type':'application/json'},**({'X-CCIM-App':sys.argv[3]} if len(sys.argv)>3 else {})))\n"
                "try:\n print(urllib.request.urlopen(r,timeout=20).status)\n"
                "except urllib.error.HTTPError as e:\n print(e.code)\n")
        r = subprocess.run([sys.executable, "-I", "-c", code, f"http://127.0.0.1:{self.port}{path}", json.dumps(body)] + ([key] if key else []),
                           env=env, capture_output=True, text=True, timeout=60)
        return int(r.stdout.strip() or 0)

    def test_agent_command_cannot_send_as_user(self):
        cid = self.pf.call(self.pf.new_chat, agent=self.owner_agent)
        self.assertEqual(self.post("/api/chat/send", {"id": cid, "text": "冒充用户"}, agent=True), 403)
        self.assertEqual(self.post("/api/chat/mention", {"id": cid, "text": "x"}, agent=True), 403)
        self.assertEqual([r for r in self.pf.channel.logs.read(cid) if r.get("type") == "user"], [])
        self.assertNotEqual(self.post("/api/chat/delete", {"id": "w-none"}, agent=False), 403)   # 用户自己的进程照常
        self.assertNotEqual(self.post("/api/schedule/list", {}, agent=True), 403)               # ccim schedule 照常能用

    def test_connected_app_with_key(self):
        """被 Agent 启动过的应用带着登记时的凭据来，照常能发（#724）；Agent 自己不能登记应用。"""
        from ccim import appconn
        cid = self.pf.call(self.pf.new_chat, agent=self.owner_agent)
        app = {"id": "aib", "name": "AIB", "origin": "app://aib"}
        self.assertEqual(self.post("/api/appconn/connect", app, agent=True), 403)
        self.assertEqual(self.post("/api/appconn/connect", app, agent=False), 200)
        key = appconn.connect("aib", "AIB", "app://aib")[1]
        self.assertEqual(self.post("/api/chat/send", {"id": cid, "text": "x"}, agent=True, key="wrong"), 403)
        self.assertNotEqual(self.post("/api/chat/delete", {"id": "w-none"}, agent=True, key=key), 403)
        self.assertEqual(self.post("/api/appconn/disconnect", {"id": "aib"}, agent=True), 403)
        appconn.disconnect("aib")
        self.assertEqual(self.post("/api/chat/delete", {"id": "w-none"}, agent=True, key=key), 403)   # 断开后凭据作废


if __name__ == "__main__":
    unittest.main()
