"""开发页批量上线（#207）：先检查、叠在一起的按顺序、中途合不上的跳过、其余照常上线（第二轮）。不连 GitHub，用一个临时仓库里的两个提交假装是两个 PR。"""
import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ccim import devpanel, runtime


class ShipTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        repo = os.path.realpath(self.tmp.name)
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@example.com")
        git = lambda *a: subprocess.run(["git", "-C", repo, *a], capture_output=True, text=True, env=env, check=True).stdout.strip()
        git("init", "-q", "-b", "main")
        for n in ("a", "b"):                      # B 里包含 A：B 叠在 A 后面
            with open(os.path.join(repo, n), "w") as f:
                f.write(n)
            git("add", n)
            git("commit", "-q", "-m", n)
        git("update-ref", "refs/remotes/origin/main", "HEAD~1")
        self.A, self.B = git("rev-parse", "HEAD~1"), git("rev-parse", "HEAD")
        self.draft = set()

        def gh(repo_name, args, timeout=60):
            n = int(args[2])
            return subprocess.CompletedProcess(args, 0, json.dumps({
                "number": n, "title": f"需求 #{n + 1}", "state": "OPEN", "isDraft": n in self.draft, "mergeStateStatus": "CLEAN",
                "statusCheckRollup": [], "headRefName": "main", "headRefOid": {900: self.A, 901: self.B}[n],
                "closingIssuesReferences": []}), "")

        def run(cmd, **k):                        # 不连网：fetch 当成功，其余照常在临时仓库里跑
            if "fetch" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.run(cmd, capture_output=True, text=True)

        for p in (patch.object(devpanel, "_gh", gh), patch.object(devpanel, "_run", run),
                  patch.object(runtime, "_repo", lambda: repo), patch.object(runtime, "_stable", lambda: os.path.join(repo, ".stable"))):
            p.start()
            self.addCleanup(p.stop)
        self.dev = object.__new__(devpanel.Dev)
        self.dev.job, self.dev._publish = {}, lambda: None
        self.calls = []
        self.dev._enqueue = lambda done: self.calls.append("UPDATE") or False   # 合完交给排队重启（#672）
        self.dev._watch_deploy = lambda *a: None
        self.dev._links = lambda repo: {}
        self.dev._note = self.dev._live_tick = lambda *a, **k: None             # 网页顶部的推送（#862）不写到本机

    def ship(self, prs):
        """排进上线队列（#1104），在这个线程里做完。"""
        self.dev._kick = lambda: None
        self.dev.cache = None
        self.dev.ship(prs)
        return self.dev._run_line()

    def test_check_orders_stacked(self):
        r = self.dev.check([901, 900])["items"]
        self.assertEqual([x["pr"] for x in r], [900, 901])
        self.assertEqual(r[1]["after"], [900])
        self.assertFalse(any(x["problem"] for x in r), r)

    def test_check_draft_blocks_the_one_stacked_on_it(self):
        self.draft.add(900)
        r = self.dev.check([901, 900])["items"]
        self.assertEqual(r[0]["problem"], "还是草稿")
        self.assertIn("900", r[1]["problem"])

    def test_one_fails_rest_still_ships(self):
        def merge(it, tag, heads, line=None):
            self.calls.append((it["pr"], dict(heads)))
            if it["pr"] == 901:
                raise RuntimeError("检查没通过")
        self.dev._merge = merge
        self.assertEqual(self.ship([901, 900]), "#901 已上线")     # 901 合不上：跳过它，已合的 900 照常更新
        self.assertEqual(self.calls, [(900, {}), (901, {900: self.A}), "UPDATE"])
        self.assertEqual([m["tag"] for m in self.dev.job["missed"]], ["#902"])
        self.assertIn("检查没通过", self.dev.job["missed"][0]["why"])

    def test_first_fails_nothing_ships(self):
        def merge(it, tag, heads, line=None):
            self.calls.append(it["pr"])
            raise RuntimeError("冲突")
        self.dev._merge = merge
        with self.assertRaises(RuntimeError) as cm:                       # 900 合不上，叠在它后面的 901 也跳过，一个都没合上就不更新
            self.ship([901, 900])
        self.assertIn("一个都没合上", str(cm.exception))
        self.assertEqual(self.calls, [900])
        self.assertIn("叠在没合上的 #901 后面", {m["tag"]: m["why"] for m in self.dev.job["missed"]}["#902"])

    def test_one_problem_keeps_the_batch(self):
        """一次点的里面有合不了的：这一次的一个都不动，各自写明原因。"""
        self.draft.add(901)
        self.dev._merge = lambda it, tag, heads, line=None: self.calls.append(it["pr"])
        with self.assertRaises(RuntimeError):
            self.ship([901, 900])
        self.assertEqual(self.calls, [])
        why = {m["tag"]: m["why"] for m in self.dev.job["missed"]}
        self.assertEqual(why["#902"], "还是草稿")
        self.assertIn("#902", why["#901"])

    def test_all_ship(self):
        self.dev._merge = lambda it, tag, heads, line=None: self.calls.append(it["pr"])
        self.assertEqual(self.ship([901, 900]), "#901、#902 已上线")
        self.assertEqual(self.calls, [900, 901, "UPDATE"])


if __name__ == "__main__":
    unittest.main()
