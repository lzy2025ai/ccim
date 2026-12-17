"""@ Agent 时上文里没选 Agent 的对话原本的助手怎么署名（#177）：写明是对话原本的助手和底座，不会被读成被 @ 的人自己。"""
import unittest
from types import SimpleNamespace

from ccim.mentions import Mentions


class Label(unittest.TestCase):
    def name(self, base, model=None):
        pf = SimpleNamespace(_effective=lambda m, c: {"base": base, "model": model})
        return Mentions._name(SimpleNamespace(pf=pf), {}, {"type": "answer"})

    def test_claude(self):
        self.assertEqual(self.name("claude", "sonnet"), "对话原本的助手（Claude Code · sonnet）")

    def test_codex_without_model(self):
        self.assertEqual(self.name("codex"), "对话原本的助手（Codex）")


if __name__ == "__main__":
    unittest.main()
