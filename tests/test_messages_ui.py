"""联系人视图按员工聚合，群和临时对话保持独立，最新推送覆盖旧摘要。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class MessageTests(unittest.TestCase):
    def test_space_routes(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text()
        rail = html.split('<nav class="rail"', 1)[1].split("</nav>", 1)[0]
        self.assertEqual(rail.count('href="#/space/"'), 1)
        self.assertEqual(rail.count('data-nav="space"'), 1)
        self.assertIn('href="#/space/" data-nav="space" id="nav-me"', rail)
        self.assertNotIn('>个人空间<', rail)
        avatar = rail.split('id="nav-me"', 1)[1].split("</a>", 1)[0]
        self.assertIn('class="rail-me"', avatar)
        self.assertIn('</svg>消息</span>', avatar)
        script = html[html.index("const imHome ="):html.index("const imGroup =")]
        subprocess.run(["node", "-e", script + """
const assert = require("node:assert/strict");
assert.equal(imCanonical("#/space"), "#/space/");
assert.equal(imCanonical("#/messages"), "#/space/");
assert.equal(imCanonical("#/messages/w%2F1?m=42"), "#/space/chat/w%2F1?m=42");
assert.equal(imUrl("w/1"), "#/space/chat/w%2F1");
for (const hash of ["#/space/", "#/space/chat/w1", "#/space/note/a?vault=v1", "#/chats/w1"])
  assert.equal(imCanonical(hash), hash);
"""], check=True)

    def test_phone_navigation(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text()
        rail = html.split('<nav class="rail"', 1)[1].split("</nav>", 1)[0]
        for key, label in [("space", "消息"), ("chats", "对话"), ("agents", "员工")]:
            tab = rail.split(f'data-nav="{key}"', 1)[1].split("</a>", 1)[0]
            self.assertIn(f"</svg>{label}</span>", tab.split('class="rail-phone"', 1)[1])
        self.assertIn('</svg>我的<span', rail.split('id="nav-more"', 1)[1])
        menu = html.split("function imAdd(e)", 1)[1].split("function imNewAgent", 1)[0]
        for item in ('"发起聊天","imDirectory()"', '"创建群聊","imDirectory(true)"', '"文件传输助手","imOpen(imFile)"'):
            self.assertIn(item, menu)

    def test_profile_routes(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text()
        self.assertIn('id="nav-more" href="#/me"', html)
        self.assertIn('p.id===pv.me ? imSelfLink() : personAv(p.name)', html)
        self.assertIn('class="person" href="#/me/profile"', html)
        self.assertIn('id="my-avatar-link" href="#/me/profile/avatar"', html)
        start = html.index("const mySections=")
        routes = html[start:html.index("document.addEventListener", start)]
        back = html[html.index("function myRemember()"):html.index("function myReturn()")]
        subprocess.run(["node", "-e", routes + back + """
const assert = require("node:assert/strict");
for (const key of ["profile","profile/avatar","favorites","ai","notifications","appearance","about"])
  assert(mySections.has(key));
const location = {hash:"#/space/chat/w1",replace:hash=>location.hash=hash};
const current = {view:"chats"};
let calls=0;
const history={length:5,state:null,replaceState:s=>history.state=s,back:()=>calls++};
myTrack("#/me");location.hash="#/me";myRemember();
assert.equal(history.state.myParent,"#/space/chat/w1");
myBack();assert.equal(calls,1);
history.state=null;current.section="avatar";myBack();
assert.equal(location.hash,"#/me/profile");
current.section="account";myBack();assert.equal(location.hash,"#/me");
assert.equal(calls,1);
"""], check=True)

    def test_live_answer_shows_while_writing(self):
        """正在写的回答要画在消息区里：时间、其他话题这些附加的内容不能把它顶掉。"""
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text()
        stamp = html[html.index("function imStamp("):html.index("function imFilePage(")]
        draw = html[html.index("function drawThread(){"):html.index("// 消息区按块重画")]
        subprocess.run(["node", "-e", stamp + draw + """
const assert = require("node:assert/strict");
let blocks;
const t = {querySelectorAll: () => [], scrollHeight: 0};
const $ = () => t, followBottom = () => false, EMBED = false, EMBED_IN = false, SHOW_RECENT = 60, current = {im: true};
const esc = s => s, chapPill = () => "", recHtml = r => r.text, bgHtml = () => "", rwHtml = () => "", drawToc = () => {}, drawRuns = () => {}, imTopicBar = () => {}, fpKnown = () => {};
const patchThread = (_, b) => { blocks = b.filter(Boolean); }, liveHtml = () => detail.progress ? "LIVE" : "";
const whoOf = () => "", whoKeep = () => null, mainRecipient = () => ({id: ""});   // 没按成员筛选（#990）
const now = Date.now() / 1000;
const detail = {log: [{type: "user", at: now - 9000, text: "一"}, {type: "answer", at: now - 8990, text: "二"},
                      {type: "user", at: now, text: "三"}], progress: {steps: []}};
const threadOrder = log => ({order: log.map((_, i) => i), liveAt: log.length});
for (const im of [true, false]) {
  current.im = im; drawThread();
  assert.equal(blocks.filter(b => b === "LIVE").length, 1);
  assert.ok(blocks.indexOf("LIVE") > blocks.findIndex(b => b.includes("三")));
  assert.equal(blocks.join("").split("im-time").length - 1, im ? 2 : 0);   // 开头一个，隔了很久再聊又一个
}
"""], check=True)

    def test_contact_menu(self):
        """右键、三点、长按同一份菜单；置顶、已读、完成、删除对一位联系人的几个话题一起生效。"""
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text()
        row = html.split('return `<a class="im-contact', 1)[1].split("</a>`", 1)[0]
        self.assertIn('oncontextmenu="imItemMenu(', row)
        self.assertIn('class="more"', row)
        code = html[html.index("const imFind="):html.index("function imItemMenu(")] + html[html.index("async function imMark("):html.index("// 手机长按联系人")]
        subprocess.run(["node", "-e", code + """
const assert = require("node:assert/strict");
const q = x => x, esc = x => x, imHome = "#/space/", imUrl = id => "#/space/chat/" + id, MORE = {known: {}};
let markVersion = 0, sent = [];
const topics = () => [{id: "t1", unread: true}, {id: "t2", unread: true, pin: 3}, {id: "t3"}];
let IM = {rows: topics()}, S = {chats: []}, current = {id: "t2"}, detail = {}, location = {hash: ""};
const imContacts = () => IM.rows.length ? [{name: "小琼", topics: IM.rows}] : [];
const saveChatMark = async (c, ch) => { sent.push([c.id, ch]); Object.assign(c, ch); };
const machineOfChat = () => "m", toast = () => {}, imNavCount = () => {}, imList = () => {}, drawAttention = () => {}, forgetChat = () => {};
const api = async (path, b) => { sent.push([path, b.id]); }, confirmBox = async () => true;
(async () => {
  await imMark("t1", {pin: true}); assert.deepEqual(sent.map(x => x[0]), ["t1"]);
  sent = []; await imMark("t1", {pin: null}); assert.deepEqual(sent.map(x => x[0]), ["t1", "t2"]);
  sent = []; await imRead("t1"); assert.equal(sent.length, 2); assert.ok(IM.rows.every(r => !r.unread));
  sent = []; await imDelete("t2", true); assert.deepEqual(sent, [["/api/chat/delete", "t2"]]); assert.equal(location.hash, "#/space/chat/t1");
  await imMark("t1", {archived: true, pin: null}); assert.equal(IM.rows.length, 0);
})().catch(e => { console.error(e); process.exit(1); });
"""], check=True)

    def test_composer_height_kept_apart(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text()
        self.assertIn('current.im ? "ccim.imInputH" : "ccim.inputH"', html)
        self.assertEqual(html.count('"ccim.inputH"'), 2)       # 取键名的地方，和刚打开网页时的初值

    def test_roster_status(self):
        """员工卡片：等批准、出错停下的才算待确认，只有新回复时状态不变；点按钮先去等批准的那个。"""
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text()
        code = html[html.index("function rosterStatus("):html.index("function rosterTime(")] + html[html.index("function rosterTalk("):html.index("function rosterMore(")]
        subprocess.run(["node", "-e", code + """
const assert = require("node:assert/strict");
let W = [], off = false; const S = {me: "m"}, location = {hash: ""};
const waitRows = () => W, waitOf = id => W.filter(c => c.agent === id).length, machineOf = () => ({online: !off});
const staffLink = (id, sub) => id + "/" + (sub || "");
const st = a => rosterStatus({id: "a", ...a});
assert.equal(st({}), 0); assert.equal(st({busy: true}), 1);
W = [{id: "1", agent: "a", attention: "done"}]; assert.equal(st({busy: true}), 1); assert.equal(st({}), 0);
W.push({id: "2", agent: "a", attention: "err"}); assert.equal(st({}), 2);
W.push({id: "3", agent: "a", attention: "ask"}, {id: "4", agent: "b", attention: "ask"}); assert.equal(st({}), 2);
rosterTalk("a"); assert.equal(location.hash, "a/3");
off = true; assert.equal(st({}), 3);
"""], check=True)

    def test_machine_icon(self):
        """选电脑的列表：MacBook 是笔记本，Linux 是服务器，其余台式机；离线、不知道系统时 Linux 看名字。"""
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text()
        code = html[html.index("function machineIcon("):html.index("const osOf =")]
        subprocess.run(["node", "-e", code + """
const assert = require("node:assert/strict"), os = {a: "mac", b: "mac", c: "linux", d: "linux", w: "windows"};
const osOf = id => os[id] || null, ICON = {laptop: "laptop", server: "server", monitor: "monitor"};
const icon = (id, name) => machineIcon({id, name});
assert.equal(icon("a", "小林的MacBook Pro"), "laptop");
assert.equal(icon("b", "Mac mini"), "monitor");
assert.equal(icon("w", "办公室"), "monitor");
assert.equal(icon("c", "VM-0-5"), "server");
assert.equal(icon("x", "VM-0-5-ubuntu"), "server");
assert.equal(icon("x", undefined), "monitor");
const opt = machineOpt({id: "a", name: "MacBook", me: true}, "离线");
assert.deepEqual([opt[0], opt[1], opt[2], opt[5]], ["a", "MacBook（这台）", "离线", "laptop"]);
"""], check=True)

    def test_new_staff_goes_straight(self):
        """点「新建员工」直接进新建页：看全部电脑时默认这台，这台不能建就用第一台能建的。"""
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text()
        button = html.split('aria-label="新建员工" onclick="${', 1)[1].split('}">', 1)[0]
        self.assertNotIn("rosterMenu", button)
        subprocess.run(["node", "-e", "const pick = (S, choices) => " + button + """;
const assert = require("node:assert/strict"), newOnAgents = id => id;
assert.equal(pick({me: "b"}, [{id: "a"}, {id: "b"}]), "b");
assert.equal(pick({me: "x"}, [{id: "a"}, {id: "b"}]), "a");
"""], check=True)

    def test_book_groups(self):
        """通讯录：个人员工在前、项目员工在后；个人员工不在「AI 员工」页里；搜索认名字、岗位、文件夹。"""
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text()
        code = html[html.index("const imWhere="):html.index("const imSub=")] + html[html.index("const projAgents ="):html.index("const agentOf =")]
        subprocess.run(["node", "-e", code + """
const assert = require("node:assert/strict"), tilde = p => p;
const S = {agents: [{id: "p1", name: "商城", dir: "~/work/shop"}, {id: "m1", name: "阿文", mate: true, post: "写作", last_active: "2026-01-01"},
  {id: "m2", name: "小琼", mate: true, last_active: "2026-01-02"}, {id: "x", name: "应用里的", app: {id: "a"}}, {id: "p2", name: "想法", pinned: true}]};
const ids = t => imBookGroups(t).map(g => g.map(a => a.id).join());
assert.deepEqual(ids(""), ["m2,m1", "p2,p1"]);
assert.deepEqual(ids("写作"), ["m1", ""]);
assert.deepEqual(ids("shop"), ["", "p1"]);
assert.deepEqual(projAgents().map(a => a.id), ["p1", "x", "p2"]);
"""], check=True)

    def test_contacts(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text()
        script = html[html.index("const IM = {"):html.index("function imList()")]
        subprocess.run(["node", "-e", script + """
const assert = require("node:assert/strict");
const current = {}, detail = null, working = c => c.busy, joinedOf = c => c.people_role === "in";
const S = {agents:[{id:"a",name:"Assistant"},{id:"b",name:"No messages"}],
           chats:[{id:"w2",agent:"a",unread:true,last_active:"2026-01-02"}]};
const esc = s => s, myName = () => "小林", EMBED = false, agentOf = id => S.agents.find(a=>a.id===id);
const seal = a => "<i>"+a.id+"</i>";
assert.deepEqual(imContacts(),[]);
IM.rows = [
  {id:"w1",agent:"a",attention:"ask",last_active:"2026-01-01",space_chat:true,space_started:true},
  {id:"w2",agent:"a",unread:false,last_active:"2025-12-31",space_chat:true,space_started:true},
  {id:"g",agent:"a",members:["b"],space_chat:true,space_started:true,space_icon:2},
  {id:"old",agent:"a",members:["b"]},{id:"temp",temp:true},
  {id:"draft",agent:"b",space_chat:true,space_started:false}
];
const contacts=imContacts();
assert.equal(contacts.filter(c=>c.group).length,1);
const a=contacts.find(c=>!c.group);
assert.deepEqual(a.topics.map(c=>c.id),["w2","w1"]);
assert.equal(a.unread,1);
assert.equal(a.confirm,true);
assert.equal(contacts.length,2);
current.im=true;
assert.ok(imOwnMessage({},"log").includes("im-self-btn"));
assert.ok(imOwnMessage({},"log").includes('href="#/me"'));
assert.ok(!imOwnMessage({},"log").includes("imEditAvatar"));
assert.equal(imOwnMessage({sched:true},"log"),"");
assert.equal(imOwnMessage({from_chat:"c"},"log"),"");
assert.equal(imOwnMessage({},"elsewhere"),"");
assert.equal(imFaces({agent:"a"}),"<i>a</i>");
const face=imFaces(IM.rows[2]);
assert.ok(face.includes("<svg") && !face.includes("im-self"));
assert.equal(face,imFaces({...IM.rows[2],members:["c"]}));
assert.notEqual(face,imFaces({...IM.rows[2],space_icon:0}));
current.im=false;
assert.equal(imOwnMessage({},"log"),"");
S.chats[0].archived=true;
assert.equal(imRows().some(c=>c.id==="w2"),false);
"""], check=True)
