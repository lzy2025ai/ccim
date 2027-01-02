"""网页上升级发布版（#37、#1170）：先下载好，等网页平台手头的对话做完、停掉之后才换上；起不来装回原来的。"""
import os, unittest
from unittest.mock import patch

from ccim import daemon, drain, registry, runtime, upgrade
from tests.test_appconn import TmpHome


class RunTests(TmpHome):
    def setUp(self):
        super().setUp()
        self.did, self.up, self.broken, self.old_up = [], True, None, True
        entries = {"/plat": {"kind": "platform"}, "/bot": {}}

        def finish(path, d):              # 请它停、启动器换代码再起来
            self.did.append("停" + path)
            ok, err = self.up or self.old_up and d.get("now"), None
            for x in d["plan"]:
                self.did.append(" ".join(x["cmd"][1:4]))
                self.now = self.now if self.broken else "new1234"
                ok, err = ok and not self.broken, self.broken
            self.did.append("起" + path)
            res = {"ok": bool(ok), "online": True, "back": False, "msg": err or "说明"}
            drain.finish(path, d, **res)
            drain._drop(drain._f(path, drain.DOING))
            return res

        def install(uv, what, env):
            self.did.append("换上 " + what)
            self.now = "old1234" if what.endswith("old1234") else "new1234"
        self.now = "old1234"
        for p in (patch.object(registry, "all_projects", lambda: entries), patch.object(registry, "get", lambda p: entries.get(p)),
                  patch.object(daemon, "running", lambda p: (os.getpid(), "bg")), 
                  patch.object(upgrade, "info", lambda: {"kind": "release", "commit": "old1234", "url": "git+https://x/ccim", "version": "1"}),
                  patch.object(upgrade, "_uv", lambda: "uv"), patch.object(upgrade, "_fetch", lambda *a: self.did.append("下载") or "new1234"),
                  patch.object(upgrade, "_install", install), patch.object(runtime, "_finish", finish), patch.object(runtime, "_plan", lambda p, a: {"plan": runtime._steps(a["steps"])}), patch.object(upgrade, "_new_commit", lambda py: self.now), patch.object(drain.time, "sleep", lambda s: None),
                  patch.object(runtime, "schedule_restart", lambda p, **k: self.did.append("排上" + p))):
            p.start()
            self.addCleanup(p.stop)
        registry.write_state("/plat", chats={})
        upgrade._save_job(state="running", at=1)

    def test_swap_after_stop(self):
        upgrade.run()
        self.assertEqual(self.did, ["下载", "停/plat", "tool upgrade ccim", "起/plat", "排上/bot"])     # 别的机器人各自等，不挡着
        self.assertEqual((upgrade.job()["state"], upgrade.job()["to"]), ("done", "new1234"))

    def test_install_failed(self):
        """没换成：平台照样用原来的版本起来，如实说失败。"""
        self.broken = "网络断了"
        upgrade.run()
        self.assertEqual(self.did[-1], "起/plat")
        self.assertEqual((upgrade.job()["state"], upgrade.job()["error"]), ("failed", "网络断了"))

    def test_new_version_broken(self):
        self.up = False
        upgrade.run()
        self.assertEqual(self.did, ["下载", "停/plat", "tool upgrade ccim", "起/plat", "换上 git+https://x/ccim@old1234", "停/plat", "起/plat"])
        self.assertEqual(upgrade.job()["state"], "rolled_back")

    def test_cannot_put_back(self):
        """装回原来的版本之后也没起来：说没成功，不说已装回。"""
        self.up = self.old_up = False
        upgrade.run()
        self.assertEqual(upgrade.job()["state"], "failed")
        self.assertIn("也没成功", upgrade.job()["error"])

    def test_no_old_package(self):
        """从总控装的、本机没留原来的安装包：照实说没能装回，不再起一次、不说已装回。"""
        self.up = False
        with patch.object(upgrade, "info", lambda: {"kind": "release", "commit": "old1234", "url": upgrade.HUB, "version": "1"}), \
                patch.object(upgrade, "_index_env", lambda: {}), patch.object(upgrade, "_download", lambda: "new.whl"):
            upgrade.run()
        self.assertEqual(self.did, ["下载", "停/plat", "-c \"$@\" --no-build || \"$@\" sh", "起/plat"])
        self.assertEqual(upgrade.job()["state"], "failed")
        self.assertIn("没有原来版本的安装包", upgrade.job()["error"])

    def test_force_while_waiting(self):
        """在等手头的对话做完时又点了（立即重启）：改成不等，不再起一次升级。"""
        drain.ask("/plat", steps={"upgrade": True})
        upgrade._save_job(state="running", at=upgrade.time.time(), waiting=2)
        with patch.object(upgrade.subprocess, "Popen", lambda *a, **k: self.fail("不该再起")):
            upgrade.start(force=True)
            self.assertTrue(drain.load("/plat")["now"])
            with self.assertRaises(ValueError):
                upgrade.start()
        self.assertNotIn("what", upgrade.status(lazy=True).get("job") or {})


if __name__ == "__main__":
    unittest.main()
