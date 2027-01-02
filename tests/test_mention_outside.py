"""Agent 对话里 @ 不在群里的 Agent（#957）：不进群、不发给它，交给群主并说明点了谁；ask_agent 找来的也不进群。"""
import shutil
import subprocess
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ccim import groups, platform
from tests import test_side_mention as base


class OutsideTests(unittest.TestCase):
    setUp = base.SideMentionTests.setUp

    def chat(self, members=()):
        pf = self.pf
        cid = pf.call(pf.new_chat, agent=self.main_agent, title="写公众号")
        if members:
            pf.call(groups.set_members, pf, cid, list(members))
        self.sent = []

        async def send(c, text, files=(), **k):
            self.sent.append((c, text, k))
        p = patch.object(pf, "send", send)
        p.start()
        self.addCleanup(p.stop)
        return cid

    def wait(self, f):
        for _ in range(100):
            if f():
                return
            time.sleep(0.02)
        self.fail("没等到")

    def test_only_outside_goes_to_main(self):
        cid = self.chat()
        platform.mention(self.pf, cid, "这块让它看看", [self.helper], [])
        self.wait(lambda: self.sent)
        (c, text, k), = self.sent
        self.assertEqual((c, text, k["mark"]), (cid, "这块让它看看", {"at_out": [self.helper]}))
        self.assertIn("@ 了开发助手", k["hidden"])
        self.assertIn("开头的「@开发助手」没显示在上面", k["hidden"])   # 原话里没写出名字的补一句
        self.assertIn("start_work", k["hidden"])
        self.assertFalse(self.tasks)                                 # 它没收到
        self.assertFalse(self.pf.chats()[cid].get("members"))        # 也没进群

    def test_name_kept_in_words(self):
        cid = self.chat()
        text = "@开发助手 那边也在改，等它好了你 review 一下"
        platform.mention(self.pf, cid, text, [self.helper], [])
        self.wait(lambda: self.sent)
        (_, got, k), = self.sent
        self.assertEqual(got, text)
        self.assertNotIn("没显示在上面", k["hidden"])
        self.assertIn("由你自己做，不要派给它", k["hidden"])

    def test_member_answers_and_main_handles_outside(self):
        cid = self.chat([self.member])
        platform.mention(self.pf, cid, "你们看看", [self.member, self.helper], [])
        self.wait(lambda: self.sent and self.tasks)
        self.assertEqual([c for c, _ in self.tasks], [f"m-{cid}-{self.member}"])
        self.assertIn("点名了开发助手", str(self.tasks[0][1]))
        user = next(r for r in self.pf.channel.logs.read(cid) if r["type"] == "user")
        self.assertEqual((user["to"], user["at_out"], user["call_auto"]), ([self.member], [self.helper], True))
        (_, _, k), = self.sent
        self.assertEqual(k["logged"], user["id"])
        self.assertIn("设计助手也收到了", k["hidden"])
        self.assertEqual(groups.members(self.pf.chats()[cid]), [self.member])

    def test_main_named_too(self):
        cid = self.chat([self.member])
        platform.mention(self.pf, cid, "你们看看", [self.main_agent, self.member, self.helper], [])
        self.wait(lambda: self.sent)
        user = next(r for r in self.pf.channel.logs.read(cid) if r["type"] == "user")
        self.assertNotIn("call_auto", user)
        self.assertIn("同时 @ 了设计助手", self.sent[0][2]["hidden"])
        self.assertIn("还 @ 了开发助手", self.sent[0][2]["hidden"])

    def test_member_only_unchanged(self):
        cid = self.chat([self.member])
        platform.mention(self.pf, cid, "看看", [self.member], [])
        self.wait(lambda: self.tasks)
        self.assertFalse(self.sent)
        self.assertNotIn("点名了", str(self.tasks[0][1]))

    def test_commands_need_member(self):
        cid = self.chat()
        for text in ("/usage", "> 引用\n\n/worktree 改一下"):
            with self.assertRaises(platform.Problem):
                platform.mention(self.pf, cid, text, [self.helper], [])
        self.assertFalse(self.sent)

    def test_ask_agent_does_not_join(self):
        cid = self.chat([self.member])
        chats = self.pf.chats()
        chats[cid]["asked"] = "正在做的那句话"                        # 干活时对话上记着的，不能和它混了
        self.pf.store.write(chats)
        self.pf.run(self.pf.mentions.send(cid, "帮忙看下", [self.helper], by=self.main_agent, depth=1))
        self.wait(lambda: self.tasks)
        self.assertEqual(self.tasks[0][0], f"m-{cid}-{self.helper}")   # 它收到了，回答在这个对话里
        m = self.pf.chats()[cid]
        self.assertEqual(groups.members(m), [self.member])
        self.assertEqual(groups.known(m), [self.member, self.helper])  # 之后的汇报、卡片认得它
        self.pf.call(groups.set_members, self.pf, cid, [self.helper])
        self.assertEqual(groups.known(self.pf.chats()[cid]), [self.member, self.helper])
        self.pf.call(groups.set_members, self.pf, cid, None, [self.helper])
        self.assertEqual(groups.known(self.pf.chats()[cid]), [self.member])

    def test_other_members_see_who_was_named(self):
        cid = self.chat([self.member])
        self.pf.channel.logs.append(cid, {"type": "user", "id": "u1", "text": "看看", "at_out": [self.helper]})
        self.assertIn("点名了不在群里的开发助手", self.pf.mentions.shared(cid, 0, self.member))
        self.pf.channel.logs.append(cid, {"type": "user", "id": "u2", "text": "看看 @开发助手 的代码", "at_out": [self.helper]})
        self.assertEqual(self.pf.mentions.shared(cid, 0, self.member).count("点名了"), 1)   # 原话里写了的不再重复


class SendHiddenTests(unittest.TestCase):
    setUp = base.SideMentionTests.setUp

    def test_file_only_still_tells_main(self):
        cid = self.pf.call(self.pf.new_chat, agent=self.main_agent)
        got = []

        async def on_message(inc):
            got.append(inc)
        real = self.pf._bridge
        self.pf._bridge = lambda c: type("B", (), {"entry": real(c).entry, "chats": {}, "on_message": staticmethod(on_message)})()
        f = Path(self.tmp.name) / "a.txt"
        f.write_text("x")
        self.pf.run(self.pf.send(cid, "", [{"key": str(f), "name": "a.txt"}], hidden="（点名了开发助手）"))
        self.assertIn("点名了开发助手", got[0].text)


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class WebTests(unittest.TestCase):
    def test_who_is_outside(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        code = html[html.index("const inviteOnly ="):html.index("// 有收件人时用不可拆分")]
        script = r"""
const assert = require("node:assert/strict");
const S={me:"m1",agents:[{id:"far",machine:"m2"},{id:"boss"},{id:"mem"},{id:"x"}]}, ctxMachine="m1", draft={};
const ownerOf=()=>null, PV=()=>null, humansIn=()=>[], agentOf=id=>S.agents.find(a=>a.id===id);
let creator=true; const notCreator=()=>!creator;
var detail={id:"c",agent:"boss",members:["mem"]};
const ids=l=>l.map(a=>a.id);
assert.deepEqual(ids(atList()),["mem"]);
assert.deepEqual(ids(atOuts("m1")),["x","far"]);
creator=false; assert.deepEqual(atOuts("m1"),[]); creator=true;
detail={id:"c",agent:"boss"};                       // 还没拉人的 Agent 对话
assert.deepEqual(atList(),[]);
assert.deepEqual(ids(atOuts("m1")),["mem","x","far"]);
detail={id:"s",agent:"boss",side_of:"c"};           // 侧边对话、临时对话照旧
assert.equal(atOut("x"),false);
assert.deepEqual(ids(atList()),["mem","x","far"]);
detail={id:"t",temp:{}};
assert.deepEqual(atOuts("m1"),[]);
assert.equal(atList().length,4);
"""
        subprocess.run(["node", "-"], input=code + script, text=True, check=True)

    def test_main_answer_follows_whom_it_asked(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        code = (html[html.index("function subOut("):html.index("function followBottom(")]
                + html[html.index("function mentionUnder("):html.index("function mentionGroup(")])
        script = r"""
const assert = require("node:assert/strict");
const EMBED_DESK=false;
const log=[{type:"user", id:"u", to:["mem"], at_out:["x"], call:true, call_auto:true}, {type:"mention", msg:"u", agent:"mem"},
           {type:"user", id:"a", by:"boss", to:["x"]}, {type:"mention", by:"boss", msg:"a", agent:"x"}, {type:"answer", reply_to:"u"}];
assert.deepEqual(threadOrder(log,0).order,[0,1,2,3,4]);
assert.deepEqual(threadOrder([log[0],log[4],log[1]],0).order,[0,1,2]);   // 没去问人、答得比成员早：不丢
"""
        subprocess.run(["node", "-"], input=code + script, text=True, check=True)

    def test_names_in_sentence_become_chips(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        code = (html[html.index("const atName = "):html.index("function recHtml(r, i, src")]
                + html[html.index("function userText("):html.index("let chatCtx = null;")])
        script = r"""
const assert = require("node:assert/strict");
const esc=s=>String(s ?? "").replace(/</g,"&lt;");
const S={agents:[{id:"o",name:"Opus"},{id:"w",name:"Opus4.6 写作"},{id:"x",name:"a.b(c)"},{id:"d1",name:"同名"},{id:"d2",name:"同名"}]};
const detail={agent:"boss"}, agentOf=id=>S.agents.find(a=>a.id===id), mainRecipient=()=>({name:"群主"});
const atChip=(id,x,inline,out)=>`[${id}${out ? "?" : ""}]`, peopleChips=()=>"", mmRows=()=>[], mmName=t=>t.name;
const b=(text,o)=>userBubble({text,...o});
assert.equal(b("你让 @Opus4.6 写作 做个自我介绍",{to:["w"]}),"你让 [w] 做个自我介绍");         // 只在句中，开头不重复
assert.equal(b("你让@Opus4.6 写作 看看",{at_out:["w"]}),"你让[w?] 看看");
assert.equal(b("@Opus 那边在改，你看下",{at_out:["o"]}),"[o?] 那边在改，你看下");                // 句首留了名字的，不画两遍
assert.equal(b("做个自我介绍",{to:["w"]}),"[w] 做个自我介绍");                                // 只写在句首的照旧
assert.equal(b("问问 @Opus4.6 写作",{to:["o"]}),"[o] 问问 @Opus4.6 写作");                    // 没真的 @ 的不变标签
assert.equal(b("@a.b(c) <b> @Opus",{to:["x"],at_out:["o"]}),"[x] &lt;b> [o?]");
assert.equal(b("@同名 和 @同名",{to:["d1","d2"]}),"[d1] 和 [d2]");
assert.equal(b("> 问 @Opus\n\n你看",{to:["o"]}),'[o] <div class="bq">问 @Opus</div>你看');     // 引用里的原样
assert.equal(b("@群主 你和 @Opus 都说",{to:["o"],call:true}),"[boss] 你和 [o] 都说");
assert.equal(b("<i>",{}),"&lt;i>");
assert.equal(b("你让 @甲 看看",{at_out:["gone"],names:{gone:"甲"}}),"你让 [gone?] 看看");          // 删掉了的：按记着的名字认（#1135）
"""
        subprocess.run(["node", "-"], input=code + script, text=True, check=True)


if __name__ == "__main__":
    unittest.main()
