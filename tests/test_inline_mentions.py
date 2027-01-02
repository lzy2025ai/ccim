"""行内 @ 使用已有收件人标签，增删只影响选中范围。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class InlineMentionTests(unittest.TestCase):
    def test_chips_and_recipient_ids(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")

        def block(start, end):
            i = html.index(start)
            return html[i:html.index(end, i)]

        code = (block("function atChip(", "function stateLabel(")
                + block("function editAtRange(", "function removeAtTag(")
                + block("function atLead(", "function toggleAt(")
                + block("function atBody(", "function atRestore("))
        script = r"""
const assert = require("node:assert/strict");
const agentOf = id => ({name: "同名", id}), seal = a => '<span class="seal">' + a.id + '</span>';
const esc = s => s, ICON = {x:"×"}, syncAt = () => {}, atOut = id => id==="out";
const i = {value:"原文", atTags:[], setRangeText(s,a,b){this.value=this.value.slice(0,a)+s+this.value.slice(b)}};
const tag = (id,pos) => ({id,pos,label:"@同名"});
const add = (id,p) => editAtRange(i,p,p,"@同名 ",[tag(id,p)]);
add("a",0); add("b",4);
assert.deepEqual(i.atTags,[tag("a",0),tag("b",4)]);
assert.equal(atBody(i),"原文");
const chip = atChip("a","remove()",i.atTags[0]);
assert.equal(chip.replace('<span class="at-label">同名</span>', '同名'),atChip("a","remove()"));
assert.match(chip,/class="seal"/);
assert.match(chip,/aria-label="去掉"/);
editAtRange(i,0,4,"");
assert.deepEqual(i.atTags,[tag("b",0)]);
assert.equal(atBody(i),"原文");
add("c",0);
assert.deepEqual(i.atTags,[tag("c",0),tag("b",4)]);
editAtRange(i,4,8,"");
assert.deepEqual(i.atTags,[tag("c",0)]);
editAtRange(i,0,4,"@同名 ");
assert.deepEqual(i.atTags,[]);
assert.equal(atBody(i),"@同名 原文");
// 句首的是不在群里的、点成「只提到」的：名字留在原话里（#957）；后面是命令的照旧去掉
const body = (value,...ts) => atBody({value, atTags:ts});
assert.equal(body("@同名 那边在改，你看下",tag("out",0)),"@同名 那边在改，你看下");
assert.equal(body("@同名 @同名 看下",tag("a",0),tag("out",4)),"@同名 @同名 看下");
assert.equal(body("@同名 那边在改",{...tag("a",0),mode:"ref"}),"@同名 那边在改");
assert.equal(body("@同名 /usage",tag("out",0)),"/usage");
assert.equal(body("@同名 /Users/x 这个你看下",tag("out",0)),"@同名 /Users/x 这个你看下");
assert.equal(body("@同名 看下",{...tag("out",0),target:{}}),"看下");      // 临时 Agent 收得到，照旧
"""
        subprocess.run(["node", "-"], input=code + script, text=True, check=True)

    def test_main_reply_order_and_paging(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        code = (html[html.index("function subOut("):html.index("function followBottom(")]
                + html[html.index("function mentionUnder("):html.index("function mentionGroup(")])
        script = r"""
const assert = require("node:assert/strict");
const EMBED_DESK=false;
const log=[{type:"user", id:"u", to:["member"], call:true},
           {type:"mention", msg:"u"}, {type:"answer", reply_to:"u"}];
assert.deepEqual(threadOrder(log,0).order,[0,1]);
assert.ok(threadOrder(log,1).order.includes(2));
assert.deepEqual(threadOrder([log[0],log[2]],0).order,[0,1]);
assert.deepEqual(threadOrder([log[0],log[1],{type:"answer"}],0).order,[0,2,1]);
// 成员这一轮发的图片画在它自己的回答里，不单独排；下一轮的归下一轮，回答不在本页时照旧单独显示
const m=[{type:"user", id:"q", multi:true},
         {type:"mention", multi:true, msg:"q", chat:"s1"}, {type:"mention", multi:true, msg:"q", chat:"s2"},
         {type:"file", sub:"s1"}, {type:"file", sub:"s2"}, {type:"card", sub:"s1"},
         {type:"user", id:"q2", multi:true}, {type:"mention", multi:true, msg:"q2", chat:"s1"}, {type:"file", sub:"s1"}];
assert.deepEqual(subOut(m,1),[3]);
assert.deepEqual(subOut(m,2),[4]);
assert.deepEqual(subOut(m,7),[8]);
assert.deepEqual(threadOrder(m,0).order,[0,1,2,5,6,7]);
assert.deepEqual(threadOrder(m,3).order,[3,4,5,6,7]);
assert.deepEqual(subOut([{type:"mention", report:true, chat:"s1"},{type:"file", sub:"s1"}],0),[]);
"""
        subprocess.run(["node", "-"], input=code + script, text=True, check=True)

    def test_answer_layout(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        code = html[html.index("function answerGroup("):html.index("async function stopMention(")]
        script = r"""
const assert = require("node:assert/strict");
let EMBED=false, phone=false, current={im:false};
const narrow=()=>phone, q=JSON.stringify, esc=s=>s;
const localStorage={getItem(k){return this[k]},setItem(k,v){this[k]=v}};
const mentionGroup=id=>answerGroup(id,["a","b"],"follow");
const mmGroup=id=>answerGroup(id,["a","b","c"],"follow",true);
let els=[];
const box={scrollTop:100}, $=()=>box, document={querySelectorAll:()=>els};
const fake=(id,mm,top)=>({dataset:{group:id},classList:{contains:()=>mm},getBoundingClientRect:()=>({top:top()})});
for (const [render, mm] of [[mentionGroup,false], [mmGroup,true]]){
  let shift=0;
  els=[fake("x",mm,()=>0), fake("y",mm,()=>50+shift)];
  Object.defineProperty(els[0],"outerHTML",{set(v){this.html=v; shift=-30}});   // 上面那组变矮，下面的跟着上移
  assert.match(render("x"),/class="on"[^>]*>上下/);
  assert.match(render("x"),/class="mg-one">a.*class="mg-one">b/);
  box.scrollTop=100;
  setSideBySide({closest:()=>els[1]},true);
  assert.equal(box.scrollTop,70);                 // 点的那组留在原处
  assert.equal(els[0].html,render("x"));          // 这一页的几组一起换
  assert.equal(els[1].outerHTML,render("y"));
  assert.match(render("以后的"),/class="compare".*follow/);   // 记住了，下一次也是并排
  phone=true;
  assert.doesNotMatch(render("x"),/mg-view|compare/);
  phone=false; EMBED=true;
  assert.doesNotMatch(render("x"),/mg-view|compare/);
  EMBED=false;
  current.im=true;                                // 个人空间的群聊：一直上下排，没有切换（#1076）
  assert.doesNotMatch(render("x"),/mg-view|compare/);
  current.im=false;
  setSideBySide({closest:()=>els[1]},false);
  assert.match(render("以后的"),/class="mg-one"/);
}
localStorage.setItem(SBS,'["u-1"]');              // 以前按组存的
assert.equal(sideBySide(),true);
localStorage.setItem(SBS,'[]');
assert.equal(sideBySide(),false);
assert.doesNotMatch(answerGroup("x",["one"]),/mg-view|compare/);
"""
        subprocess.run(["node", "-"], input=code + script, text=True, check=True)

    def test_temp_command(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        code = html[html.index("const TEMP_CMD ="):html.index("const SKILLS =")]
        script = r"""
const assert = require("node:assert/strict");
assert.ok(SLASH.some(([name, , , , fresh]) => name === "/agent" && fresh));
assert.equal(tempArgs("/agent"), "");
assert.equal(tempArgs("/agent  Opus high"), "Opus high");
assert.equal(tempArgs("/agent\n问题"), "问题");
for (const text of ["/agents", "/agent/file", "提到 /agent", "/worktree"])
  assert.equal(tempArgs(text), null);
"""
        subprocess.run(["node", "-"], input=code + script, text=True, check=True)

    def test_agent_preset(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        code = html[html.index("function tempParse("):html.index("function tempCard(")]
        script = r"""
const assert = require("node:assert/strict");
const mmId = t => [t.base,t.model,t.effort].join(":");
const EFFORTS = {claude:["medium"], codex:["high"]};
const effortLevels = base => EFFORTS[base] || [];
const opts = [{base:"claude",name:"Opus 5.5",model:"opus"},
              {base:"codex",name:"GPT-5.4",model:"gpt-5.4"}];
const parse = text => tempParse(text,opts,[{base:"codex",name:"Codex",model:"gpt-5",baseOnly:true}]);
const preset = parse("一个 Opus，一个 Codex");
assert.equal(preset.configOnly,true);
assert.deepEqual(preset.targets.map(mmId),["claude:opus:","codex:gpt-5:"]);
const question = parse("看下文章，一个 Opus 中等，一个 Codex GPT-5.4 high");
assert.equal(question.configOnly,false);
assert.deepEqual(question.targets.map(mmId),["claude:opus:medium","codex:gpt-5.4:high"]);
assert.equal(parse("Opus 和 Codex 有什么区别？").configOnly,false);
assert.equal(parse("Codex，Codex"),null);
"""
        subprocess.run(["node", "-"], input=code + script, text=True, check=True)

    def test_temporary_agent_avatar(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")

        def block(start, end):
            i = html.index(start)
            return html[i:html.index(end, i)]

        code = (block("const COLORS =", "const BASE_LOGO =")
                + block("function seal(", "// 触屏")
                + block("const mmName =", "function tempAgents(")
                + block("function atChip(", "function stateLabel("))
        script = r"""
const assert = require("node:assert/strict");
const esc = s => s, modelName = s => s, effName = s => s;
const agentOf = id => id==="writer" ? {name:"作者", avatar:"04-writer"} : null;
for (const base of ["claude","codex"]) {
  const chip = atChip("temp:"+base,null,{target:{base,model:"Test",effort:"high"}});
  assert.ok(chip.includes('src="data:image/svg+xml'));
  assert.ok(!chip.includes('/avatars/'));
  assert.ok(chip.includes('Test · high'));
}
assert.ok(mmAvatar({agent:"writer"}).includes('/avatars/04-writer.webp'));
"""
        subprocess.run(["node", "-"], input=code + script, text=True, check=True)
