"""新对话页 @ 了谁、谁是群主，列表归属和图标（#1124）。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class FirstAtHostUITests(unittest.TestCase):
    def test_host(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")

        def block(start, end):
            i = html.index(start)
            return html[i:html.index(end, i)]

        code = (block("function atLead(", "function toggleAt(") + block("const newTo =", "async function startReviewWith(")
                + block("function newCfg(", "function drawNewCfg(") + block("const joinedOf =", "function renderChatList(")
                + block("function chatIcon(", "// ---- 回复里写到的文件路径"))
        script = r"""
const assert = require("node:assert/strict");
let i = {value: "", atTags: []}, detail = null, chatRcpt = [], mm = [], calls = [];
let draft = {base: "claude", model: "opus", effort: "", dir: "/w", machine: "m"};
const seal = a => a.id, S = {me: "m", machine_info: {}, global: {}, defaults: {claude: ["sonnet", "high"]}}, $ = () => i, mmCurrent = () => mm;
const AG = {a: {id: "a", base: "codex", model: "gpt", defaults: {effort: "low"}}, b: {id: "b"}, far: {id: "far"}};
const agentOf = id => AG[id], ownerOf = id => id === "far" ? "other" : "m", act = f => f();
const api = async (path, body, m) => { calls.push([path, body, m]); return {id: "w-1"}; };
const baseLogo = b => b === "odd" ? "" : `<img ${b}>`;
const at = (...ids) => { let v = ""; i.atTags = ids.map(id => { const t = {id, pos: v.length, label: "@" + id, ...(id.startsWith("temp:") ? {target: {}} : {})}; v += t.label + " "; return t; }); i.value = v + "你好"; };
(async () => {
  at(); assert.equal(newHost(), null); assert.deepEqual([newCfg().base, newCfg().model], ["claude", "sonnet"]);
  at("a"); assert.equal(newHost(), "a");
  assert.deepEqual([newCfg().base, newCfg().model, newCfg().effort, newCfg().many], ["codex", "gpt", "low", false]);
  assert.equal(newCfg().cfg.model, "");                        // 给底座选的模型不算到它头上
  newCfg().cfg.effort = "high";
  await newHosted(["a"], "m");
  assert.deepEqual(calls, [["/api/chat/new", {agent: "a", members: [], via: "chats", temp: {dir: "/w"}}, "m"],
                           ["/api/chat/set", {id: "w-1", key: "effort", value: "high"}, "m"]]);
  calls = []; at("b", "a"); assert.equal(newHost(), "b"); assert.equal(newCfg().many, true);   // 先 @ 的是群主
  await newHosted(["far", "a"], "other");
  assert.deepEqual(calls, [["/api/chat/new", {agent: "far", members: ["a"], via: "chats"}, "other"]]);   // 目录是这台的，带不过去
  at("temp:x", "a"); assert.equal(newHost(), "a");
  at("temp:x"); assert.equal(newHost(), null);
  at("a", "__main__"); assert.equal(newHost(), null);          // 同时 @ 了底座：还是临时对话
  at("a"); detail = {}; assert.equal(newHost(), null);

  assert.deepEqual([{}, {agent: "a"}, {agent: "a", via_chats: true}, {agent: "a", people_role: "in"}].map(inChats), [true, false, true, true]);
  assert.match(chatIcon({base: "codex"}), /<img codex>/);
  assert.equal(atFirst({at_first: "a"}).id, "a");
  for (const c of [null, {}, {at_first: "gone"}, {agent: "b", at_first: "a"}]) assert.equal(atFirst(c), null);
  for (const c of [null, {}, {base: "odd"}]) assert.match(chatIcon(c), /<svg/);
})().catch(e => { console.error(e); process.exit(1); });
"""
        r = subprocess.run(["node", "-e", code + script], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
