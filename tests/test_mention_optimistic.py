"""@ 别的 Agent、多个 Agent 一起问、新对话里发出时先给反馈（#1036）：
发出就先显示「发送中」的这条，服务器那条到了换掉、不出现两条；没发出去撤回并还原输入、文件、@ 的人。"""
from pathlib import Path
import shutil
import subprocess
import unittest

HTML = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")


def block(start, end):
    i = HTML.index(start)
    return HTML[i:HTML.index(end, i)]


def run(script):
    subprocess.run(["node", "-"], input=script, text=True, check=True)


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class MentionShapeTests(unittest.TestCase):
    """先显示的那条照后台记下的样子拼收件人，换上服务器那条时气泡不跳。"""

    def test_shape_and_match(self):
        code = block("const ownSending =", "function userFiles(")
        run(r"""
const assert = require("node:assert/strict");
let detail = {id: "g", agent: "host", members: ["a", "b"]}, pv = null;
const PV = () => pv;
const atOut = id => !!detail.agent && id !== detail.agent && !(detail.members || []).includes(id);
""" + code + r"""
assert.deepEqual(mentionMine(["a"], []), {to: ["a"]});
assert.deepEqual(mentionMine(["host", "a"], []), {to: ["a"], call: true});
assert.deepEqual(mentionMine(["x"], []), {at_out: ["x"]});                         // 只点了不在群里的
assert.deepEqual(mentionMine(["host", "x"], []), {at_out: ["x"], at_main: true});
assert.deepEqual(mentionMine(["a", "x"], []), {to: ["a"], call: true, at_out: ["x"], call_auto: true});
assert.deepEqual(mentionMine(["host", "a", "x"], []), {to: ["a"], call: true, at_out: ["x"]});
pv = {me: "p1"};                                                                    // 多人群聊：记上是谁说的
assert.deepEqual(mentionMine(["a"], ["p2"]), {person: {id: "p1"}, to: ["a"]});
assert.deepEqual(mentionMine(["x"], ["p2"]), {person: {id: "p1"}, at_people: ["p2"], at_out: ["x"]});
detail = {id: "t"};                                                                  // 临时对话：主 Agent 是 __main__
pv = null;
assert.deepEqual(mentionMine(["__main__", "a"], []), {to: ["a"], call: true});

const log = [{type: "user", text: "旧的"}, {type: "answer", text: "问"}, {type: "user", text: " 问 \n", sending: true}];
assert.equal(ownSending(log, {text: "问"}), 2);                                    // 后台去掉了首尾空白也认得出
assert.equal(ownSending(log, {text: "旧的"}), -1);                                 // 已经确认过的不算
assert.equal(ownSending(log, {text: "别的"}), -1);
""")

    def test_multi_bubble_before_answers(self):
        code = block("function userBubble(r){", "function recHtml(")
        run(r"""
const assert = require("node:assert/strict");
const detail = {agent: "", log: []}, S = {agents: []};
let rows = [];
const mmRows = () => rows, mmName = t => t.name || t.base, esc = s => s, peopleChips = () => "";
const userText = (t, f) => f(t), agentOf = () => null, mainRecipient = () => ({name: "Claude"});
const atChip = (id, x, inline) => "[" + (inline?.target?.name || id) + "]";
""" + code + r"""
const r = {type: "user", text: "问", multi: true, mm: [{base: "claude", name: "甲"}, {base: "codex", name: "乙"}], sending: true};
assert.equal(userBubble(r), "[甲] [乙] 问");                                       // 各位的回答还没到：用发出时选的
rows = [{t: {base: "claude", name: "甲"}}];
assert.equal(userBubble(r), "[甲] 问");                                            // 到了就按服务器的
""")


SEND_STUBS = r"""
const assert = require("node:assert/strict");
const wait = () => new Promise(r => setTimeout(r, 0));
let detail, chatRcpt = [], chatPeople = [], chatRefs = [], pendingFiles = [], quotes = {id: null, list: []}, starting = false;
let chatCtx = null, current = {}, EMBED_TODO = false, draws = 0, toasts = [];
const spaceGroup = () => false;
const input = {value: "", atTags: null};
const $ = s => s === "#input" ? input : null;
const useMark = () => {}, closePop = () => {}, whoOf = () => "", setWho = () => {}, saveDraft = () => {}, saveFiles = () => {};
const drawQuotes = () => {}, drawPending = () => {}, drawChatRcpt = () => {}, drawComposerState = () => {}, drawThread = () => { draws++; };
const toast = t => toasts.push(t), tempArgs = () => null, tempCard = () => {}, inlineTargets = () => [], mmCurrent = () => [];
const atBody = i => i.value.trim(), atRestore = () => {}, withQuotes = (qs, v) => v, quoteList = () => [];
const TODO = /^\/todo(?=\s|$)/i, DIARY = /^\/(diary|日记)(?=\s|$)/i;
const PV = () => null, atOut = () => false, toSplit = async r => !!(r && r.chat && r.chat !== detail.id);
let picked = [];
const atInline = () => picked, atTo = atInline;
const act = async fn => fn();
let call = null;
const api = (path, body) => new Promise((ok, no) => { call = {path, body, ok, no, log: detail.log.slice()}; });
"""


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class MentionSendTests(unittest.TestCase):
    def test_mention_shows_first(self):
        code = (block("const ownSending =", "function userFiles(")
                + block("async function sendChat(){", "const DIARY = "))
        run(SEND_STUBS + code + r"""
(async () => {
  // 发出就先显示，接口还没回来
  detail = {id: "g", agent: "host", members: ["a"], log: []};
  picked = ["a"]; input.value = "帮我看看 "; chatPeople = ["p"]; pendingFiles = [{key: "k", name: "1.png", url: "blob:1"}];
  let p = sendChat(); await wait();
  assert.equal(call.path, "/api/chat/mention");
  assert.equal(call.log.length, 1);
  assert.deepEqual(call.log[0], {type: "user", text: "帮我看看", files: [{name: "1.png", url: "blob:1"}], to: ["a"], sending: true, at: call.log[0].at});
  assert.equal(input.value, "");
  // 推送先到：按文字换掉，只留一条
  const rec = {type: "user", id: "u-1", text: "帮我看看", to: ["a"]};
  const own = ownSending(detail.log, rec); assert.equal(own, 0); detail.log[own] = rec;
  call.ok({id: "u-1", rids: ["r"]}); await p;
  assert.deepEqual(detail.log, [rec]);

  // 没发出去：撤回，输入、文件、@ 的人都还原
  detail = {id: "g", agent: "host", members: ["a"], log: []};
  input.value = "再问一次"; chatPeople = ["p"]; pendingFiles = [{key: "k", name: "2.png", url: "blob:2"}]; chatRcpt = [];
  p = sendChat(); await wait();
  assert.equal(detail.log.length, 1);
  call.no(new Error("发不出去")); await p;
  assert.deepEqual(detail.log, []);
  assert.equal(input.value, "再问一次");
  assert.deepEqual(chatPeople, ["p"]);
  assert.deepEqual(pendingFiles.map(f => f.name), ["2.png"]);

  // 在成员的子对话里开口：记在另开的对话里，这边不留
  detail = {id: "sub", agent: "host", members: ["a"], log: []};
  input.value = "接着说"; pendingFiles = []; chatPeople = [];
  const src = detail;
  p = sendChat(); await wait();
  call.ok({id: "u-2", rids: [], chat: "new"}); await p;
  assert.deepEqual(src.log, []);
})().catch(e => { console.error(e); process.exit(1); });
""")

    def test_multi_shows_first(self):
        code = (block("const ownSending =", "function userFiles(")
                + block("async function mmSend(text,files){", "function includeMain("))
        run(SEND_STUBS + r"""
const mmChoices = new Map(), mmPending = new Set(), S = {me: "m"}, draft = {};
const mmKey = () => detail ? detail.id : "new", mmMachine = () => "m", mmAllowed = () => true, agentOf = () => null;
let targets = [];
const mmCurrentT = () => targets;
let reloads = 0; const reloadChat = async () => { reloads++; };
""" + code.replace("picked=inline.length?inline:mmCurrent()", "picked=inline.length?inline:mmCurrentT()") + r"""
(async () => {
  detail = {id: "t", log: []};
  targets = [{base: "claude", model: "a"}, {base: "codex", model: "b"}];
  input.value = "两位都说说"; pendingFiles = [];
  let p = mmSend("两位都说说", []); await wait();
  assert.equal(call.path, "/api/chat/multi");
  assert.equal(call.log.length, 1);
  assert.equal(call.log[0].sending, true); assert.equal(call.log[0].multi, true);
  assert.deepEqual(call.log[0].mm, targets);
  assert.equal(input.value, "");
  const rec = {type: "user", id: "u-9", text: "两位都说说", multi: true};
  detail.log[ownSending(detail.log, rec)] = rec;
  call.ok({id: "u-9", chats: ["s1", "s2"]}); await p;
  assert.deepEqual(detail.log, [rec]); assert.equal(reloads, 0);
  assert.equal(mmPending.size, 0);

  // 没发出去：撤回、还原
  input.value = "再来"; pendingFiles = [{key: "k", name: "f.txt"}];
  p = mmSend("再来", pendingFiles); await wait();
  assert.equal(detail.log.length, 2);
  call.no(new Error("不行")); await p;
  assert.deepEqual(detail.log, [rec]);
  assert.equal(input.value, "再来");
  assert.deepEqual(pendingFiles.map(f => f.name), ["f.txt"]);
  assert.equal(mmPending.size, 0);
})().catch(e => { console.error(e); process.exit(1); });
""")


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class NewChatSendingTests(unittest.TestCase):
    def test_button_spins_and_input_locked(self):
        code = block("let starting = false;", "const isReview =")
        run(r"""
const assert = require("node:assert/strict");
const ICON = {up: "UP"};
const cls = () => { const s = new Set(); return {toggle: (c, on) => on ? s.add(c) : s.delete(c), has: c => s.has(c)}; };
const btn = {innerHTML: "UP", classList: cls(), attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }};
const box = {classList: cls()};
const input = {value: "建个对话", readOnly: false, atEditor: {contentEditable: "plaintext-only"}};
const $ = s => ({".newchat .send": btn, ".newchat #input": input, "#input": input, "#box": box})[s];
let pendingFiles = [], seen = null, done;
const atBody = i => i.value, toast = () => {}, atFocus = () => {};
const startTemp0 = () => { seen = {html: btn.innerHTML, ro: input.readOnly, ce: input.atEditor.contentEditable, busy: box.classList.has("sending"), label: btn.attrs["aria-label"]};
  return new Promise((ok, no) => { done = {ok, no}; }); };
""" + code + r"""
(async () => {
  let p = startTemp();
  assert.deepEqual(seen, {html: '<span class="spin"></span>', ro: true, ce: "false", busy: true, label: "发送中"});
  assert.equal(input.value, "建个对话");                     // 输入保留到发出去
  await startTemp();                                          // 连点不再建一个
  done.no(new Error("x")); await p.catch(() => {});
  assert.equal(btn.innerHTML, "UP"); assert.equal(input.readOnly, false);
  assert.equal(input.atEditor.contentEditable, "plaintext-only"); assert.equal(box.classList.has("sending"), false);
  assert.equal(btn.attrs["aria-label"], "发送");
})().catch(e => { console.error(e); process.exit(1); });
""")


if __name__ == "__main__":
    unittest.main()
