"""已完成的对话到期自动清理时，临时文件夹里发过的文件、还在用的文件夹留着；用户自己删对话照旧（#1024）。真平台，临时主目录。"""
import asyncio, builtins, contextlib, json, os, subprocess, sys, time, unittest
from types import SimpleNamespace
from unittest import mock

from ccim import storage
from tests.contract_env import PlatformCase

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@contextlib.contextmanager
def disk_full(how):
    """写保护标记失败（磁盘满了）：how=replace 替换那一步失败，how=write 写临时文件失败。别的文件照常。"""
    real_replace, real_open = os.replace, builtins.open

    def replace(src, dst, *a, **kw):
        if how == "replace" and str(dst).endswith("storage-keep.json"):
            raise OSError(28, "No space left on device")
        return real_replace(src, dst, *a, **kw)

    def open_(f, mode="r", *a, **kw):
        if how == "write" and str(f).endswith("storage-keep.json.tmp") and "w" in mode:
            raise OSError(28, "No space left on device")
        return real_open(f, mode, *a, **kw)
    with mock.patch("os.replace", replace), mock.patch("builtins.open", open_):
        yield

OLD = time.time() - 60 * 86400


def stamp(t):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))


def age(p):
    for d, ds, fs in os.walk(p):
        for n in ds + fs:
            os.utime(os.path.join(d, n), (OLD, OLD), follow_symlinks=False)
    os.utime(p, (OLD, OLD))


class Expire(PlatformCase):
    def setUp(self):
        super().setUp()
        from ccim import workspace                # 在没有废纸篓的系统（CI 的 Linux）上也按 macOS 的走：临时主目录里的 .Trash
        for p in (mock.patch.object(workspace, "HAS_TRASH", True), mock.patch.object(storage, "has_trash", lambda: True)):
            p.start()
            self.addCleanup(p.stop)

    def make(self, cid, files, **kw):
        p = os.path.join(self.home, "scratch", cid)
        os.makedirs(p, exist_ok=True)
        for n, data in files.items():
            with open(os.path.join(p, n), "w") as f:
                f.write(data)
        chats = self.pf.chats()
        chats[cid] = dict({"type": "p2p", "temp": {"base": "claude"}, "title": "整理 " + cid, "created": stamp(OLD),
                           "last_active": stamp(OLD), "archived": True, "archived_at": OLD}, **kw)
        self.pf.store.write(chats)
        self.pf.channel.logs.append(cid, {"type": "user", "text": "开始"})
        return p

    def run_(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.pf.loop).result(60)

    def trash(self):
        t = os.path.join(self.home, ".Trash")
        return os.listdir(t) if os.path.isdir(t) else []

    def test_expired_chat_keeps_sent_files(self):
        sent = self.make("w-sent", {"成片.mp4": "v" * 3000})
        self.pf.channel.logs.append("w-sent", {"type": "file", "path": os.path.join(sent, "成片.mp4"), "name": "成片.mp4"})
        other = self.make("w-other", {"周报.xlsx": "x" * 3000})
        self.make("w-relay", {})                                  # 别的对话代发了 w-other 里的文件
        self.pf.channel.logs.append("w-relay", {"type": "file", "path": os.path.join(other, "周报.xlsx"), "name": "周报.xlsx"})
        chats = self.pf.chats()
        chats["w-relay"].pop("archived")                          # 代发的那个对话没到期，记录还在
        self.pf.store.write(chats)
        plain = self.make("w-plain", {"tmp.txt": "t" * 3000})
        for p in (sent, other, plain):
            age(p)
        self.run_(self.pf.cleanup_archived())
        left = self.pf.chats()
        for c in ("w-sent", "w-other", "w-plain"):
            self.assertNotIn(c, left, c)                          # 对话本身照原来的规则到期删掉
        self.assertTrue(os.path.isfile(os.path.join(sent, "成片.mp4")))   # 发过的文件留着
        self.assertTrue(os.path.isfile(os.path.join(other, "周报.xlsx")))  # 别的对话代发的也留着
        self.assertFalse(os.path.exists(plain))                   # 没发过东西的照旧进废纸篓
        self.assertTrue(any("w-plain" in n for n in self.trash()))

    def test_expired_chat_keeps_folder_with_broken_log(self):
        p = self.make("w-bad", {"out.txt": "o" * 3000})
        with open(self.pf.channel.logs._f("w-bad"), "a") as f:
            f.write('{"type":"fi\n')
        age(p)
        self.run_(self.pf.cleanup_archived())
        self.assertNotIn("w-bad", self.pf.chats())
        self.assertTrue(os.path.isdir(p))

    def test_expired_chat_keeps_recently_touched_folder(self):
        p = self.make("w-new", {"out.txt": "o" * 3000})        # 文件夹里最近还有改动
        self.run_(self.pf.cleanup_archived())
        self.assertNotIn("w-new", self.pf.chats())
        self.assertTrue(os.path.isdir(p))

    # ----- 代发的对话的记录先删掉（同一批顺序不同、分两批、重启后）：照样认得出发过的文件 -----

    def relay(self, first_relay, **src_kw):
        mk = [("w-a-relay", {}), ("w-b-src", {"交付.pdf": "data"})]
        p = None
        for cid, files in (mk if first_relay else mk[::-1]):
            q = self.make(cid, files, **(src_kw if cid == "w-b-src" else {}))
            p = q if cid == "w-b-src" else p
        self.pf.channel.logs.append("w-a-relay", {"type": "file", "path": os.path.join(p, "交付.pdf"), "name": "交付.pdf"})
        age(p)
        return p

    def test_relay_first_same_batch(self):
        p = self.relay(True)
        self.run_(self.pf.cleanup_archived())
        self.assertEqual({"w-a-relay", "w-b-src"} & set(self.pf.chats()), set())
        self.assertTrue(os.path.isfile(os.path.join(p, "交付.pdf")))

    def test_source_first_same_batch(self):
        p = self.relay(False)
        self.run_(self.pf.cleanup_archived())
        self.assertTrue(os.path.isfile(os.path.join(p, "交付.pdf")))

    def test_relay_expires_in_earlier_batch(self):
        p = self.relay(True, archived=False)
        self.run_(self.pf.cleanup_archived())                    # 第一轮只有代发的对话到期
        self.assertNotIn("w-a-relay", self.pf.chats())
        storage._IDX.clear()                                      # 当成重启过：内存里的缓存没了
        self.done_now("w-b-src")                                  # 刚标完成（还没到期）：手动清理页上能不能勾
        row = self.page_row("w-b-src")
        self.assertIn("里面有发给你的文件", row["why"])           # 手动清理页也认得
        self.assertEqual(self.pf.storage.clean(["w-b-src"])["done"], [])
        chats = self.pf.chats()
        chats["w-b-src"].update(archived=True, archived_at=OLD)
        self.pf.store.write(chats)
        self.run_(self.pf.cleanup_archived())                    # 第二轮源目录的对话到期
        self.assertNotIn("w-b-src", self.pf.chats())
        self.assertTrue(os.path.isfile(os.path.join(p, "交付.pdf")))

    def done_now(self, cid):
        chats = self.pf.chats()
        chats[cid].update(archived=True, archived_at=time.time())
        self.pf.store.write(chats)

    def page_row(self, name):
        self.pf.storage.result = self.pf.storage.scan()
        return next(r for r in self.pf.storage.view()["scratch"] if r["name"] == name)

    def test_marker_has_no_message_text(self):
        p = self.relay(True)
        self.pf.channel.logs.append("w-a-relay", {"type": "answer", "text": "这是要保密的正文"})
        self.run_(self.pf.cleanup_archived())
        keep = storage.keep_file(self.pf.channel.logs.folder)
        with open(keep, encoding="utf-8") as f:
            text = f.read()
        self.assertNotIn("保密的正文", text)
        self.assertEqual(list(json.loads(text)["files"]), [os.path.realpath(os.path.join(p, "交付.pdf"))])

    def test_other_record_shapes(self):
        img = self.make("w-img", {"图.png": "p" * 3000})
        lst = self.make("w-lst", {"表.xlsx": "x" * 3000})
        two = self.make("w-two", {"稿.docx": "d" * 3000})
        self.make("w-two-fork", {}, temp={"base": "claude", "scratch": "w-two"})
        self.make("w-rel", {})
        logs = self.pf.channel.logs
        logs.append("w-rel", {"type": "file", "path": os.path.join(logs.folder, "snap", "x-图.png"), "orig": os.path.join(img, "图.png")})
        logs.append("w-rel", {"type": "mention", "files": [{"path": os.path.join(lst, "表.xlsx"), "name": "表.xlsx"}]})
        logs.append("w-two-fork", {"type": "file", "path": os.path.join(two, "稿.docx")})
        for p in (img, lst, two):
            age(p)
        self.run_(self.pf.cleanup_archived())
        self.assertEqual({"w-img", "w-lst", "w-two", "w-two-fork", "w-rel"} & set(self.pf.chats()), set())
        for f in (os.path.join(img, "图.png"), os.path.join(lst, "表.xlsx"), os.path.join(two, "稿.docx")):
            self.assertTrue(os.path.isfile(f), f)

    def test_sub_chat_folder_kept(self):
        self.make("w-group", {})
        sub = self.make("m-w-group-t1-a", {"成果.md": "m" * 3000}, mention_of="w-group")
        self.pf.channel.logs.append("w-group", {"type": "mention", "chat": "m-w-group-t1-a",
                                               "files": [{"path": os.path.join(sub, "成果.md")}]})
        age(sub)
        self.run_(self.pf.cleanup_archived())
        self.assertNotIn("m-w-group-t1-a", self.pf.chats())
        self.assertTrue(os.path.isfile(os.path.join(sub, "成果.md")))

    def test_rewind_keeps_marker(self):
        p = self.relay(True, archived=False)
        chats = self.pf.chats()
        chats["w-a-relay"].pop("archived")
        self.pf.store.write(chats)
        self.pf.channel.logs.replace("w-a-relay", [])            # 退回到最前面：发文件的那条没了
        self.done_now("w-b-src")
        self.assertIn("里面有发给你的文件", self.page_row("w-b-src")["why"])

    # ----- 保护标记写不进去（磁盘满了）、读不了记录：记录和对话都不动，下次再试 -----

    def fresh_process_sees(self, name):
        """新的 Python 进程里看这个临时文件夹里认得出的发过的文件。"""
        code = ("import json, sys; from ccim import registry, storage; registry.HOME = sys.argv[1]; "
                "print(json.dumps(sorted(storage.delivered_index(sys.argv[2])['files'].get(sys.argv[3], []))))")
        out = subprocess.run([sys.executable, "-c", code, self.home, self.pf.channel.logs.folder, name],
                             capture_output=True, text=True, env=dict(os.environ, PYTHONPATH=ROOT), check=True).stdout
        return [os.path.basename(p) for p in json.loads(out)]

    def check_retry(self, how):
        p = self.relay(True, archived=False)
        with disk_full(how):
            self.run_(self.pf.cleanup_archived())             # 只有代发的 A 到期，这次标记写不进去
        self.assertIn("w-a-relay", self.pf.chats())          # A 没删：对话和记录都在
        self.assertTrue(os.path.isfile(self.pf.channel.logs._f("w-a-relay")))
        self.assertFalse(os.path.exists(storage.keep_file(self.pf.channel.logs.folder)))
        self.assertEqual(self.fresh_process_sees("w-b-src"), ["交付.pdf"])
        self.run_(self.pf.cleanup_archived())                 # 恢复正常后再到期检查：这次删掉，标记留下
        self.assertNotIn("w-a-relay", self.pf.chats())
        self.assertEqual(self.fresh_process_sees("w-b-src"), ["交付.pdf"])
        chats = self.pf.chats()
        chats["w-b-src"].update(archived=True, archived_at=OLD)
        self.pf.store.write(chats)
        self.run_(self.pf.cleanup_archived())
        self.assertNotIn("w-b-src", self.pf.chats())
        self.assertTrue(os.path.isfile(os.path.join(p, "交付.pdf")))

    def test_replace_fails_then_retry(self):
        self.check_retry("replace")

    def test_write_fails_then_retry(self):
        self.check_retry("write")

    def test_unreadable_log_then_retry(self):
        p = self.relay(True, archived=False)
        f = self.pf.channel.logs._f("w-a-relay")
        os.chmod(f, 0)
        try:
            self.run_(self.pf.cleanup_archived())
            self.assertIn("w-a-relay", self.pf.chats())
            self.assertTrue(os.path.exists(f))
        finally:
            os.chmod(f, 0o644)
        self.run_(self.pf.cleanup_archived())
        self.assertNotIn("w-a-relay", self.pf.chats())
        self.assertEqual(self.fresh_process_sees("w-b-src"), ["交付.pdf"])
        self.assertTrue(os.path.isfile(os.path.join(p, "交付.pdf")))

    def test_same_batch_disk_full(self):
        p = self.relay(True)                                  # A、B 同一批到期，标记写不进去
        with disk_full("replace"):
            self.run_(self.pf.cleanup_archived())
        self.assertIn("w-a-relay", self.pf.chats())          # A 留着重试
        self.assertNotIn("w-b-src", self.pf.chats())         # B 的记录里没有要另记的，照删；文件夹因为 A 的记录还在而留着
        self.assertTrue(os.path.isfile(os.path.join(p, "交付.pdf")))
        self.run_(self.pf.cleanup_archived())
        self.assertNotIn("w-a-relay", self.pf.chats())
        self.assertEqual(self.fresh_process_sees("w-b-src"), ["交付.pdf"])

    def test_user_delete_fails_visibly(self):
        p = self.relay(True, archived=False)
        chats = self.pf.chats()
        chats["w-a-relay"].pop("archived")
        self.pf.store.write(chats)
        with disk_full("replace"):
            with self.assertRaises(Exception) as e:
                self.run_(self.pf.delete_chat("w-a-relay"))
        self.assertIn("没删", str(e.exception))
        self.assertIn("w-a-relay", self.pf.chats())
        self.assertTrue(os.path.isfile(self.pf.channel.logs._f("w-a-relay")))
        self.run_(self.pf.delete_chat("w-a-relay"))
        self.assertNotIn("w-a-relay", self.pf.chats())
        self.assertEqual(self.fresh_process_sees("w-b-src"), ["交付.pdf"])

    def test_rewind_fails_visibly(self):
        p = self.relay(True, archived=False)
        cid, logs, called = "w-a-relay", self.pf.channel.logs, []
        chats = self.pf.chats()
        chats[cid].pop("archived")
        self.pf.store.write(chats)
        logs.append(cid, {"type": "answer", "text": "好了"})

        async def rewind(*a):
            called.append(a)
        self.pf._bridge = lambda c: SimpleNamespace(chat=lambda x, t: SimpleNamespace(rewind=rewind))
        self.pf._rewind_plan = lambda rows, i, base, m: (None, None, None)
        before = open(logs._f(cid)).read()
        with disk_full("replace"):
            with self.assertRaises(Exception) as e:
                self.run_(self.pf.rewind_chat(cid, 0, False))
        self.assertIn("没退回", str(e.exception))
        self.assertEqual(open(logs._f(cid)).read(), before)   # 记录没动
        self.assertEqual(called, [])                          # 会话也没动
        self.run_(self.pf.rewind_chat(cid, 0, False))
        self.assertEqual(self.fresh_process_sees("w-b-src"), ["交付.pdf"])

    def test_rewrite_without_file_rows_needs_no_marker(self):
        cid, logs = "w-plain2", self.pf.channel.logs
        self.make(cid, {})
        logs.append(cid, {"type": "answer", "text": "没发文件", "id": "x1"})
        with disk_full("replace"):
            logs.drop(cid, "x1")                              # 删掉的记录里没有发过的文件：不用写标记，磁盘满了也能删
        self.assertEqual([r.get("id") for r in logs.read(cid) if r.get("id")], [])

    def test_remove_keeps_log_when_marker_fails(self):
        p = self.relay(True, archived=False)
        with disk_full("write"):
            self.pf.channel.logs.remove("w-a-relay")          # 直接删记录（定时任务的记录这类）：标记写不进去就不删
        self.assertTrue(os.path.isfile(self.pf.channel.logs._f("w-a-relay")))

    def test_user_delete_unchanged(self):
        p = self.make("w-mine", {"成片.mp4": "v" * 3000})
        self.pf.channel.logs.append("w-mine", {"type": "file", "path": os.path.join(p, "成片.mp4"), "name": "成片.mp4"})
        self.run_(self.pf.delete_chat("w-mine"))                # 用户自己删：和以前一样移到废纸篓
        self.assertFalse(os.path.exists(p))
        self.assertTrue(any("w-mine" in n for n in self.trash()))


if __name__ == "__main__":
    unittest.main()
