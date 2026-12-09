"""Codex 模型列表补上正在用、清单里没有的模型（#729）。"""
import json, os, tempfile, unittest
from unittest import mock

from ccim import models


class CodexModelsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        cache = os.path.join(self.tmp, "models_cache.json")
        with open(cache, "w") as f:
            json.dump({"models": [{"slug": "gpt-6.1-sol", "display_name": "GPT-6.1-Sol", "visibility": "list"},
                                  {"slug": "gpt-hidden", "visibility": "hide"}]}, f)
        models._CODEX[:] = [None, []]
        real = os.path.expanduser
        self.patches = [mock.patch("os.path.expanduser",
                                   lambda p: cache if p == "~/.codex/models_cache.json" else real(p))]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        models._CODEX[:] = [None, []]

    def _run(self, cfg_model, global_model=None, agent_models=()):
        ag = {f"a{i}": {"base": "codex", "model": m} for i, m in enumerate(agent_models)}
        ag["c"] = {"base": "claude", "model": "opus"}
        with mock.patch("ccim.codex.defaults", return_value=(cfg_model, None)), \
             mock.patch("ccim.registry.global_config", return_value={"codex_model": global_model} if global_model else {}), \
             mock.patch("ccim.agents.all_agents", return_value=list(ag)), \
             mock.patch("ccim.agents.get", side_effect=ag.get):
            return models.codex()

    def test_in_use_added_first(self):
        out = self._run("gpt-6.2-sol", "gpt-6.3-luna", ["gpt-6.1-sol", "gpt-6.2-sol", "gpt-7-terra"])
        self.assertEqual([m[0] for m in out], ["gpt-6.2-sol", "gpt-6.3-luna", "gpt-7-terra", "gpt-6.1-sol"])
        self.assertEqual(out[0][1], "GPT-6.2-Sol")
        self.assertEqual(out[2][1], "GPT-7-Terra")

    def test_nothing_missing(self):
        out = self._run("gpt-6.1-sol")
        self.assertEqual([m[0] for m in out], ["gpt-6.1-sol"])

    def test_no_cache_still_lists_in_use(self):
        os.remove(os.path.join(self.tmp, "models_cache.json"))
        out = self._run("gpt-6.2-sol")
        self.assertEqual([m[0] for m in out], ["gpt-6.2-sol"])


if __name__ == "__main__":
    unittest.main()
