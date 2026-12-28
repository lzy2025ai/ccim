"""服务器总控只装 ccim 本身、不装 SDK（deploy/hub-update.sh 用 --no-deps）：总控和网页平台在没有 SDK 时也要能导入（#999）。

#983 让网页平台一启动就连带加载会话模块，总控起不来，部署一直装回上一个版本。新开的子进程里挡掉 SDK 再导入，
以后再有模块在顶层连带引入会话模块，这里就会失败。
"""
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SCRIPT = """
import sys
class Block:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] == "claude_agent_sdk":
            raise ModuleNotFoundError("No module named " + repr(name), name=name)
sys.meta_path.insert(0, Block())
import ccim.cli, ccim.hubserver, ccim.platform, ccim.peers
assert "claude_agent_sdk" not in sys.modules
print("ok")
"""


class HubWithoutSdk(unittest.TestCase):
    def test_imports(self):
        env = dict(os.environ, PYTHONPATH=ROOT + os.pathsep + os.environ.get("PYTHONPATH", ""))
        r = subprocess.run([sys.executable, "-c", SCRIPT], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        self.assertEqual(r.stdout.strip(), "ok")


if __name__ == "__main__":
    unittest.main()
