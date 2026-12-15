"""网页主线程耗时（#787）：各类重画的次数和合计、长任务按当时在做什么归类、后台页面不记。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class UIPerfTests(unittest.TestCase):
    def test_spans_and_longtasks(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        i = html.index("const UI = {")
        source = html[i:html.index("try { new PerformanceObserver", i)]
        script = r"""
const assert = require("node:assert/strict");
let now = 0;
const performance = {now: () => now, clearResourceTimings(){}}, document = {hidden: false};
const marks = [], perfMark = (k, n, ms, extra) => marks.push({k, n, ms, ...extra});
const S = {chats: [{busy: true}, {busy: false}, {busy: true}]}, EMBED = false;
uiLong([{startTime: 5, duration: 300}]);       // 页面还没启动完：单独一类
UI.bootAt = 0; UI.sum.clear();
const list = uiTimed("重画对话列表", () => { now += 30; });
const after = uiTimed("整体状态回来后重画", () => { now += 10; list(); now += 40; return 7; });
assert.equal(after(), 7);                       // 0–80：外层 80，里面的列表 30
now = 200; list();                              // 200–230：单独重画一次
uiLong([{startTime: 0, duration: 82}, {startTime: 198, duration: 60, name: "self"}, {startTime: 500, duration: 70},
        {startTime: 700, duration: 400, name: "same-origin-ancestor"}]);   // 外层页面的长任务，嵌着的页面也会收到：不重复记
document.hidden = true; list();                 // 后台页面不记
uiLong([{startTime: 600, duration: 90}]);
document.hidden = false;
assert.throws(uiTimed("出错的", () => { now += 5; throw new Error("x"); }));
assert.equal(UI.depth, 0);
uiFrames([{startTime: 1000, duration: 300, styleAndLayoutStart: 1280, scripts: [{duration: 40, sourceFunctionName: "a"}, {duration: 230, sourceFunctionName: "drawThread", invoker: "x"}]},
          {startTime: 2000, duration: 400, styleAndLayoutStart: 2050, scripts: [{duration: 30, sourceFunctionName: "", invoker: "BUTTON.onclick", sourceCharPosition: 4521}]},
          {startTime: 0, duration: 120, scripts: [{duration: 100, sourceFunctionName: "anonymous"}]},     // 和包了计时的那次重画重叠过半：用它的名字
          {startTime: 3000, duration: 150, scripts: []}, {startTime: 4000, duration: 60, scripts: [{duration: 60, sourceFunctionName: "short"}]}]);
const frames = [...UI.sum.values()].filter(s => s.k === "frame").map(s => [s.n, s.ms]);
assert.deepEqual(frames, [["卡顿帧 · drawThread", 300], ["卡顿帧 · BUTTON.onclick @4521 · 排版为主", 400], ["卡顿帧 · 整体状态回来后重画", 120],
                          ["卡顿帧 · 没有脚本", 150]]);   // 不到 100 毫秒的不记
for (const k of [...UI.sum.keys()]) if (k.startsWith("frame|")) UI.sum.delete(k);
uiFlush();
const got = Object.fromEntries(marks.map(m => [m.k + "|" + m.n, m]));
assert.deepEqual(Object.keys(got).sort(), ["long|长任务 · 其他", "long|长任务 · 整体状态回来后重画", "long|长任务 · 重画对话列表",
                                           "ui|整体状态回来后重画", "ui|重画对话列表"]);
assert.deepEqual([got["ui|重画对话列表"].c, got["ui|重画对话列表"].sum, got["ui|重画对话列表"].ms, got["ui|重画对话列表"].w], [2, 60, 30, 2]);
assert.deepEqual([got["ui|整体状态回来后重画"].c, got["ui|整体状态回来后重画"].sum], [1, 80]);
assert.equal(got["long|长任务 · 其他"].ms, 70);
assert.equal(UI.sum.size, 0);                   // 报过就清掉；合计不到 50 毫秒的（出错的那次）不报
uiFlush();
assert.equal(marks.length, 5);
"""
        subprocess.run(["node", "-e", source + script], check=True, timeout=10)


if __name__ == "__main__":
    unittest.main()
