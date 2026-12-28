"""档案面板（#989）：记忆清单、读改删，成果汇总，工作区近况。"""
import json, os, shutil, tempfile, time, unittest
from unittest import mock

from ccim import profile as p
from ccim import workspace


class MemoryTest(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp())
        self.mem = os.path.join(tempfile.mkdtemp(), "memory")
        self.trash = tempfile.mkdtemp()
        os.makedirs(self.mem)
        for d in (self.root, os.path.dirname(self.mem), self.trash):
            self.addCleanup(shutil.rmtree, d, True)
        for k, v in {"TRASH": self.trash, "HAS_TRASH": True}.items():
            m = mock.patch.object(workspace, k, v)
            m.start()
            self.addCleanup(m.stop)
        self._w("a.md", "---\nname: 合并不等于上线\ndescription: 等重启后才说上线\nmetadata:\n  type: feedback\n---\n\n正文")
        self._w("b.md", "# 没有头的记忆\n第二行")
        self._w(p.INDEX, "- [合并](a.md) — 说明\n- [别的](b.md) — 说明\n")
        with open(os.path.join(self.root, "CLAUDE.md"), "w") as f:
            f.write("# 说明")

    def _w(self, name, text):
        with open(os.path.join(self.mem, name), "w") as f:
            f.write(text)

    def test_list(self):
        r = p.memory(self.root, self.mem, "claude")
        names = {m["name"]: m for m in r["memory"]}
        self.assertEqual(set(names), {"a.md", "b.md"})          # 索引不算一条
        self.assertEqual(names["a.md"]["title"], "合并")              # 索引里的标题优先
        self._w(p.INDEX, "")                                        # 索引里没有：用文件里的 name
        again = {m["name"]: m for m in p.memory(self.root, self.mem, "claude")["memory"]}
        self.assertEqual(again["a.md"]["title"], "合并不等于上线")
        self.assertEqual(names["a.md"]["type"], "feedback")
        self.assertEqual(names["b.md"]["desc"], "没有头的记忆")
        self.assertEqual([d["name"] for d in r["docs"]], ["CLAUDE.md"])

    def test_codex_has_no_auto_memory(self):
        with open(os.path.join(self.root, "AGENTS.md"), "w") as f:
            f.write("x")
        r = p.memory(self.root, self.mem, "codex")
        self.assertEqual(r["memory"], [])
        self.assertEqual([d["name"] for d in r["docs"]], ["AGENTS.md"])
        with self.assertRaises(p.Problem):
            p.mem_read(self.root, self.mem, "codex", "mem", "a.md")

    def test_names_stay_inside(self):
        for kind, name in (("mem", "../x.md"), ("mem", p.INDEX), ("mem", "a.txt"), ("doc", "README.md"), ("doc", "../CLAUDE.md")):
            with self.assertRaises(p.Problem):
                p.mem_read(self.root, self.mem, "claude", kind, name)

    def test_read_save(self):
        r = p.mem_read(self.root, self.mem, "claude", "mem", "a.md")
        self.assertEqual(r["body"].strip(), "正文")
        r2 = p.mem_save(self.root, self.mem, "claude", "mem", "a.md", "新的", r["mtime"])
        self.assertEqual(r2["body"].strip(), "新的")
        self.assertTrue(r2["text"].startswith("---\nname: 合并不等于上线\n"))     # 开头那段没动
        self.assertEqual(r2["type"], "feedback")
        with self.assertRaises(p.Problem):                     # 打开后又被改过：不覆盖
            p.mem_save(self.root, self.mem, "claude", "mem", "a.md", "x", r["mtime"] - 100)
        d = p.mem_save(self.root, self.mem, "claude", "doc", "CLAUDE.md", "# 改了", None)
        self.assertEqual(d["text"], "# 改了")

    def test_delete_drops_index_line(self):
        p.mem_delete(self.root, self.mem, "claude", "a.md")
        self.assertFalse(os.path.exists(os.path.join(self.mem, "a.md")))
        self.assertEqual(os.listdir(self.trash), ["a.md"])
        with open(os.path.join(self.mem, p.INDEX)) as f:
            self.assertEqual(f.read(), "- [别的](b.md) — 说明\n")


class OutputsTest(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        p._cache.clear()

    def _log(self, cid, rows):
        f = os.path.join(self.dir, cid + ".jsonl")
        with open(f, "w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        return f

    def test_merge(self):
        doc = os.path.join(self.dir, "周报.md")
        code = os.path.join(self.dir, "a.py")
        for f in (doc, code):
            open(f, "w").close()
        self._log("c1", [
            {"type": "user", "text": "写周报", "at": 1},
            {"type": "file", "path": doc, "name": "周报.md", "at": 10, "snap": "s1"},
            {"type": "answer", "id": "r1", "text": "好了", "changed": [{"path": doc}, {"path": code, "new": True}], "at": 11},
            {"type": "answer", "id": "r2", "changed": [{"path": "/nope/gone.txt", "deleted": True}], "at": 12},
        ])
        self._log("c2", [{"type": "file", "path": doc, "name": "周报.md", "at": 20, "snap": "s2"}])
        rows = p.outputs(["c1", "c2"], lambda c: os.path.join(self.dir, c + ".jsonl"), lambda c: {"c1": "一", "c2": "二"}[c])
        self.assertEqual([r["name"] for r in rows], ["周报.md", "a.py"])
        d = rows[0]
        self.assertEqual((d["times"], d["chat"], d["chat_title"], d["snap"], d["kind"], d["sent"]), (3, "c2", "二", "s2", "doc", True))
        self.assertEqual((rows[1]["kind"], rows[1]["rid"]), ("code", "r1"))

    def test_cache_follows_file(self):
        f = self._log("c", [{"type": "file", "path": "/x/a.png", "at": 1}])
        lf = lambda c: f
        self.assertEqual(len(p.outputs(["c"], lf, str)), 1)
        time.sleep(0.01)
        with open(f, "a") as fh:
            fh.write(json.dumps({"type": "file", "path": "/x/b.png", "at": 2}) + "\n")
        rows = p.outputs(["c"], lf, str)
        self.assertEqual([r["name"] for r in rows], ["b.png", "a.png"])
        self.assertEqual(rows[0]["kind"], "image")

    def test_ws_summary(self):
        inside = os.path.join(self.dir, "x.md")
        open(inside, "w").close()
        r = p.ws_summary(self.dir, [{"path": inside, "at": 2}, {"path": "/elsewhere/y.md", "at": 1}])
        self.assertEqual([x["rel"] for x in r["recent"]], ["x.md"])
        self.assertEqual(r["root"], self.dir)


if __name__ == "__main__":
    unittest.main()
