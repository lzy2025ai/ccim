"""起标题、一句话进度、存成 Agent 时起草说明（#995）：交给模型的对话文字里的 @路径 当普通文字，不当成要附上的文件。"""
import asyncio
import unittest
from unittest.mock import patch

import claude_agent_sdk

from ccim import board


class AtPlainTests(unittest.TestCase):
    def grab(self, run):
        got = []

        async def fake(prompt, options):
            got.append((prompt, options))
            yield claude_agent_sdk.AssistantMessage(content=[claude_agent_sdk.TextBlock(text="进度：好\n标题：好")], model="x")
        with patch.object(claude_agent_sdk, "query", fake):
            asyncio.run(run())
        self.assertEqual(len(got), 1)
        return got[0]

    def test_brief(self):
        prompt, opts = self.grab(lambda: board.make_brief("看 @/tmp/x.txt", "好的", first="看 @/tmp/x.txt"))
        self.assertIn("@/tmp/x.txt", prompt)
        self.assertEqual(opts.env.get("CLAUDE_CODE_DISABLE_ATTACHMENTS"), "1")

    def test_draft_agent(self):
        from ccim import platform

        class Logs:
            def read(self, cid):
                return [{"type": "user", "text": "看 @/tmp/x.txt"}, {"type": "answer", "text": "好的"}]
        pf = platform.Platform.__new__(platform.Platform)
        pf.channel = type("C", (), {"logs": Logs()})()
        prompt, opts = self.grab(lambda: pf.draft_agent("c1"))
        self.assertIn("@/tmp/x.txt", prompt)
        self.assertEqual(opts.env.get("CLAUDE_CODE_DISABLE_ATTACHMENTS"), "1")


if __name__ == "__main__":
    unittest.main()
