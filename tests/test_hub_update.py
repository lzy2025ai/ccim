"""服务器总控的部署脚本（#929）：新旧两版之间只有 Python 代码或依赖变了才重启。只跑脚本里判断的那个函数，不碰服务。"""
import os
import shutil
import subprocess
import tempfile
import unittest

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "deploy", "hub-update.sh")


@unittest.skipUnless(shutil.which("bash"), "需要 bash")
class NeedsRestartTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old, self.new = os.path.join(self.tmp.name, "old"), os.path.join(self.tmp.name, "new")
        for d in (self.old, self.new):
            self.put(d, "pyproject.toml", "[project]\nname = 'ccim'\n")
            self.put(d, "ccim/hubserver.py", "x = 1\n")
            self.put(d, "ccim/web.html", "<html>1</html>\n")
            self.put(d, "docs/a.md", "a\n")
            self.put(d, "tests/test_a.py", "a = 1\n")

    def put(self, root, rel, text):
        p = os.path.join(root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)

    def restart(self, old=None):
        code = 'source "$1" --source-only; if needs_restart "$2" "$3"; then echo restart; else echo keep; fi'
        r = subprocess.run(["bash", "-c", code, "bash", SCRIPT, old or self.old, self.new], capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip() == "restart"

    def test_syntax(self):
        self.assertEqual(subprocess.run(["bash", "-n", SCRIPT]).returncode, 0)

    def test_upload_wait_outlasts_the_sender(self):
        """服务器读上传的限时要比发起方每次 ssh 的限时长：短了的话，线路慢时每次都在传到一半被掐断。"""
        import re
        root = os.path.dirname(os.path.dirname(SCRIPT))
        with open(SCRIPT, encoding="utf-8") as f:
            server = int(re.search(r"^timeout (\d+) head ", f.read(), re.M).group(1))
        with open(os.path.join(root, ".github", "workflows", "deploy.yml"), encoding="utf-8") as f:
            sender = int(re.search(r"timeout (\d+) ssh ", f.read()).group(1))
        self.assertGreater(server, sender)

    def test_same_code_keeps_running(self):
        self.assertFalse(self.restart())

    def test_page_docs_tests_only(self):
        self.put(self.new, "ccim/web.html", "<html>2</html>\n")
        self.put(self.new, "docs/a.md", "b\n")
        self.put(self.new, "tests/test_a.py", "a = 2\n")
        self.put(self.new, "ccim/static/new.png", "x")
        self.assertFalse(self.restart())

    def test_python_changed(self):
        self.put(self.new, "ccim/hubserver.py", "x = 2\n")
        self.assertTrue(self.restart())

    def test_python_added_or_removed(self):
        self.put(self.new, "ccim/channels/new.py", "y = 1\n")
        self.assertTrue(self.restart())
        os.remove(os.path.join(self.new, "ccim/channels/new.py"))
        os.remove(os.path.join(self.new, "ccim/hubserver.py"))
        self.assertTrue(self.restart())

    def test_dependencies_changed(self):
        self.put(self.new, "pyproject.toml", "[project]\nname = 'ccim'\ndependencies = ['httpx']\n")
        self.assertTrue(self.restart())

    def test_no_previous_version(self):
        self.assertTrue(self.restart(old=os.path.join(self.tmp.name, "missing")))


if __name__ == "__main__":
    unittest.main()
