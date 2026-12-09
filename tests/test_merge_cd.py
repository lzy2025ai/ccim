"""合并命令的仓库判断按命令里 cd 的目录算（#717）：先 cd 到别的仓库再合并，不当成 ccim 自己的 PR。"""
import os, subprocess, tempfile, unittest
from unittest.mock import patch

from ccim import session

MERGE = "gh pr " + "merge"


class CdTargetTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(session._cd_target(f"cd ~/x && {MERGE} 9", "/w"), os.path.expanduser("~/x"))
        self.assertEqual(session._cd_target(f"cd '/a b' ; cd sub && {MERGE} 9", "/w"), "/a b/sub")
        self.assertEqual(session._cd_target(f"{MERGE} 9 && cd /later", "/w"), "/w")   # 合并之后的 cd 不算
        self.assertEqual(session._cd_target(f"{MERGE} 9", "/w"), "/w")

    def test_other_repo_not_blocked(self):
        d = tempfile.mkdtemp()
        other = os.path.join(d, "other")
        mine = os.path.join(d, "mine")
        for path, url in ((other, "https://github.com/someone/other-app.git"), (mine, "https://github.com/me/ccim.git")):
            os.makedirs(path)
            subprocess.run(["git", "init", "-q", path], check=True)
            subprocess.run(["git", "-C", path, "remote", "add", "origin", url], check=True)
        s = session.Chat.__new__(session.Chat)
        from ccim import devpanel, runtime
        with patch.object(runtime, "_is_dev_install", return_value=True), patch.object(devpanel, "_repo", return_value="me/ccim"):
            self.assertFalse(s._ccim_merge(f"cd {other} && {MERGE} 99", mine))   # 会话在 ccim 目录，但命令 cd 到了别的仓库
            self.assertTrue(s._ccim_merge(f"cd {mine} && {MERGE} 5", other))
            self.assertTrue(s._ccim_merge(f"{MERGE} 5", mine))


if __name__ == "__main__":
    unittest.main()
