"""老的项目拿掉以后（#935）：留在磁盘上的数据不出错、不冒出来，群聊里同目录成员照样各用一份副本。
不跑真实对话，不读真实登记表。"""
import asyncio
import http.client
import json
import os
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from ccim import agents, board, groups, mentions, registry, schedules, share


class ProjectsGoneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = self.home = os.path.realpath(self.tmp.name)
        for p in (patch.object(registry, "HOME", os.path.join(home, ".ccim")),
                  patch.object(registry, "REG", os.path.join(home, ".ccim", "registry.json")),
                  patch.dict(os.environ, {"HOME": home})):
            p.start()
            self.addCleanup(p.stop)
        from ccim import platform
        from ccim.peers import Peers
        self.platform = platform
        h = os.path.join(home, ".ccim", "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18991}
        pf = self.pf = platform.Platform(h, entry)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        pf.channel.events.tag = lambda ev: share.tag(pf, ev)
        pf.loop = asyncio.new_event_loop()
        threading.Thread(target=pf.loop.run_forever, daemon=True).start()
        self.addCleanup(pf.loop.call_soon_threadsafe, pf.loop.stop)
        pf.peers = Peers(pf)
        pf.external_chats = lambda *a, **k: []
        self.a = agents.create(name="甲")["id"]
        self.b = agents.create(name="乙")["id"]

    # ----- 老数据 -----

    def old_project(self, members):
        """磁盘上留着的一个老项目：state 里的 projects、它的消息流、成员在项目里的对话。"""
        pf = self.pf
        registry.write_state(pf.home, projects={"p1": {"name": "官网改版", "dir": None, "members": members,
                                                       "created": registry.now(), "last_active": registry.now()}})
        chats = pf.chats()
        for m in members:
            chats[f"p-p1-{m}"] = {"type": "p2p", "agent": m, "project": "p1", "title": "官网改版",
                                  "created": registry.now(), "last_active": registry.now()}
        pf.store.write(chats)
        logs = pf.channel.logs
        logs.append("project-p1", {"type": "task", "id": "t1", "text": "改首页", "to": members})
        for m in members:
            logs.append("project-p1", {"type": "reply", "id": f"t1:{m}", "task": "t1", "agent": m, "chat": f"p-p1-{m}",
                                       "state": "queued"})
            logs.append("project-p1", {"type": "reply", "id": f"t1:{m}", "state": "done", "text": f"{m} 改好了"})

    def project_schedule(self):
        s = {"name": "周报", "prompt": "写周报", "target": {"kind": "project", "id": "p1", "agents": [self.a]},
             "freq": "daily", "time": "09:00", "days": [], "dom": 1, "date": None, "deliver": [], "session": "new",
             "quiet": True, "every": 60, "on": True, "next_run": None}
        registry.write_state(self.pf.home, schedules={"s1": s})
        return dict(s, id="s1")

    def test_old_project_chats_stay_hidden(self):
        self.old_project([self.a, self.b])
        pf = self.pf
        for cid in (f"p-p1-{self.a}", f"p-p1-{self.b}"):
            self.assertFalse(board.top_level(pf.chats()[cid], cid))
            self.assertIsNone(board.board_kind(pf.channel.logs, cid, pf.chats()[cid]))
        rows, _ = pf.chat_head(None)
        self.assertFalse([c["id"] for c in rows if c["id"].startswith("p-")])
        self.assertEqual(pf.chat_view(f"p-p1-{self.a}")["source"], "项目「官网改版」")   # 还能点开，标着来源
        self.assertNotIn("projects", self.platform.state(pf))

    def test_migration_reads_raw_data(self):
        self.old_project([self.a, self.b])
        self.project_schedule()
        done = groups.migrate_projects(self.pf)
        gid = done["p1"]
        g = self.pf.chats()[gid]
        self.assertEqual((g["agent"], g["members"], g["title"], g["from_project"]), (self.a, [self.b], "官网改版", "p1"))
        rows = self.pf.channel.logs.read(gid)
        self.assertEqual([r["type"] for r in rows], ["user", "mention", "mention"])
        self.assertEqual(sorted((r["agent"], r["state"], r["text"]) for r in rows[1:]),
                         sorted((m, "done", f"{m} 改好了") for m in (self.a, self.b)))
        self.assertEqual(self.pf.schedules.all()["s1"]["target"], {"kind": "group", "id": gid, "agents": []})
        self.assertEqual(groups.migrate_projects(self.pf), done)          # 只做一次
        self.assertIn("p1", registry.read_state(self.pf.home)["projects"])   # 老数据原样留着

    # ----- 还指向项目的定时任务 -----

    def test_schedule_to_project_reports_gone(self):
        pf, s = self.pf, self.project_schedule()
        fields = {k: s[k] for k in ("name", "prompt", "target", "freq", "time", "quiet")}
        with self.assertRaises(schedules.Problem) as e:
            pf.call(pf.schedules.save, "s1", fields)
        self.assertEqual(str(e.exception), schedules.PROJECT_GONE)
        with self.assertRaises(schedules.Problem):
            pf.run(pf.schedules.try_once(fields))
        self.assertEqual([r["id"] for r in pf.call(pf.schedules.summary)], ["s1"])      # 列出来不出错
        self.assertEqual(pf.call(pf.schedules.detail, "s1")["target"]["kind"], "project")
        with self.assertLogs("ccim.schedules", level="ERROR"):
            pf.run(pf.schedules._run("s1", "s1:r1", s))                                 # 到点运行：记成出错，不抛
        run = [r for r in pf.channel.logs.read("schedule-s1") if r.get("type") == "run"][-1]
        self.assertEqual((run["state"], run["text"]), ("error", schedules.PROJECT_GONE))
        self.assertEqual(pf.call(pf.schedules.feed, ["s1"])["posts"], [])

    # ----- 还没升级的电脑派来的项目任务 -----

    def test_peer_project_task_is_refused(self):
        pf = self.pf
        with self.assertRaises(self.platform.Problem):
            pf.run(pf.peer_task(f"p-p1-{self.a}", self.a, "改首页", "官网改版"))
        self.assertNotIn(f"p-p1-{self.a}", pf.chats())
        server = pf.serve()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        body = {"chat": f"p-p1-{self.a}", "agent": self.a, "prompt": "改首页", "title": "官网改版", "project": "p1"}
        c.request("POST", "/api/peer/task", body=json.dumps(body).encode(),
                  headers={"X-CCIM": "1", "Host": f"127.0.0.1:{port}", "Content-Type": "application/json"})
        r = c.getresponse()
        status, out = r.status, json.loads(r.read() or b"{}")
        c.close()
        self.assertEqual(status, 400, out)
        self.assertIn("群聊", out["error"])
        self.assertNotIn(f"p-p1-{self.a}", pf.chats())

    # ----- 群聊里同目录的成员各用一份副本 -----

    def repo(self):
        d = os.path.join(self.home, "repo")
        os.makedirs(d)
        git = lambda *a: subprocess.check_output(["git", "-C", d, *a], text=True).strip()
        git("init", "-q")
        with open(os.path.join(d, "a.txt"), "w") as f:
            f.write("原文")
        git("add", "a.txt")
        git("-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-qm", "initial")
        return d, git

    def test_members_get_their_own_copies(self):
        d, git = self.repo()
        pf = self.pf
        cid = pf.call(pf.new_chat, agent=self.a, title="一起改")
        got = pf.run(pf.mentions.workspaces(cid, [self.a, self.b], d))
        self.assertEqual(sorted(got), sorted([self.a, self.b]))
        trees = {a: data for a, (_, data) in got.items()}
        self.assertEqual(len({t["worktree"] for t in trees.values()} | {d}), 3)
        for a, t in trees.items():
            tid = os.path.basename(t["worktree"])[:-len(a) - 1]
            self.assertTrue(tid.startswith("task-"))
            self.assertEqual(t["worktree"], os.path.join(registry.HOME, "worktrees", "mentions", f"{tid}-{a}"))
            self.assertEqual(t["work_branch"], f"ccim/{tid}-{a}")
            self.assertEqual((t["cwd"], t["work_root"]), (t["worktree"], d))
            self.assertEqual(git("-C", t["worktree"], "rev-parse", "HEAD"), git("rev-parse", "HEAD"))
            self.assertEqual(git("-C", t["worktree"], "rev-parse", "--abbrev-ref", "HEAD"), t["work_branch"])
        sub = os.path.join(d, "docs")                 # 仓库里的子目录：在副本里对应的子目录干活
        os.makedirs(sub)
        one = pf.run(pf.mentions.workspaces(cid, [self.a, self.b], sub))
        for _, data in one.values():
            self.assertEqual(data["cwd"], os.path.join(data["worktree"], "docs"))

    def test_failed_copy_leaves_nothing_behind(self):
        d, git = self.repo()
        pf = self.pf
        cid = pf.call(pf.new_chat, agent=self.a, title="一起改")
        real, made = mentions._worktree, []

        def second_fails(root, tid, aid, start="HEAD"):
            if made:
                raise self.platform.Problem("没能给它开一份副本：磁盘满了")
            made.append(real(root, tid, aid, start))
            return made[0]

        with patch.object(mentions, "_worktree", second_fails):
            with self.assertRaises(self.platform.Problem):
                pf.run(pf.mentions.workspaces(cid, [self.a, self.b], d))
        wt, branch, _ = made[0]
        self.assertFalse(os.path.exists(wt))
        self.assertEqual(git("branch", "--list", branch), "")
        self.assertEqual(git("worktree", "list", "--porcelain").count("worktree "), 1)   # 只剩仓库自己
        with self.assertRaises(self.platform.Problem):     # 不是 git 仓库的目录开不了副本
            mentions._worktree(self.home, "task-x", self.a)


if __name__ == "__main__":
    unittest.main()
