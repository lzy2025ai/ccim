"""已完成的对话到期自动清理时，临时文件夹里发过的文件、还在用的文件夹留着；用户自己删对话照旧（#1024）。真平台，临时主目录。"""
import asyncio, json, os, time, unittest

from ccim import storage
from tests.contract_env import PlatformCase

OLD = time.time() - 60 * 86400


def stamp(t):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))


def age(p):
    for d, ds, fs in os.walk(p):
        for n in ds + fs:
            os.utime(os.path.join(d, n), (OLD, OLD), follow_symlinks=False)
    os.utime(p, (OLD, OLD))


class Expire(PlatformCase):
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

    def test_user_delete_unchanged(self):
        p = self.make("w-mine", {"成片.mp4": "v" * 3000})
        self.pf.channel.logs.append("w-mine", {"type": "file", "path": os.path.join(p, "成片.mp4"), "name": "成片.mp4"})
        self.run_(self.pf.delete_chat("w-mine"))                # 用户自己删：和以前一样移到废纸篓
        self.assertFalse(os.path.exists(p))
        self.assertTrue(any("w-mine" in n for n in self.trash()))


if __name__ == "__main__":
    unittest.main()
