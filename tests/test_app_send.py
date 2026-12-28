"""应用交来的文字直接发（#949）：什么时候发、什么时候只放进输入框，等对话打开、不重复、不发错对话。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class AppSendTests(unittest.TestCase):
    def test_insert_send(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")

        def block(start, end):
            i = html.index(start)
            return html[i:html.index(end, i)]

        self.assertIn('appSay("ready", {version: 2, caps: ["kb", "send", "who", ...Object.keys(APP_FEATURES)]})', html)
        code = block("const appSettled =", "async function appKb(") + block("async function appNew(one){", "function appRoute(")
        script = r"""
const assert = require("node:assert/strict");
let now = 0;
Date.now = () => now;
const real = setTimeout, wait = () => new Promise(r => real(r, 5));
global.setTimeout = (f, ms) => real(() => { now += ms; f(); }, 0);
const APP = {ins: [], making: 0, sent: null, chat: "a"};
let booted = false, STALE = null, starting = false, detail = null, input = {value: ""}, quotes = [], pendingFiles = [], chatRefs = [], VOICE = {on: ""};
const $ = () => input, quoteList = () => quotes, addQuote = t => quotes.push(t), toast = () => {}, loadState = async () => {};
const pocketFill = t => { input.value = t; };
const sent = [];
async function sendChat(){ const t = input.value; input.value = ""; sent.push(detail.id + ":" + t); await null; }
let made = null;
const appCreate = () => new Promise((ok, no) => { made = {ok, no}; });
function appShow(id){ APP.sent = null; APP.chat = id; }      // 页面随后才取到新对话
""" + code + r"""
const ask = (text, more) => appInsert({as: "text", text, send: true, ...more});
(async () => {
  // 页面还没好：先存着，应用重发了一遍也只发一次
  ask("问题一"); ask("问题一");
  await wait(); assert.deepEqual(sent, []);
  booted = true; detail = {id: "a"};
  await wait(); await wait();
  assert.deepEqual(sent.splice(0), ["a:问题一"]);
  assert.equal(input.value, "");

  // 5 秒后问同一句是又问了一次；不同的问题各发各的
  now += 6000; ask("问题一"); ask("问题二"); await wait();
  assert.deepEqual(sent.splice(0), ["a:问题一", "a:问题二"]);

  // 有没发的内容：不替他发
  now += 6000; input.value = "草稿"; ask("问题三"); await wait();
  assert.deepEqual(sent, []); assert.equal(input.value, "草稿\n问题三");
  input.value = ""; now += 6000;
  for (const set of [v => quotes = v ? ["引用"] : [], v => pendingFiles = v ? [{}] : [], v => VOICE = {on: v ? "input" : ""}]) {
    set(true); ask("问题四"); await wait(); assert.deepEqual(sent, []); assert.equal(input.value, "问题四");
    set(false); input.value = ""; now += 6000;
  }

  // 不带 send、send 不是 true 的照旧只放进去；没有 as 的放进引用
  appInsert({as: "text", text: "只放"}); appInsert({as: "text", text: "也只放", send: "true"}); await wait();
  assert.equal(input.value, "只放\n也只放"); input.value = "";
  appInsert({text: "正文", label: "笔记", send: true}); await wait();
  assert.deepEqual([sent.length, quotes], [0, ["笔记\n正文"]]); quotes = [];

  // 先开新对话再问：等新对话打开，不发到原来的对话里
  let p = appNew(); ask("问题五"); await wait(); assert.deepEqual(sent, []);
  made.ok("b"); await p; await wait(); assert.deepEqual(sent, []);
  detail = {id: "b"}; await wait(); await wait();
  assert.deepEqual(sent.splice(0), ["b:问题五"]);

  // 新对话没开成：放进输入框，由用户决定
  p = appNew(); ask("问题六"); made.no(new Error("x")); await p; await wait(); await wait();
  assert.deepEqual(sent, []); assert.equal(input.value, "问题六");
})().catch(e => { console.error(e); process.exit(1); });
"""
        p = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)


if __name__ == "__main__":
    unittest.main()
