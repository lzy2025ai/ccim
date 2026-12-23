"""任务面板「等你处理」「正在干活」的分栏（#390）：直接取 web.html 里的判断跑，覆盖在干活时等批准的对话。"""
import json
import os
import re
import shutil
import subprocess
import unittest

HTML = os.path.join(os.path.dirname(__file__), "..", "ccim", "web.html")


def classify(chats):
    with open(HTML, encoding="utf8") as f:
        src = f.read()
    defs = [re.search(p, src, re.S | re.M).group(0) for p in
            (r"^const working = .*?;$", r"^const schedTurn = .*?;$", r"^const showTag = .*?;",
             r"^const bgRun = .*?;", r"^const activeNow = .*?;", r"^const quotaPending = .*?;",
             r"^const busyNow = .*?;", r"^const isOpen = .*?\)\)\)\);$")]
    work = re.search(r"const work = tops\.filter\((.*?)\)\.sort", src).group(1)
    js = "\n".join(defs) + f"""
const work = {work};
console.log(JSON.stringify({json.dumps(chats, ensure_ascii=False)}.map(c => ({{
  wait: !!isOpen(c), work: !!work(c), tag: !!showTag(c)}}))));"""
    return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)


@unittest.skipUnless(shutil.which("node"), "没有 node")
class BoardOpenTests(unittest.TestCase):
    def check(self, chat, wait, work, tag):
        self.assertEqual(classify([chat])[0], {"wait": wait, "work": work, "tag": tag}, chat)

    def test_waiting_for_quota_counts_as_work(self):
        limit = {"until": 20}
        self.check({"limit": limit, "answered": False}, False, True, False)
        self.check({"limited_crew": [{"agent": "b", **limit}], "answered": False}, False, True, False)
        self.check({"limit": limit, "crew": [{"agent": "b"}]}, False, True, False)
        self.check({"limit": limit, "answered": True, "last_by": "b", "attention": "done"}, True, True, True)
        self.check({"limit": limit, "archived": True}, False, False, False)
        self.check({"limit": limit, "sched_turn": True}, False, False, False)

    def test_quota_inline_with_active_crew(self):
        with open(HTML, encoding="utf8") as f:
            src = f.read()
        self.assertNotIn('sec("等待额度刷新"', src)
        js = "\n".join(re.search(r"^const " + key + r" = .*?;", src, re.M).group(0)
                       for key in ("working", "bgRun", "activeNow", "quotaPending"))
        js += src[src.index("function workMember("):src.index("let boardReply = null;")]
        subprocess.run(["node", "-e", js + """
const assert = require('node:assert/strict');
const myIcon = {clock:'🕒'}, ICON = {chev:'>',star:'*'}, imGroupSymbol='group ', REASON = {}, boardReply = null;
const agentOf=id=>({name:id}), iconOf=()=>"", boardHref=c=>"#/"+c.id, esc=s=>s, runFor=()=>null;
const limit = {until:20, text:"额度用完了，07:00 后自动继续"};
const c = {id:"g", title:"群聊", agent:"a", members:["b","d"], limit, answered:false};
const row=boardRow(c,"work");
assert(row.includes('href="#/g"') && row.includes('>a<') && row.includes('等待额度刷新'));
assert(row.includes('07:00 后自动继续') && !row.includes('class="minispin"'));
const mixed=boardRow({...c,crew:[{agent:"b",doing:"运行测试"}],limited_crew:[{...limit,agent:"d"}]},"work");
assert.equal(mixed.match(/<a /g).length,1);
assert(mixed.includes(">群聊</strong>") && mixed.includes("group 3 人"));
assert.equal(mixed.match(/class="work-member/g).length,3);
assert.equal(mixed.match(/class="minispin"/g).length,1);
assert.equal(mixed.match(/🕒/g).length,2);
assert.equal(mixed.match(/等待额度刷新/g).length,2);
assert(mixed.indexOf("运行测试") < mixed.indexOf("等待额度刷新"));
assert(mixed.includes("运行测试") && mixed.includes('>d<'));
const resumed=boardRow({...c,busy:true,doing:"继续测试"},"work");
assert(!resumed.includes("等待额度刷新") && resumed.includes("继续测试"));
const both=boardRow({...c,busy:true,doing:"写代码",crew:[{agent:"b",doing:"测试"}]},"work");
assert.equal(both.match(/class="minispin"/g).length,2);
assert(both.includes("写代码") && both.includes("测试") && !both.includes(">d<"));
"""], check=True)

    def test_ask_while_busy(self):
        self.check({"busy": True, "attention": "ask", "answered": True}, True, False, True)
        self.check({"busy": True, "attention": "ask", "answered": False}, True, False, True)

    def test_ask_while_crew_working(self):
        self.check({"busy": False, "crew": [{"agent": "a"}], "attention": "ask"}, True, False, True)

    def test_sched_turn(self):              # 定时任务发起的那一轮（#447）：两栏都不进，等批准的照常
        self.check({"busy": True, "sched_turn": True, "attention": None}, False, False, False)
        self.check({"sched_turn": True, "attention": "done", "answered": False}, False, False, True)
        self.check({"busy": True, "sched_turn": True, "attention": "ask"}, True, False, True)

    def test_ask_idle(self):
        self.check({"attention": "ask"}, True, False, True)

    def test_ask_archived_leaves_wait(self):
        self.assertFalse(classify([{"busy": True, "attention": "ask", "archived": True}])[0]["wait"])

    def test_plain_working_only_in_work(self):
        self.check({"busy": True, "attention": None, "answered": True, "brief": "x"}, False, True, False)
        self.check({"crew": [{"agent": "a"}], "attention": None, "answered": True}, False, True, False)

    def test_other_attention_unchanged(self):
        self.check({"attention": "err", "answered": False}, True, False, True)
        self.check({"attention": "done", "answered": True}, True, False, True)
        self.check({"attention": "done", "answered": False}, False, False, True)
        self.check({"busy": True, "attention": "err"}, False, False, False)

    def test_seen_answer_stays(self):
        self.check({"attention": None, "answered": True}, True, False, False)

    def test_old_machine_without_answered(self):
        self.check({"attention": None, "brief": "做完了"}, True, False, False)
        self.check({"attention": None, "brief": "做完了", "schedule": "s"}, False, False, False)


if __name__ == "__main__":
    unittest.main()
