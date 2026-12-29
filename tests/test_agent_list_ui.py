"""单个 Agent 的列表与普通对话共用分组、分叉和已完成逻辑。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class AgentListTests(unittest.TestCase):
    def test_sections_and_row_marks(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        code = html[html.index("function chatTree("):html.index("const joinedOf =")]
        script = r"""
const assert = require("node:assert/strict");
const ICON = {star:"★", chev:">", more:"..."}, SP = {chats:new Set()}, localStorage = {getItem:()=>null};
const esc = String, q = JSON.stringify, when = String, group = () => "今天";
const bgRun = () => false, agentOf = () => null, current = {}, agentSide = {on:"p"};
const pinned = {id:"p", title:"周报", pin:0, attention:"new", brief:"已整理"};
const child = {id:"k", title:"子对话", parent:"p", attention:"new", brief:"子摘要"};
const busy = {id:"b", title:"等待确认", busy:true, attention:"ask", brief:"旧摘要"};
const rows = [busy, {id:"end", title:"归档内容", archived:true}, child, pinned];
const list = chatSections(rows, "a");
assert.equal(list.match(/class="agent-pin"/g).length, 1);
assert.ok(list.indexOf("置顶") < list.indexOf("周报") && list.indexOf("周报") < list.indexOf("今天"));
assert.match(list, /class="mk star"/);  // 手机仍显示逐行星标
assert.match(list, /周报<\/span><span class="udot after"/);
assert.match(list, /class="isub"[^>]*><span class="udot"><\/span>已整理/);
assert.match(list, /子对话<\/span><span class="udot after"/);
assert.ok(list.includes("等你批准") && list.includes("已完成 1"));
assert.doesNotMatch(list, /子摘要<|旧摘要<|归档内容/);
showArchived = true;
assert.match(chatSections(rows, "a"), /归档内容/);
assert.doesNotMatch(chatSections([busy], "a"), /agent-pin|置顶/);
// 普通列表只比较分组标题，略过头像和渠道等内容。
chatItem = () => "";
const MORE = {}, hasMore = () => false, archCount = () => 0;
assert.doesNotMatch(chatSections([pinned]), /agent-pin/);
"""
        subprocess.run(["node", "-e", code + script], check=True, timeout=10)
