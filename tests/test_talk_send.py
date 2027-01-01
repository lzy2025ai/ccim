"""按住说话直接发出来的话（#1138）：带 voice 时告诉助手这是语音转的文字，对话记录里不显示这句说明。"""
import unittest

from tests.contract_env import PlatformCase


class TalkSendTests(PlatformCase):
    def setUp(self):
        super().setUp()
        self.got = []

        async def send(cid, text, files=(), **kw):
            self.got.append((cid, text, kw))
        self.pf.send = send
        self.cid = self.pf.call(lambda: self.pf.new_chat(temp={"base": "hermes"}))

    def post(self, **body):
        st, d = self.api("POST", "/api/chat/send", {"id": self.cid, "files": [], **body})
        self.assertEqual(st, 200, d)
        for _ in range(100):
            if self.got:
                break
            self.pf.call(lambda: None)
        return self.got.pop()

    def test_voice_adds_hidden_note(self):
        cid, text, kw = self.post(text="把头图改成浅色的", voice=True)
        self.assertEqual((cid, text), (self.cid, "把头图改成浅色的"))     # 记进对话的还是原话
        self.assertIn("语音转成的文字", kw["hidden"])

    def test_typed_has_no_note(self):
        self.assertIsNone(self.post(text="把头图改成浅色的")[2]["hidden"])
        self.assertIsNone(self.post(text="把头图改成浅色的", voice=False)[2]["hidden"])

    def test_helper_keeps_ctx(self):
        _, _, kw = self.post(text="就是「头图」这件", voice=True, ctx="用户选的是对话 w-1")
        self.assertEqual(kw["ctx"], "用户选的是对话 w-1")


if __name__ == "__main__":
    unittest.main()
