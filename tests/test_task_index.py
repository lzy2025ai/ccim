"""给应用的任务索引（#1040）：随机造对话和各种状态变化，每一步都拿索引取的和逐个判断的逐字节比；
只碰变了的对话，不再把全部对话过一遍。平台是真的（临时主目录），不跑对话。"""
import json
import random
import time
from unittest import mock

from ccim import agents, board, registry, share
from tests.contract_env import PlatformCase


class TaskIndexTests(PlatformCase):
    def setUp(self):
        super().setUp()
        self.dev, self.writer = self.agent("开发"), self.agent("写作")
        self.logs = self.pf.channel.logs
        self.now = time.time()

    def stamp(self, t):
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))

    def compare(self, what=""):
        """索引取的 == 逐个判断的（主人、访客，几种 limit），校验也没发现漏的。"""
        share._map["at"] = 0                  # 这一步里两边用同一份 owner_map
        for acct in (None, "g1"):
            keep = lambda cid, a=acct: share.owner_map(self.pf).get(cid) == a
            for limit in (0, 2, 20, 200):
                with registry.snapshot():
                    want = board.tasks(self.pf, keep, limit)
                with registry.snapshot():
                    got = board.tasks(self.pf, keep, limit, pick=board.task_pick(self.pf, acct, limit))
                self.assertEqual(json.dumps(got, sort_keys=True, ensure_ascii=False),
                                 json.dumps(want, sort_keys=True, ensure_ascii=False), (what, acct, limit))
        self.assertEqual(self.pf.task_index.verify(), [], what)

    def test_random_changes(self):
        for seed in (1, 2, 3):
            with self.subTest(seed=seed):
                self.run_seed(seed)

    def run_seed(self, seed):
        rnd = random.Random(seed)
        pf, logs, dev, writer = self.pf, self.logs, self.dev, self.writer
        now = self.now
        times = [self.stamp(now - k * 60) for k in range(6)]     # 只有几个时刻：最近活动经常一样，看同一时间的先后
        chats = {}
        made = [0]

        def row(kind):
            t = now + rnd.random() * 1000
            return {"user": {"type": "user", "text": "问", "at": t},
                    "sched": {"type": "user", "text": "定时", "sched": True, "at": t},
                    "feed": {"type": "user", "text": "动态里回的", "feed_run": "f1", "at": t},
                    "relay": {"type": "user", "text": "转来的", "from_chat": "w-x", "at": t},
                    "done": {"type": "answer", "text": "答", "state": "done", "at": t},
                    "error": {"type": "answer", "text": "错", "state": "error", "at": t},
                    "card": {"type": "card", "id": "c1", "text": "批准", "buttons": [{"text": "好", "value": "y"}], "at": t},
                    "card_ok": {"type": "card", "id": "c1", "text": "批准了", "at": t},
                    "secret": {"type": "secret", "id": "s1", "state": "pending", "at": t},
                    "mention": {"type": "mention", "id": "r1", "agent": writer, "state": "done", "at": t, "done_at": t + 1},
                    }[kind]

        def new_cid(**m):
            made[0] += 1
            cid = m.pop("cid", None) or f"w-{seed}-{made[0]:03d}"
            chats[cid] = {"agent": dev, "title": cid, "created": times[-1], "last_active": rnd.choice(times), **m}
            for k in rnd.sample(["user", "done", "user", "done", "error", "card", "sched"], rnd.randint(0, 4)):
                logs.append(cid, row(k))
            return cid

        for _ in range(40):
            new_cid(**rnd.choice([{}, {}, {"seen_at": now + 2000}, {"busy": True}, {"archived": True}, {"account": "g1"},
                                  {"agent": None, "temp": {"base": "claude"}}, {"bg_task": True}, {"helper": "desk"},
                                  {"agent": writer}, {"agent": writer, "seen_at": now + 2000}]))
        g = new_cid(members=[writer])
        logs.append(g, row("user"))
        logs.append(g, row("done"))                                  # 群聊回答过：成员在干活、等额度时它的 attention 会变
        sub = new_cid(cid=f"m-{g}-{writer}", agent=writer, mention_of=g)
        sched = f"s-sch1-{dev}"
        new_cid(cid=sched, schedule="sch1")
        new_cid(schedule="sch2")                                    # 每次新开的定时任务对话：不列
        pf.store.write(chats)
        self.compare("建好")
        built = pf.task_index.rebuilt

        def pick():
            return rnd.choice([c for c in chats])

        def write():
            if rnd.random() < 0.2:                # 别的进程写的：不经过 Store
                registry.write_state(pf.home, chats=chats)
            else:
                pf.store.write(chats)

        ops = []

        def op(fn):
            ops.append(fn)
            return fn

        @op
        def busy():
            chats[pick()]["busy"] = rnd.random() < 0.5

        @op
        def answer():
            cid = pick()
            logs.append(cid, row(rnd.choice(["user", "done", "done", "error", "card", "card_ok", "secret", "sched", "feed", "relay", "mention"])))
            return "log"

        @op
        def seen():
            chats[pick()][rnd.choice(["seen_at", "dismissed_at"])] = now + rnd.random() * 1500

        @op
        def archive():
            m = chats[pick()]
            if m.get("archived"):
                m.pop("archived")
            else:
                m["archived"] = True

        @op
        def active():
            chats[pick()]["last_active"] = rnd.choice(times + [None])

        @op
        def title():
            chats[pick()]["title"] = f"改名 {rnd.random():.3f}"

        @op
        def flag():
            m = chats[pick()]
            k = rnd.choice(["bg_task", "helper", "side_of", "staff", "company", "project"])
            if m.get(k):
                m.pop(k)
            else:
                m[k] = {"side_of": g, "helper": "desk", "project": "p1"}.get(k, True)

        @op
        def account():
            m = chats[pick()]
            if "account" in m:
                m.pop("account")
            else:
                m["account"] = rnd.choice(["g1", None])

        @op
        def agent_account():                      # Agent 给了访客 / 收回：它的对话换了账号，对话状态没变
            with agents._locked():
                d = agents._read()
                d[writer]["account"] = None if d[writer].get("account") else "g1"
                agents._write(d)
            return "agent"

        @op
        def limit():
            m = chats[rnd.choice([sub, g, pick()])]
            if m.get("limit"):
                m["limit"] = None
            else:
                m["limit"] = {"at": now + rnd.random() * 1500, "until": now + 3600}

        @op
        def member_said():
            logs.append(sub, row(rnd.choice(["user", "relay"])))   # 成员子对话里直接聊的、群里转去的
            return "log"

        @op
        def mention():
            w = pf.mentions.where
            if w and rnd.random() < 0.75:
                rid = rnd.choice(list(w))
                if rid in pf.mentions.running:
                    pf.mentions.running.discard(rid)            # 做完了：where 里那条留着，下次 crew 才清
                    if rnd.random() < 0.5:
                        w.pop(rid)                              # 两次取之间别处（整体状态）的 crew 已经清掉了
                else:
                    w.pop(rid)
            else:
                rid = f"r{rnd.random():.6f}"
                pf.mentions.running.add(rid)
                w[rid] = (g, writer, sub)
            return "mem"

        @op
        def background():                         # 一轮答完还在跑的后台任务：只在内存里
            cid = pick()
            pf.channel.background(cid, [] if pf.channel.bg_of.get(cid) else [{"id": "t1"}])
            return "mem"

        @op
        def create():
            cid = new_cid(**rnd.choice([{}, {"seen_at": now + 2000}, {"mention_of": g, "agent": writer}]))
            if rnd.random() < 0.3:                # 插在中间：对话状态里的先后变了
                ks = list(chats)
                ks.insert(rnd.randrange(len(ks)), ks.pop())
                chats.update({k: chats.pop(k) for k in ks})

        @op
        def delete():
            cid = pick()
            if cid in (g, sub, sched):
                return
            chats.pop(cid)
            logs.remove(cid)

        @op
        def rewrite():
            cid = pick()
            rows = logs.read(cid)
            logs.replace(cid, rows[:rnd.randint(0, len(rows))])   # 退回
            return "log"

        @op
        def shuffle():
            ks = list(chats)
            rnd.shuffle(ks)
            chats.update({k: chats.pop(k) for k in ks})

        for step in range(220):
            fn = rnd.choice(ops)
            if fn() is None:
                write()
            self.compare(f"{seed} 第 {step} 步 {fn.__name__}")
        self.assertEqual(pf.task_index.rebuilt, built)          # 一路都是增量改的，没重建

    def test_only_touches_changed(self):
        """一千五百个对话：建好以后改一个、追加一条记录，只重算那一个（不再逐个判断）。"""
        chats = {}
        for i in range(1500):
            cid = f"w-{i:04d}"
            chats[cid] = {"agent": self.dev, "title": cid, "last_active": self.stamp(self.now - i)}
            self.logs.append(cid, {"type": "user", "text": "问"})
            self.logs.append(cid, {"type": "answer", "text": "答", "state": "done"})
        self.pf.store.write(chats)
        self.compare("建好")
        calls = []
        real = board.task_judge

        def judge(pf, cid, m):
            calls.append(cid)
            return real(pf, cid, m)
        with mock.patch.object(board, "task_judge", judge):
            self.pf.task_index.pick(None, 20)
            self.assertEqual(calls, [])
            chats["w-0700"]["seen_at"] = time.time() + 10
            self.pf.store.write(chats)
            got = self.pf.task_index.pick(None, 3)
            self.assertEqual(calls, ["w-0700"])
            self.logs.append("w-0005", {"type": "card", "id": "c", "text": "批准", "buttons": [{"text": "好"}]})
            got = self.pf.task_index.pick(None, 3)
            self.assertEqual(calls, ["w-0700", "w-0005"])
        self.assertEqual([r["id"] for r in got["waiting"]], ["w-0005", "w-0000", "w-0001"])
        self.assertEqual((got["waiting_total"], got["ask_total"]), (1500, 1))
        self.compare("改过")

    def test_group_crew(self):
        """群里成员在干活、在等额度，群聊不算新回答；成员做完、别处已经把它清掉，或者成员子对话里直接聊了，群聊照样回来。
        这几样都不写群聊自己的对话状态和记录。"""
        g, w = "w-g", self.writer
        sub = f"m-{g}-{w}"
        t = self.now
        chats = {g: {"agent": self.dev, "title": "群", "members": [w], "last_active": self.stamp(t)},
                 sub: {"agent": w, "mention_of": g, "title": "成员"}}
        self.pf.store.write(chats)
        self.logs.append(g, {"type": "user", "text": "问", "at": t})
        self.logs.append(g, {"type": "answer", "text": "答", "state": "done", "at": t + 1})
        def att():
            p = self.pf.task_index.pick(None, 20)
            return "busy" if g in p["busy"] else next(r["attention"] for r in p["waiting"] if r["id"] == g)
        self.assertEqual(att(), "done")
        self.pf.mentions.running.add("r1")
        self.pf.mentions.where["r1"] = (g, w, sub)
        self.assertEqual(att(), "busy")                             # 成员在干活：群聊算在干活（#1028）
        self.compare("成员在干活")
        self.pf.mentions.running.discard("r1")
        self.pf.mentions.where.pop("r1")                            # 做完了，两次取之间别处的 crew 已经清掉
        self.assertEqual(att(), "done")
        self.compare("成员做完")
        self.logs.append(sub, {"type": "user", "text": "群里转来的", "from_chat": g, "at": t + 2})
        chats[sub]["limit"] = {"at": t + 5, "until": t + 3600}
        self.pf.store.write(chats)
        self.assertEqual(att(), "busy")                             # 成员在等额度：同网页，算在干活，上次的回答不再列成新回答
        self.compare("成员等额度")
        self.logs.append(sub, {"type": "user", "text": "单聊", "at": t + 6})
        self.assertEqual(att(), "done")                             # 成员子对话里直接聊了：不算群里在等它
        self.compare("成员单聊")

    def test_error_rebuilds(self):
        """追的时候出错（读不了记录之类）：这次照样报错，下次从头建，不带着漏算的接着用。"""
        self.pf.store.write({"w-1": {"agent": self.dev, "title": "x", "last_active": self.stamp(self.now)}})
        self.logs.append("w-1", {"type": "answer", "text": "答", "state": "done"})
        ix = self.pf.task_index
        ix.pick(None, 20)
        self.logs.append("w-1", {"type": "card", "id": "c", "text": "批准", "buttons": [{"text": "好"}]})
        with mock.patch.object(board, "task_judge", side_effect=OSError("读不了")):
            with self.assertRaises(OSError):
                ix.pick(None, 20)
        self.assertEqual(ix.pick(None, 20)["ask_total"], 1)
        self.assertEqual(ix.rebuilt, 2)
        self.compare("出错以后")

    def test_logs_without_watch(self):
        """记录不会通知（测试里换掉的渠道）：照样逐个判断，结果不错。"""
        self.pf.store.write({"w-1": {"agent": self.dev, "title": "x", "last_active": self.stamp(self.now)}})
        self.logs.append("w-1", {"type": "answer", "text": "答", "state": "done"})
        del self.logs.watch
        got = board.task_pick(self.pf, None, 20)
        self.assertEqual([r["id"] for r in got["waiting"]], ["w-1"])
        self.assertFalse(self.pf.task_index.ready)


if __name__ == "__main__":
    import unittest
    unittest.main()
