"""动态显示所有电脑的结果（#1146）：在 Node 里跑网页里合并、记已读、补发的逻辑。"""
from pathlib import Path
import shutil
import subprocess
import unittest


def piece(html, start, end):
    i = html.index(start)
    return html[i:html.index(end, i)]


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class FeedMachinesUITests(unittest.TestCase):
    def test_merge_and_seen(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        code = piece(html, "const FEED_BY = {}", "function feedPut(") + piece(html, "// 记成看过（#1146）", "function feedToTop(") \
            + piece(html, "function feedFailKey(", "function feedTab(") + piece(html, "function feedFailSeen(", "// 记成看过（#1146）")
        script = r"""
const assert = require("node:assert/strict");
const store = {};
const localStorage = {getItem: k => k in store ? store[k] : null, setItem: (k, v) => { store[k] = String(v); }, removeItem: k => { delete store[k]; }};
let S = {me: "A", machines: [{id: "A"}, {id: "B"}, {id: "C", online: false}], schedules: []};
const multi = () => S.machines.length > 1;
const machineOf = id => S.machines.find(m => m.id === id);
const chatMachines = () => S.machines.filter(m => m.online !== false);
let FEED = null; const drawFeed = () => {};
let drawn = 0, loads = 0;
const drawAttention = () => { drawn++; }, renderList = () => {}, loadState = () => { loads++; };
const sent = [];
let down = new Set();
const api0 = async (path, body, m) => { if (down.has(m)) throw new Error("离线"); sent.push([m, path, body.items]); return {}; };
""" + code + r"""
(async () => {
  const T = Math.floor(Date.now() / 1000) - 3600;
  // 只问有定时任务的电脑，本机总要问
  S.schedules = [{id: "b1", machine: "B"}];
  assert.deepEqual(feedMachines(), ["A", "B"]);
  S.schedules = [];
  assert.deepEqual(feedMachines(), ["A"]);

  // 几台电脑的动态合在一起，按时间排，各自标上电脑
  FEED_BY.A = feedTag({posts: [{rid: "a1", at: 10}, {rid: "a2", at: 30}], failing: [{id: "a", at: 5}]}, "A");
  FEED_BY.B = feedTag({posts: [{rid: "b1", at: 20}], failing: [{id: "b", at: 50}]}, "B");
  const [posts, failing] = feedMerged();
  assert.deepEqual(posts.map(p => p.rid + "@" + p.machine), ["a2@A", "b1@B", "a1@A"]);
  assert.deepEqual(failing.map(f => f.id), ["b", "a"]);

  // 记成看过：角标马上扣掉；之后又跑出的新结果不扣
  S.schedules = [{id: "b1", machine: "B", unseen: 2, unseen_at: T + 20}, {id: "c1", machine: "C", unseen: 1, unseen_at: T + 40}, {id: "c2", machine: "C", unseen: 1, unseen_at: T + 90}];
  feedMarkSeen([{id: "b1", at: T + 20, machine: "B"}, {id: "c1", at: T + 40, machine: "C"}, {id: "c2", at: T + 60, machine: "C"}]);
  assert.deepEqual(S.schedules.map(x => x.unseen), [0, 0, 1]);
  await new Promise(r => setTimeout(r, 0));
  // 在线的 B 发出去了、从本机记录里删掉；离线的 C 留着
  assert.deepEqual(sent, [["B", "/api/schedule/seen_upto", [{id: "b1", at: T + 20}]]]);
  assert.deepEqual(Object.keys(seenQ()).sort(), ["C|c1", "C|c2"]);
  assert.equal(loads, 1);

  // 重新取整体状态，C 的还是旧的：照样扣掉
  S.schedules = [{id: "c1", machine: "C", unseen: 1, unseen_at: T + 40}];
  seenQApply();
  assert.equal(S.schedules[0].unseen, 0);

  // C 连上了：补发，记录清空
  S.machines[2].online = true;
  await seenQFlush();
  assert.deepEqual(sent.slice(-1), [["C", "/api/schedule/seen_upto", [{id: "c1", at: T + 40}, {id: "c2", at: T + 60}]]]);
  assert.deepEqual(seenQ(), {});
  assert.equal(store[SEENQ], undefined);

  // 发不出去（请求失败）的留着下次再发
  down = new Set(["B"]);
  feedMarkSeen([{id: "b9", at: T + 70, machine: "B"}]);
  await new Promise(r => setTimeout(r, 0));
  assert.deepEqual(Object.keys(seenQ()), ["B|b9"]);
  // 电脑被拿掉了：记录丢掉
  S.machines = S.machines.filter(m => m.id !== "B");
  await seenQFlush();
  assert.deepEqual(seenQ(), {});

  // 关掉「上次没跑成」（#689）：告诉任务所在的电脑；别的电脑的还没取到时，之前关掉的记录不丢
  down = new Set(); sent.length = 0;
  store["ccim.feedFailHidden"] = JSON.stringify(["c@7"]);
  FEED = {failing: [{id: "a", at: 5, machine: "A"}]};
  feedFailHide("a@5");
  assert.deepEqual(feedFailHidden(), ["c@7", "a@5"]);
  assert.deepEqual(feedFailing(), []);
  assert.deepEqual(sent[0], ["A", "/api/schedule/seen_upto", [{id: "a", at: 5, fail: true}]]);
  console.log("ok");
})().catch(e => { console.error(e); process.exit(1); });
"""
        r = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ok", r.stdout)


if __name__ == "__main__":
    unittest.main()
