"""应用开的对话不跟着中英翻译的总开关走（#971）：收发的内容和没开时一样，要翻译由应用声明。
走真实的平台收发流程，只有 Claude 客户端和译的那一步是假的；不碰真实主目录。"""
import asyncio
import os
import re
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

from ccim import agents, dsh, registry, session, translate

APP = {"id": "obsidian", "name": "Obsidian"}
ASK = "想三个选题，第一行写「标题：」"


class Client:
    """假的 Claude：系统提示或消息里要求说英文就答英文，否则答中文。"""
    made = []

    def __init__(self, options):
        self.system, self.got, self.out = options.system_prompt["append"], [], asyncio.Queue()
        Client.made.append(self)

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def query(self, text):
        self.got.append(text)
        en = "Chat language: English" in self.system or "Reply in English" in text
        said = "Here are three topics for you to pick from." if en else "标题：三个选题\n\n都在这里。"
        self.out.put_nowait(AssistantMessage(content=[TextBlock(said)], model="m"))
        self.out.put_nowait(ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                                          session_id="s", result=said))

    async def receive_messages(self):
        while True:
            yield await self.out.get()


class AppTranslateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = os.path.realpath(self.tmp.name)

        async def ask(prompt, text):
            self.asked.append(text)
            return "下面有三个选题，你挑一个。" if prompt == translate.TO_ZH else "Think of three topics, first line 「标题：」"

        async def ready():
            pass
        self.asked, Client.made = [], []
        for p in (patch.object(registry, "HOME", os.path.join(home, ".ccim")),
                  patch.object(registry, "REG", os.path.join(home, ".ccim", "registry.json")),
                  patch.dict(os.environ, {"HOME": home}), patch.object(dsh, "KEY", home + "/api-key"),
                  patch.object(session, "ClaudeSDKClient", Client), patch.object(session, "_tools_ready", ready),
                  patch.object(translate, "_ask", ask)):
            p.start()
            self.addCleanup(p.stop)
        translate._done.clear()
        from ccim import platform
        h = os.path.join(home, ".ccim", "platform")
        os.makedirs(h, exist_ok=True)
        entry = {"kind": "platform", "channel": "web", "port": 18981}
        pf = self.pf = platform.Platform(h, entry)
        pf.channel = platform.WebChannel(h, entry, None, {"platform": pf})
        pf.channel.platform = pf
        pf.loop = asyncio.new_event_loop()
        threading.Thread(target=pf.loop.run_forever, daemon=True).start()
        self.addCleanup(pf.loop.call_soon_threadsafe, pf.loop.stop)
        self.agent = agents.create(name="写作")["id"]
        translate.save({"on": True, "show": "both"})

    def ask(self, cid, text=ASK):
        """发一句，等答完、译完；返回（交给模型的内容，这一轮的记录）。"""
        n = len(self.pf.channel.logs.read(cid))
        self.pf.run(self.pf.send(cid, text))
        for _ in range(400):
            rows = self.pf.channel.logs.read(cid)[n:]
            a = [r for r in rows if r["type"] == "answer"]
            if a and not self.pf.meta(cid).get("busy") and not self.pf.channel.reading:
                break
            time.sleep(0.02)
        rows = self.pf.channel.logs.read(cid)[n:]
        return Client.made[-1].got[-1], [{k: v for k, v in r.items() if k in ("type", "text", "tr")} for r in rows if r["type"] in ("user", "answer")]

    def new(self, agent=None, app=APP, **marks):
        cid = self.pf.call(self.pf.new_chat, agent=agent, temp={"app": app, "note": "笔记仓库"} if app else {})
        self.mark(cid, **marks)
        return cid

    def mark(self, cid, **marks):
        chats = self.pf.chats()
        chats[cid].update(marks)
        self.pf.store.write(chats)

    def test_same_as_off(self):
        """总开关开着，应用对话收发的和没开时一样：临时对话、Agent 的、后台任务对话。"""
        kinds = [{}, {"agent": self.agent}, {"agent": self.agent, "bg_task": True}]
        on = [self.ask(self.new(**k)) for k in kinds]
        self.assertEqual(self.asked, [])
        self.assertTrue(all("Chat language" not in c.system for c in Client.made))
        translate.save({"on": False})
        self.assertEqual(on, [self.ask(self.new(**k)) for k in kinds])
        for sent, rows in on:
            self.assertEqual(sent, ASK)
            self.assertEqual(rows, [{"type": "user", "text": ASK}, {"type": "answer", "text": "标题：三个选题\n\n都在这里。"}])

    def test_web_chat_still_translated(self):
        for c in (self.new(app=None), self.new(agent=self.agent, app=None)):
            sent, rows = self.ask(c)
            self.assertIn("Think of three topics", sent)
            self.assertEqual(rows[1]["tr"]["zh"], "下面有三个选题，你挑一个。")
            self.assertNotIn("translate", self.pf.chat_view(c))

    def test_open_chat_switches_on_next_message(self):
        """正连着英文会话的应用对话：下一条消息起重新接上，系统提示里不再要求说英文。"""
        cid = self.new()
        with patch.object(translate, "of_app", lambda *a: None):   # 以前的行为
            self.assertIn("tr", self.ask(cid)[1][1])
        self.assertIn("Chat language: English", Client.made[-1].system)
        sent, rows = self.ask(cid)
        self.assertEqual((sent, "tr" in rows[0], "tr" in rows[1]), (ASK + translate.BACK, False, False))
        self.assertNotIn("Chat language: English", Client.made[-1].system)
        self.assertEqual(translate.strip(sent), ASK)
        self.assertEqual(self.ask(cid)[0], ASK)                    # 只说一次

    def test_told_once_across_restart(self):
        """用英文聊过的，ccim 重启后也要告诉模型不译了；升级前聊的没有标记，看记录。命令不加话。"""
        for seen in ({"tr_en": True}, {}):
            cid = self.new(**seen)
            if not seen:
                self.pf.channel.logs.append(cid, {"type": "user", "id": "u-1", "text": "改一下"})
                self.pf.channel.logs.append(cid, {"type": "tr", "of": "u-1", "tr": {"en": "Change it"}})
            chat = self.pf._bridge(cid).chat(cid, "p2p")
            self.assertEqual(self.pf.run(chat._to_model("/compact")), "/compact")
            self.assertEqual([self.ask(cid)[0] for _ in range(2)], [ASK + translate.BACK, ASK])
            self.assertIs(self.pf.meta(cid)["tr_en"], False)

    def test_master_switch_off_tells_too(self):
        cid = self.new(app=None)
        self.ask(cid)
        translate.save({"on": False})
        self.assertEqual([self.ask(cid)[0] for _ in range(2)], [ASK + translate.BACK, ASK])
        translate.save({"on": True})
        self.assertIn("Think of three topics", self.ask(cid)[0])

    def test_app_declares(self):
        """应用声明了就译，总开关关着也译；乱写的不算。"""
        translate.save({"on": False})
        for show in ("zh", "both"):
            cid = self.new(app={**APP, "translate": show})
            self.assertEqual(self.pf.chat_view(cid)["translate"], {"on": True, "show": show, "bases": None})
            sent, rows = self.ask(cid)
            self.assertIn("Think of three topics", sent)
            self.assertEqual((rows[1]["text"][:8], rows[1]["tr"]["zh"]), ("Here are", "下面有三个选题，你挑一个。"))
        for bad in (True, "en", {"on": True}, None):
            cid = self.new(app={**APP, "translate": bad})
            self.assertEqual(self.pf.meta(cid)["temp"]["app"], APP)
            self.assertFalse(self.pf.chat_view(cid)["translate"]["on"])

    def test_derived_chats_follow(self):
        app, web = self.new(agent=self.agent), self.new(agent=self.agent, app=None)
        for key in ("mention_of", "side_of", "parent", "dispatched_from", "shown_in"):
            c = self.new(app=None, **{key: app})
            self.assertEqual(self.pf.app_translate(c), {"on": False, "show": "zh", "bases": None}, key)
            self.assertIsNone(self.pf.app_translate(self.new(app=None, **{key: web})), key)
        self.assertFalse(self.pf.app_translate(self.new(app=None, side_of=c))["on"])      # 隔一层也跟着
        loop = self.new(app=None)
        self.mark(loop, parent=loop)
        self.assertIsNone(self.pf.app_translate(loop))
        self.assertIsNone(self.pf.app_translate("没有的"))

    def test_scheduled_by_app(self):
        """应用建的定时任务：结果原样，以后在这个对话里接着聊也不译。"""
        s = {"name": "日报", "prompt": ASK, "target": {"kind": "agent", "id": self.agent}, "session": "same"}
        for sid, app in (("s1", "obsidian"), ("s2", None)):
            r = self.pf.run(self.pf.schedules._run_agent(sid, f"{sid}:1", {**s, "app": app}, ASK))
            self.assertEqual((r["state"], r["text"]), ("done", "标题：三个选题\n\n都在这里。"))
            self.assertEqual("tr" in self.ask(r["chat"])[1][1], app is None)

    def test_english_answer_left_alone(self):
        """用户就是要英文：应用对话里原样给，不补译文。"""
        cid = self.new()
        with patch.object(Client, "query", _english):
            self.assertEqual(self.ask(cid)[1][1], {"type": "answer", "text": "A short story about a cat and a dog."})
        self.assertEqual(self.asked, [])


async def _english(self, text):
    self.got.append(text)
    said = "A short story about a cat and a dog."
    self.out.put_nowait(AssistantMessage(content=[TextBlock(said)], model="m"))
    self.out.put_nowait(ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                                      session_id="s", result=said))


class PageTests(unittest.TestCase):
    def test_page(self):
        """应用对话里：以前译过的只显示中文，没有对照、「看原文」和没译成的提示；声明了的按声明的来。"""
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        src = html[html.index("const trCfg ="):html.index("function trFlip(")]
        cfg = html[html.index("function appCfg(){"):html.index("async function appInfo(")]
        self.assertTrue(re.search(r"async function appCreate\(", cfg))
        script = r"""
const assert=require("node:assert/strict"); let S={global:{translate:{on:true,show:"both"}}}, detail={base:"claude"};
const md=t=>`<${t}>`, esc=t=>t, q=JSON.stringify, ICON={lang:""};
""" + src + cfg.split("function appAt(")[0] + r"""
const old={type:"answer",text:"Fixed it.",tr:{zh:"修好了。"}}, me={type:"user",tr:{en:"Fix it"}}, bad={type:"answer",text:"Fixed it.",tid:"a",tr:{fail:true}};
assert.ok(trBoth() && trLive("I fixed it") && trEn(me) && trNote(bad,true));
detail.translate={on:false,show:"zh",bases:null};
assert.equal(trMd(old.text,trZh(old)),"<修好了。>"); assert.ok(!trLive("I fixed it"));
for (const r of [old,me,bad]) assert.equal(trNote(r,true)+trBtn("log",0,r)+trEn(r),"");
S.global.translate={on:false,show:"zh"}; detail.translate={on:true,show:"both",bases:null};
assert.ok(trBoth() && trLive("I fixed it") && trNote(bad,true)); detail.translate.show="zh"; assert.ok(trBtn("log",0,old));
var location={search:""}, APP={init:{app:"obsidian",name:"Obsidian"}}, body;
const appBases=()=>[{id:"codex"}], api=async (p,b)=>(body=b,{id:"w-1"});
(async()=>{ await appCreate(); assert.deepEqual(body.temp.app,{id:"obsidian",name:"Obsidian"});
APP.init.translate="both"; await appCreate(); assert.deepEqual(body.temp.app,{id:"obsidian",name:"Obsidian",translate:"both"});
for (const one of [{agent:"a-1",base:""},{agent:"",base:"codex"}]) for (const t of ["zh",""]) {   // new 带 agent / base 开的（#972）一样
  APP.init.translate=t; await appCreate(one);
  assert.deepEqual(body.temp.app,{id:"obsidian",name:"Obsidian",...(t?{translate:t}:{})}); assert.equal(body.agent||"",one.agent);
} })()
.catch(e=>{console.error(e);process.exit(1)});
"""
        subprocess.run(["node", "-e", script], check=True, timeout=10)


if __name__ == "__main__":
    unittest.main()
