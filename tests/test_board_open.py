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
    js = "\n".join(defs) + f"""
const work = busyNow;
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

    def test_quota_uses_regular_task_row(self):
        with open(HTML, encoding="utf8") as f:
            src = f.read()
        js = "\n".join(re.search(r"^const " + key + r" = .*?;", src, re.M).group(0)
                       for key in ("working", "bgRun", "activeNow", "crewIds"))
        js += src[src.index("function quotaBack("):src.index("let boardReply = null;")]
        subprocess.run(["node", "-e", js + """
const assert = require('node:assert/strict');
const REASON = {}, boardReply = null, BSEL = null;
const agentOf=id=>({name:id}), iconOf=()=>"", boardHref=c=>"#/"+c.id, esc=s=>s, runFor=()=>null, shipOf=()=>null;
const at = new Date(); at.setDate(at.getDate()+1); at.setHours(7,0,0,0);
const limit = {until:at/1000, text:"额度用完了，明天 07:00 后自动继续"};
const c = {id:"g", title:"群聊", ask:"好的，按这版改吧", agent:"a", members:["b","d"], limit, answered:false};
const row=boardRow(c,"work");
assert(row.includes('href="#/g"') && row.includes('>群聊<') && row.includes('>a<'));
assert(row.includes("额度用完，等刷新") && row.includes("<small>明天</small><b>07:00</b><small>继续</small>"));
assert(/class="brow [^"]*quota/.test(row) && !row.includes("在干活"));
assert(boardRow({...c,limit:{until:20}},"work").includes("即将继续"));
assert(boardRow({...c,limit:null,limited_crew:[{agent:"d",...limit}]},"work").includes('>d<'));
const crew=[{agent:"b",doing:"运行测试"}];
const mixed=boardRow({...c,crew,limited_crew:[{agent:"d",...limit}]},"work");
assert(mixed.includes("运行测试") && mixed.includes(">b<") && mixed.includes("2 人等额度刷新"));
assert(!/class="brow [^"]*quota/.test(mixed) && !mixed.includes("07:00"));
assert(!boardRow({...c,crew,limit:null},"work").includes("额度"));
const resumed=boardRow({...c,busy:true,doing:"继续测试"},"work");
assert(resumed.includes('class="bring"') && resumed.includes("继续测试") && !resumed.includes("额度"));
for (const html of [row, mixed, resumed]) {
  assert(html.includes(">群聊<") && !html.includes(c.ask));
}
const solo = {...c, members:[], limit:null, busy:true, title:"整理文档", ask:"继续"};
assert.equal(boardRow(solo,"work"),boardRow({...solo,ask:"换了一条消息"},"work"));
assert(boardRow(solo,"work").includes(">整理文档<"));
assert(boardRow({...solo,title:""},"work").includes(">继续<"));
const tagged = boardRow({...solo,issue:{n:1,title:"修正目录",more:2}},"work");   // 标题写对话名，需求是旁边的小标签（#1205）
assert(tagged.includes(">整理文档<") && tagged.includes('title="#1 修正目录">#1<i> 等 3 个</i><'), tagged);
"""], check=True)

    def test_temp_chat_at_agent_row(self):   # 临时对话里 @ 来回答的 Agent（#991）：气泡图标，第二行名字前面小头像
        with open(HTML, encoding="utf8") as f:
            src = f.read()
        js = "\n".join(re.search(r"^const " + key + r" = .*?;", src, re.M).group(0)
                       for key in ("working", "bgRun", "activeNow", "crewIds"))
        js += src[src.index("function quotaBack("):src.index("let boardReply = null;")]
        subprocess.run(["node", "-e", js + """
const assert = require('node:assert/strict');
const REASON = {}, boardReply = null, BSEL = null; let waitView = "flat";
const agentOf=id=>id?{name:id}:null, iconOf=(c,a)=>a?"[seal]":"[chat]", chatIcon=()=>"[chat]", seal=a=>"[seal:"+a.name+"]";
const boardHref=c=>"#/"+c.id, esc=s=>s, runFor=()=>null, openAge=()=>"", when=()=>"", q=JSON.stringify, ICON={}, opcM=()=>null, shipOf=()=>null;
const temp = {id:"t", title:"t", last_by:"ccim", brief:"做完了", answered:true};
const w = boardRow(temp, "wait");
assert(w.includes("[chat]") && w.includes(">t</span>") && w.includes('class="bat">[seal:ccim]</span>ccim</span>做完了'), w);
const work = boardRow({...temp, crew:[{agent:"ccim", doing:"读文件"}]}, "work");
assert(work.includes("[chat]") && work.includes('class="bat">[seal:ccim]</span>ccim<') && work.includes("读文件"), work);
const own = boardRow({...temp, agent:"ccim"}, "wait");   // 直接跟 Agent 的对话：还是它的头像和名字
assert(own.includes("[seal]") && !own.includes("bat") && !own.includes('class="bat"'), own);
assert(!boardRow({...temp, last_by:null}, "wait").includes("bat"));   // 没 @ 别人的临时对话照旧
// 第一行对话标题、第二行 Agent 名和摘要（#1176）；有需求的旁边带小标签，「待上线」里的写需求标题（#1205）；收在 Agent 分组里的第二行只有摘要
const c = {...temp, agent:"ccim", title:"修标题", ask:"上线吧"}, one = boardRow(c, "wait"), kid = boardRow(c, "wait", true);
assert(one.includes('title="修标题">修标题<') && one.includes(">ccim</span>做完了") && !one.includes("上线吧"), one);
assert(kid.includes('title="修标题">修标题<') && kid.includes('class="bprog">做完了') && !kid.includes("bagent"), kid);
const iss = boardRow({...c, issue:{n:1, title:"修正目录"}}, "wait"), byIss = boardRow({...c, byIssue:true, issue:{n:1, title:"修正目录"}}, "wait");
assert(iss.includes(">修标题<") && iss.includes('title="#1 修正目录">#1<'), iss);
assert(byIss.includes(">#1 修正目录<") && !byIss.includes("reason iss"), byIss);
assert(boardRow({...c, brief:null}, "wait").includes('class="bagent solo">ccim<'));
assert(boardRow({...c, title:""}, "wait").includes(">上线吧<"));
// 按 Agent 显示（#1188）：名字在标题上面单独一行，摘要前面不再写；叠在下面的不写名字、头像还在；「正在干活」不变
waitView = "agent";
const top = boardRow(c, "wait", false, null, "[还有 2 件]"), under = boardRow(c, "wait", true);
assert(top.includes("st named") && /class="bwn"><span>ccim<.*>修标题<.*class="bprog">做完了.*\[还有 2 件\]<span class="bside"/s.test(top) && !top.includes("bagent"), top);
assert(under.includes("[seal]") && !under.includes("bwn") && !under.includes("bagent") && under.includes('class="bprog">做完了'), under);
assert(boardRow({...c, agent:null, last_by:null}, "wait").includes(">临时对话<") && boardRow(temp, "wait").includes('class="bat">[seal:ccim]</span><span>ccim<'));
assert(boardRow({...c, busy:true}, "work").includes("bagent") && !boardRow({...c, busy:true}, "work").includes("bwn"));
const gone = boardRow({...c, dispatched_from:{id:"p", title:"主对话"}}, "wait");   // 标题上面已经写了来自哪里
assert(gone.includes("主对话") && !gone.includes("bwn") && gone.includes(">ccim</span>做完了"), gone);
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
