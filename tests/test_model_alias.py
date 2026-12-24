"""模型简称和具体型号的对应（#936）：以本机 claude 报的为准，没取到用内置的；/status 显示和按型号设的思考深度用同一份。"""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from ccim import commands, registry


class ModelAliasTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = patch.object(registry, "HOME", self.tmp.name)
        p.start()
        self.addCleanup(p.stop)

    def reported(self, rows):
        with open(os.path.join(self.tmp.name, "models.json"), "w") as f:
            json.dump({"claude": rows, "at": 0}, f)

    def test_builtin_when_nothing_reported(self):
        self.assertEqual(registry.aliases(), registry.ALIASES)
        self.assertEqual(commands._model_name(registry.ALIASES["sonnet"]), "sonnet")

    def test_follows_what_claude_reports(self):
        self.reported([{"value": "default", "resolvedModel": "claude-opus-9"},
                       {"value": "sonnet", "resolvedModel": "claude-sonnet-9[1m]"},
                       {"value": "fable", "resolvedModel": "claude-fable-9-1"},
                       {"value": "haiku"}])                                # 没报型号的：用内置的
        a = registry.aliases()
        self.assertEqual((a["sonnet"], a["fable"]), ("claude-sonnet-9", "claude-fable-9-1"))
        self.assertEqual((a["haiku"], a["opus"]), (registry.ALIASES["haiku"], registry.ALIASES["opus"]))
        self.assertNotIn("default", a)
        self.assertEqual(commands._model_name("claude-sonnet-9"), "sonnet")
        self.assertEqual(commands._model_name("claude-sonnet-9[1m]"), "sonnet")
        self.assertEqual(commands._model_name(registry.ALIASES["sonnet"]), registry.ALIASES["sonnet"])   # 旧型号照原样显示
        self.assertEqual(commands._model_name("opus"), "opus")

    def test_per_model_effort_uses_the_same_mapping(self):
        self.reported([{"value": "sonnet", "resolvedModel": "claude-sonnet-9"}])
        with patch.object(registry, "claude_defaults", lambda path: ("sonnet", "low", {"claude-sonnet-9": "high"})):
            self.assertEqual(registry.effective("/x")[:2], ("sonnet", "high"))

    def test_broken_file_falls_back(self):
        with open(os.path.join(self.tmp.name, "models.json"), "w") as f:
            f.write("[1, 2")
        self.assertEqual(registry.aliases(), registry.ALIASES)


if __name__ == "__main__":
    unittest.main()
