"""已完成的对话到期自动清理时，临时文件夹里发过的文件、还在用的文件夹留着；用户自己删对话照旧（#1024）。真平台，临时主目录。"""
import asyncio, os, time, unittest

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

    def test_user_delete_unchanged(self):
        p = self.make("w-mine", {"成片.mp4": "v" * 3000})
        self.pf.channel.logs.append("w-mine", {"type": "file", "path": os.path.join(p, "成片.mp4"), "name": "成片.mp4"})
        self.run_(self.pf.delete_chat("w-mine"))                # 用户自己删：和以前一样移到废纸篓
        self.assertFalse(os.path.exists(p))
        self.assertTrue(any("w-mine" in n for n in self.trash()))


if __name__ == "__main__":
    unittest.main()
