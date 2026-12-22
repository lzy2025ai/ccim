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
        top = html.split('<div class="im-top">', 1)[1].split("</div>", 1)[0]
        self.assertIn('aria-label="创建员工" title="创建员工" onclick="imNewAgent()"', top)
        self.assertIn('onclick="imAdd(event)"', top)
        menu = html.split("function imAdd(e)", 1)[1].split("function imNewAgent", 1)[0]
        self.assertIn('"发起聊天","imDirectory()"', menu)
        self.assertIn('"创建群聊","imDirectory(true)"', menu)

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

    def test_profile_preferences(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text()
        script = html[html.index("function myKey("):html.index("function myTheme(")]
        script += html[html.index("function myCanInsert("):html.index("function myStar(")]
        subprocess.run(["node", "-e", script + """
const assert = require("node:assert/strict"), storage = new Map();
const localStorage = {getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v)};
let owner="m1/one";
const imAvatarOwner=()=>owner, opcMe=()=>"默认名", current={im:true};
const detail={agent:"a"}, imGroup=c=>!!c.group, input={value:"草稿",dispatchEvent(){},focus(){}};
const $=()=>input;
assert(myWrite("name","昵称"));
assert(myWrite("ai",{ids:["a"],call:"小李",style:"简洁"}));
assert(myWrite("stars",[{text:"收藏"}]));
for(const other of ["m2/one","m1/two"]){
  owner=other;
  assert.equal(myName(),"默认名");
  assert.deepEqual(myStars(),[]);
  assert(!myCanInsert());
}
owner="m1/one";
assert.equal(myName(),"昵称");
assert.equal(myStars()[0].text,"收藏");
detail.group=true;myInsert();assert.equal(input.value,"草稿");
detail.group=false;detail.agent="b";myInsert();assert.equal(input.value,"草稿");
detail.agent="a";myInsert();myInsert();
assert.equal(input.value.split("小李").length,2);
assert(input.value.endsWith("草稿"));
"""], check=True)

    def test_contacts(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text()
        script = html[html.index("const IM = {"):html.index("function imList()")]
        subprocess.run(["node", "-e", script + """
const assert = require("node:assert/strict");
const current = {}, detail = null, working = c => c.busy, joinedOf = c => c.people_role === "in";
const S = {agents:[{id:"a",name:"Assistant"},{id:"b",name:"No messages"}],
           chats:[{id:"w2",agent:"a",unread:true,last_active:"2026-01-02"}]};
const esc = s => s, myName = () => "小林", agentOf = id => S.agents.find(a=>a.id===id);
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
