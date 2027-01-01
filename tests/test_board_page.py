"""任务面板「等你处理」分页（#1112）：/api/board 带排法时只给第一屏的整行，另给全部在等你的对话的轻量版；
按编号取整行。和不分页的（旧网页要的全部整行）逐条对：哪些对话、先后、分组条数、每一页的内容都一样。平台是真的（临时主目录），不跑对话。"""
import json
import shutil
import subprocess
import time
import unittest

from ccim import board, registry, share
from tests.contract_env import PlatformCase
from tests.test_board_page_ui import judge_js


class BoardPageTests(PlatformCase):
    def setUp(self):
        super().setUp()
        self.dev, self.writer = self.agent("开发"), self.agent("写作")
        self.logs = self.pf.channel.logs
        now = self.now = time.time()
        stamp = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))
        chats = {}
        for i in range(160):
            cid = f"w-{i:03d}"
            t = now - i * 97
            # 最后活跃、开对话的时间有重复的（排序里相同的保持原来的先后），两种排法的先后不一样
            m = {"agent": [self.dev, self.writer, None, self.dev][i % 4], "title": f"对话 {i}",
                 "last_active": stamp(t - (i % 5) * 60), "created": stamp(now - ((i * 37) % 160) * 300)}
            if m["agent"] is None:
                m["temp"] = {"base": "claude"}
            if i % 11 == 0:
                m["archived"] = True
            if i % 13 == 0:
                m["busy"] = True
            if i % 3 == 0:
                m["seen_at"] = now + 100                   # 看过：最近回答的排法里不算红点
            if i == 7:
                m["space_chat"] = True                     # 个人空间的聊天：网页不列，照样给
            if i == 9:
                m["account"] = "g1"
            chats[cid] = m
            self.logs.append(cid, {"type": "user", "text": f"问 {i}", "at": t - 5})
            if i % 9 == 4:
                continue                                   # 没回答过：不算
            if i % 17 == 5:
                self.logs.append(cid, {"type": "card", "id": "c1", "text": "批准", "buttons": [{"text": "好", "value": "y"}], "at": t})
            else:
                self.logs.append(cid, {"type": "answer", "text": "答", "state": "error" if i % 19 == 2 else "done", "at": t})
        g, sub = "w-group", f"m-w-group-{self.writer}"
        chats[g] = {"agent": self.dev, "title": "群", "members": [self.writer], "last_active": stamp(now), "created": stamp(now)}
        chats[sub] = {"agent": self.writer, "mention_of": g, "title": "成员"}
        self.logs.append(g, {"type": "user", "text": "问", "at": now - 3})
        self.logs.append(g, {"type": "answer", "text": "答", "state": "done", "at": now - 2})
        self.pf.store.write(chats)
        self.pf.mentions.running.add("r1")                 # 群里成员在干活：网页算它在干活，总给整行
        self.pf.mentions.where["r1"] = (g, self.writer, sub)
        self.pf.channel.bg_of["w-010"] = [{"id": "b1", "desc": "跑测试"}]   # 后台任务在跑：同上
        self.addCleanup(lambda: (self.pf.mentions.running.discard("r1"), self.pf.mentions.where.pop("r1", None)))

    def board(self, query=""):
        self.pf.shared.changed()
        st, r = self.api("GET", "/api/board" + query)
        self.assertEqual(st, 200, r)
        return r

    def rows(self, ids):
        st, r = self.api("GET", "/api/board/open?ids=" + ",".join(ids))
        self.assertEqual(st, 200, r)
        return r["rows"]

    def test_lite_matches_full_rows(self):
        """轻量版：对话和先后同不分页的全部整行；每个字段和整行里的一样；只有轻量版的没有要整行判断的情况。"""
        full = self.board()["open"]
        self.assertNotIn("open_lite", self.board())
        by = {r["id"]: r for r in full}
        self.assertGreater(len(full), 60)
        for order in board.WAIT_ORDERS:
            for view in board.WAIT_VIEWS:
                r = self.board(f"?wait={order}&view={view}")
                self.assertEqual([x["id"] for x in r["open_lite"]], [x["id"] for x in full])
                self.assertLess(len(r["open"]), len(full) / 2)
                whole = {x["id"] for x in r["open"]}
                for row in r["open"]:
                    self.assertEqual(row, by[row["id"]])
                for x in r["open_lite"]:
                    f = by[x["id"]]
                    self.assertEqual({k: f.get(k) for k in x}, x, x["id"])
                    self.assertEqual(bool(f.get("space_chat")), bool(x.get("space_chat")))
                    if x["id"] not in whole:
                        self.assertTrue(f["answered"])
                        self.assertNotIn(f["attention"], ("ask", "err"))
                        self.assertFalse(f["crew"] or f["bg"] or f["limit"] or f.get("limited_crew") or f["sched_turn"] or f["busy"])
                for cid in ("w-group", "w-010") + tuple(x["id"] for x in full if x["attention"] in ("ask", "err")):
                    self.assertIn(cid, whole)
        self.assertIn("w-group", by)
        self.assertNotIn("w-009", by)                      # 访客的不给主人

    def test_pages_cover_full_list(self):
        """网页的分法：拿轻量版排好、一页页按编号取整行，接起来和全部整行排好的一模一样（两种排法）；每组、等批准、出错、没有 Agent 的条数也一样；
        第一屏要画的整行 /api/board 都给了。"""
        if not shutil.which("node"):
            self.skipTest("需要 Node.js")
        full = self.board()["open"]
        for order in board.WAIT_ORDERS:
            for view in board.WAIT_VIEWS:
                r = self.board(f"?wait={order}&view={view}")
                lite = [dict(x, answered=True) for x in r["open_lite"]]
                whole = {x["id"]: x for x in r["open"]}
                mixed = [whole.get(x["id"]) or x for x in lite]
                proc = subprocess.run(["node", "-"], input=judge_js() + r"""
const agentOf = id => id ? {name: id} : null;
let waitOrder = %s, waitView = %s, BSEL = null, boardReply = null; const BGRP = {open: new Map(), fold: new Set()};
const full = %s, mixed = %s;
const wait = cs => boardWait(cs.filter(c => onBoard(c) && !c.archived));
const shape = cs => waitItems(wait(cs)).map(g => g.c ? [g.c.id] : [g.k, g.list.length]);
const counts = cs => { const w = wait(cs), n = {}; for (const c of w) { const k = c.attention === "ask" || c.attention === "err" ? c.attention : c.agent || ""; n[k] = (n[k] || 0) + 1; } return n; };
console.log(JSON.stringify({full: wait(full).map(c => c.id), lite: wait(mixed).map(c => c.id), shapeFull: shape(full), shapeLite: shape(mixed),
  countFull: counts(full), countLite: counts(mixed), first: waitItems(wait(mixed)).slice(0, WAIT_PAGE).flatMap(itemRows).map(c => c.id)}));
""" % (json.dumps(order), json.dumps(view), json.dumps(full), json.dumps(mixed)), text=True, capture_output=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                out = json.loads(proc.stdout)
                self.assertEqual(out["lite"], out["full"], (order, view))
                self.assertEqual(out["shapeLite"], out["shapeFull"], (order, view))
                self.assertEqual(out["countLite"], out["countFull"], (order, view))
                self.assertGreater(len(out["full"]), board.WAIT_PAGE * 2)
                self.assertTrue(set(out["first"]) <= set(whole), (order, view, set(out["first"]) - set(whole)))
                if view == "flat":
                    self.assertEqual(len(out["first"]), board.WAIT_PAGE)
                # 一页页取：offset 0、30、60…，接起来 == 全部整行按同样排好
                byid = {x["id"]: x for x in full}
                got = []
                for at in range(0, len(out["lite"]), board.WAIT_PAGE):
                    page = out["lite"][at:at + board.WAIT_PAGE]
                    rows = self.rows(page)
                    self.assertEqual([x["id"] for x in rows], page)
                    got += rows
                self.assertEqual(got, [byid[cid] for cid in out["full"]])
            self.assertNotEqual(out["full"][:20], [])

    def test_rows_by_id(self):
        """按编号取：已经标完成的也给（网页拿新的这行重新判断），没有的、访客的、重复的不多给。"""
        chats = self.pf.chats()
        chats["w-001"]["archived"] = True
        self.pf.store.write(chats)
        rows = self.rows(["w-001", "w-001", "nope", "w-009", "w-002"])
        self.assertEqual([r["id"] for r in rows], ["w-001", "w-002"])
        self.assertTrue(rows[0]["archived"])
        self.assertEqual(self.rows([]), [])
        self.assertNotIn("w-001", [x["id"] for x in self.board("?wait=new")["open_lite"]])

    def test_guest_sees_only_own(self):
        keep = lambda cid: share.owner_map(self.pf).get(cid) == "g1"
        with registry.snapshot():
            self.assertEqual([r["id"] for r in board.open_by_ids(self.pf, ["w-009", "w-002"], keep)], ["w-009"])
            page = board.open_page(self.pf, self.pf.chats(), keep, None, "new", "agent")
        self.assertEqual([x["id"] for x in page["open_lite"]], ["w-009"])
        self.assertEqual([x["id"] for x in page["open"]], ["w-009"])

    def test_builds_only_first_screen(self):
        """整行只给第一屏的和总给整行的生成（以前每个在等你的对话都生成一遍）。"""
        real, calls = self.pf.chat_view, []

        def view(cid, **kw):
            calls.append(cid)
            return real(cid, **kw)
        self.pf.chat_view = view
        try:
            total = len(self.board()["open"])
            self.assertEqual(len(calls), total)
            for q in ("?wait=new&view=flat", "?wait=old&view=agent"):
                calls.clear()
                r = self.board(q)
                self.assertEqual(len(calls), len(r["open"]))
                self.assertLessEqual(len(calls), board.WAIT_PAGE + 12)
                self.assertEqual(len(r["open_lite"]), total)
        finally:
            self.pf.chat_view = real

    def test_bad_params_fall_back(self):
        """排法不认识的当旧网页（全部整行）；显示法不认识的按 Agent 分组。"""
        self.assertNotIn("open_lite", self.board("?wait=bogus"))
        self.assertIn("open_lite", self.board("?wait=old&view=bogus"))


if __name__ == "__main__":
    unittest.main()
