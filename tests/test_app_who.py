"""应用自己画「用谁」菜单（#972）：new 带 agent / base 只管一个新对话、换专用 Agent、菜单开合的消息、没声明的应用照旧。"""
from pathlib import Path
import os
import shutil
import subprocess
import unittest

from ccim import registry
from tests import test_temp_app


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class AppWhoPageTests(unittest.TestCase):
    def test_page(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")

        def block(start, end):
            i = html.index(start)
            return html[i:html.index(end, i)]

        code = "\n".join([
            block("const appDrawsWho =", "// 来源核对过以后"), block("function appCfg(){", "function appAt("),
            block("async function appNew(one){", "function appRoute("), block("const appBound =", "const appName ="),
            block("// 换专用 Agent（空的是不用了）", "// 选专用 Agent 交给应用"), block("function appAgentRows(){", "function appPicked("),
            block("function appPicked(", "function appSetup(){"), block("const appWhoFrom =", "function appWhoMenu("),
            block("function appMsg(", "// 麦克风（#616）")])
        script = r"""
const assert = require("node:assert/strict");
const location = {search: "?embed=app&app=notes&name=笔记&dir=/vault", origin: "http://x"};
const APP = {init: {note: "说明"}, pick: undefined, base: "", ins: [], making: 0, first: null, binding: null, who: null, info: {bound: "a1", agents: [{id: "a2", used_at: "2026-01-02 10:00:00"}],
  base_list: [{id: "claude", name: "Claude Code", ready: true}, {id: "codex", name: "Codex", ready: false, need: "login"}]}};
let booted = true, detail = {id: "c0", agent: "a1", base: "claude"}, n = 0, failBind = false;
const made = [], said = [], toasts = [], server = {bound: "a1"};
const appSay = (type, d) => said.push({type, ...d}), toast = t => toasts.push(t), loadState = async () => {}, appBarDraw = () => {}, appSetupNew = () => toasts.push("新建");
const appShow = id => { detail = {id, agent: made.at(-1).agent}; };
const appBases = () => APP.info.base_list, appAgents = () => [{id: "a1", name: "甲"}, {id: "a2", name: "乙", role: "管乙。别的"}], appAgentDesc = () => "Claude Code";
const AVATARS = [], COLORS = {qing: "#111"}, LOGO_URL = {claude: "data:c"}, BASE_MONO = ["codex"], baseLogo = b => LOGO_URL[b] ? "<img>" : "";
const appInfo = async () => { APP.info.bound = server.bound; };
const api = async (p, b) => { made.push({agent: b.agent, ...b.temp}); return {id: "c" + ++n}; };
const api0 = async (p, b) => { await new Promise(r => setTimeout(r, 5)); if (failBind) throw new Error("换不了"); server.bound = b.agent; };
const chip = {isConnected: true, attr: {}, setAttribute(k, v){ this.attr[k] = v; }, getBoundingClientRect: () => ({left: 1, top: 2, right: 31, bottom: 22, width: 30, height: 20, x: 1})};
const $ = () => chip, document = {querySelector: () => null};
""" + code + r"""
const wait = (ms = 20) => new Promise(r => setTimeout(r, ms));
const send = async m => { appMsg(m, "app://x"); await wait(); };
const app = {id: "notes", name: "笔记"}, common = {app, dir: "/vault", note: "说明"};
(async () => {
  // 没声明的应用：面板里换过的一直留着，new 带的只管一次
  APP.pick = ""; APP.base = "codex";
  await send({type: "new", agent: "a2"}); await send({type: "new"});
  assert.deepEqual(made.splice(0), [{agent: "a2", ...common}, {agent: undefined, ...common, base: "codex", bound: false}]);

  // 声明了的：临时换 Agent、换底座只管这一个，下一个回到默认（由后台按专用 Agent 开）
  APP.pick = undefined; APP.base = ""; APP.init.who_menu = true;
  await send({type: "new", agent: "a2", base: "codex"}); assert.equal(appIsDefault(detail), false);
  await send({type: "new", base: "codex"}); await send({type: "new", agent: 3}); await appNew();
  assert.deepEqual(made.splice(0), [{agent: "a2", ...common}, {agent: undefined, ...common, base: "codex", bound: false},
    {agent: undefined, ...common}, {agent: undefined, ...common}]);
  assert.equal(APP.pick, undefined);
  await send({type: "new", base: "没有的"}); assert.deepEqual([made.length, toasts.splice(0)], [0, ["这台电脑上没有这个底座。"]]);

  // 换专用 Agent：不开新对话，告诉应用；紧跟着的 new 等换好再开
  said.length = 0; appMsg({type: "bind", agent: "a2"}); appMsg({type: "new"}); await wait(2);
  assert.equal(made.length, 0); await wait(40);
  assert.deepEqual([server.bound, made.length, said.filter(x => x.type === "bound")], ["a2", 1, [{type: "bound", agent: "a2"}]]); made.length = 0;
  await send({type: "bind", agent: null}); assert.deepEqual([server.bound, APP.info.bound, made.length], [null, null, 0]);
  await send({type: "bind"}); await send({type: "bind", agent: 1}); assert.equal(server.bound, null);
  failBind = true; said.length = 0; await send({type: "bind", agent: "a1"}); failBind = false;
  assert.deepEqual([server.bound, said, toasts.splice(0)], [null, [], ["换不了"]]);
  await send({type: "picked", id: "a1"}); assert.deepEqual([server.bound, made.splice(0).length, APP.pick], ["a1", 1, undefined]);

  // 菜单：点胶囊发 who_menu，应用报开着；点别处请它收起，只发一次
  said.length = 0; detail = {id: "c9", agent: "a2", base: "claude"}; await appWhoAsk(chip);
  const m = said.pop();
  assert.equal(m.type, "who_menu"); assert.deepEqual(m.current, {chat: "c9", agent: "a2", base: "claude"}); assert.equal(m.bound, "a1");
  assert.deepEqual(m.rect, {left: 1, top: 2, right: 31, bottom: 22, width: 30, height: 20});
  assert.deepEqual(m.agents.map(a => [a.id, a.role, a.used_at]), [["a1", "", null], ["a2", "管乙", "2026-01-02 10:00:00"]]);
  assert.deepEqual(m.bases.map(b => [b.id, b.ready, b.need, b.icon, b.mono]), [["claude", true, null, "data:c", false], ["codex", false, "login", "", true]]);
  await send({type: "who_state", open: true}); assert.equal(chip.attr["aria-expanded"], "true");
  appWhoShut(); appWhoShut(); assert.deepEqual(said.splice(0), [{type: "who_close"}]); assert.equal(chip.attr["aria-expanded"], "false");
  // 开着时再点胶囊是收起；应用自己收起过的，点一次就开
  APP.whoSkip = Date.now(); await appWhoAsk(chip); assert.deepEqual(said, []);
  await appWhoAsk(chip); assert.equal(said.splice(0).length, 1);
  await send({type: "who_state", open: true}); await send({type: "who_state", open: false}); appWhoShut(); assert.deepEqual(said, []);

  // 页面还没打开完：记着，最后一个算数
  booted = false; await send({type: "new", agent: "a2"}); assert.deepEqual([made.length, APP.first.agent], [0, "a2"]);
  await send({type: "open", chat: "c1"}); assert.equal(APP.first.chat, "c1");
})().catch(e => { console.error(e); process.exit(1); });
"""
        p = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)


class AppWhoChatTests(unittest.TestCase):
    """后台：指定 Agent 开的对话带上应用、说明、工作目录，专用 Agent 不变。"""
    setUp = test_temp_app.TempAppTests.setUp      # 临时目录里的平台，不碰真实主目录

    def test_agent_once(self):
        from ccim import agents
        d = os.path.join(registry.HOME, "vault"); os.makedirs(d)
        d = os.path.realpath(d)
        a, b = (agents.create(name=n, role=n)["id"] for n in ("甲", "乙"))
        self.P.app_bind("notes", a)
        temp = {"app": {"id": "notes", "name": "笔记"}, "note": "这是笔记仓库", "dir": d}
        for want, m in ((b, self.pf.meta(self.pf.new_chat(agent=b, temp=dict(temp)))), (a, self.pf.meta(self.pf.new_chat(temp=dict(temp))))):
            self.assertEqual((m["agent"], m["app"]["id"], m["app_note"], m["cwd"]), (want, "notes", "这是笔记仓库", d))
        m = self.pf.meta(self.pf.new_chat(temp=dict(temp, base="codex", bound=False)))
        self.assertEqual((m.get("agent"), m["temp"]["base"], m["temp"]["dir"]), (None, "codex", d))
        self.assertEqual(self.P.app_bound("notes")["id"], a)


if __name__ == "__main__":
    unittest.main()
