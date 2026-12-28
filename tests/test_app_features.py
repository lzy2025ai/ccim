"""应用里的新功能默认关（#982）：页面和后台的判断；对话页多了入口、又没写判断的，这里不过。"""
import re
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from ccim import appconn, slash
from tests import contract
from tests.contract_env import BASE, PlatformCase

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "ccim/web.html").read_text(encoding="utf-8")

# 定规则时应用里就能见到的入口（画它的函数 → 点了调的函数、按钮上的字）。以后新加的不要往这里填：
# 在 web.html 的 APP_FEATURES 登记一个名字，画入口的那一行用 appHas("名字") 判断；明确不给应用用的写 !EMBED。
# 只是改名、挪位置、把已有入口拆开的，才改这里。
OLD = {
    "drawChat": "appDirPick appWhoMenu chatAt chatEffort chatModel chatPerm ctxPop embedAdd headMenu linkBack pickFiles pickKbs saveAsAgent tocBtn toggleInput 保存为 知识库",
    "msgActs": "copyMsg quoteMain quoteMsg rewindAt saveToKb 复制 存到知识库 引用 引用到主对话 退回到这里",
    "mentionActs": "copyMsg editChapter mentionFork quoteMain quoteMsg stopMention 停下 分叉 单独聊 复制 引用 引用到主对话 标为章节",
    "msgMore": "myStar spTodoMsg 取消",
    "msgMoreBtn": "msgMore",
    "trBtn": "trFlip",
    "embedAdd": "file kb",
    "pickFiles": "file media",
    "selTool": "侧边对话 存到知识库 引用",
    "ctxPop": "",
    "chatPerm": "",
    "chatModel": "",
    "chatEffort": "",
    "chatAt": "",
    "changesHtml": "chgToggle turnDiff turnRevert wsOpen 撤销这一轮的改动 看改动",
    "drawPending": "dropPending",
    "drawKbRow": "unmountKb unmountKbDir",
    "drawQuotes": "dropQuote",
    "micInner": "voiceCancel voicePolishNow voiceStart voiceStop voiceSwap 整理",
    "liveHtml": "",
    "extNotice": "",
    "groupPanel": "editNote memPick pullMenu removeMember removePerson toggleGroup 拉人 移出 退出",
    "drawComposerState": "",
    "appBarDraw": "appHistory appNew 新对话",
    "appTabsDraw": "",
    "appTabMenu": "",
    "drawAppHistory": "已完成 网页",
    "appHistMenu": "del done hide pin",
    "appWhoMenu": "",
    "appHint": "appHintOff appPickAgent",
    "appSetup": "closeDialog 取消 用这个",
    "appWhoDraw": "",
}


def body(name):
    m = re.search(rf"\n(?:async )?function {name}\(.*?(?=\n(?:async )?function |\nconst |\nlet |\n// )", HTML, re.S)
    assert m, f"web.html 里没有 {name} 了：改了名就把这里的也改掉"
    return m.group(0)


def entries(code):
    """这段代码画的入口；同一行写了判断的不算。"""
    out = set()
    for line in code.splitlines():
        if re.search(r"appHas\(|!EMBED", line):
            continue
        out |= set(re.findall(r'onclick="(?:return )?([A-Za-z_]\w*)\(', line)) | set(re.findall(r'data-k="([\w-]+)"', line)) | set(re.findall(r'\bit\("(\w+)"', line))
        out |= set(re.findall(r"`([a-z]\w+)\(\$\{", line)) | set(re.findall(r"<button[^>]*>(?:\$\{[^}]*\})?([一-鿿]{2,})", line))
    return out


class EntryTests(unittest.TestCase):
    def test_new_entry_needs_a_switch(self):
        for name, old in OLD.items():
            new = entries(body(name)) - set(old.split())
            self.assertFalse(new, f"{name} 里多了入口 {sorted(new)}：应用里默认不能出现，照 OLD 上面写的做")

    def test_new_commands(self):
        """输入 / 时列的命令应用里也有：新加的同样要判断（见 OLD 上面）。"""
        table = HTML[HTML.index("const SLASH = ["):]
        cmds = set(re.findall(r'^  \[(?:"(/\w+)"|TEMP_CMD)', table[:table.index("\n];")], re.M)) - {""}
        self.assertEqual(cmds - {"/worktree", "/queue", "/diary", "/todo", "/stop", "/skip", "/status", "/usage", "/model", "/effort", "/cn2en", "/review"}, set())
        self.assertEqual({n for n, _, _ in slash.BUILTIN} - {"compact", "context", "clear", "recap", "goal", "init", "security-review", "insights"}, set())

    def test_finds_new_ones(self):
        """核对的办法自己要管用。"""
        self.assertEqual(entries('x = `<button class="chip" onclick="shareIt(event)">${ICON.x}分享</button>`;'), {"shareIt", "分享"})
        self.assertEqual(entries('${appHas("share") ? `<button onclick="shareIt(event)">分享</button>` : ""}\nif (!EMBED_APP) btns.push(`<button onclick="a()">`);'), set())

    def test_used_names_are_listed(self):
        """登记的名字页面和后台不重复，写进了文档；用到的都登记了。"""
        page = set(re.findall(r"^\s*(\w+):", HTML[HTML.index("const APP_FEATURES = {"):].split("}", 1)[0], re.M))
        doc = (ROOT / "docs/应用接入.md").read_text(encoding="utf-8")
        self.assertEqual(page & set(appconn.FEATURES), set())
        for n in page | set(appconn.FEATURES):
            self.assertTrue(f"`{n}`" in doc, f"文档没写 {n}")
        self.assertEqual(set(re.findall(r'appHas\("(\w+)"\)', re.sub(r"//.*", "", HTML))) - page, set())
        self.assertEqual(contract.load("embed.json")["caps"], ["kb", "send", "who", *sorted(page)])


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class PageTests(unittest.TestCase):
    def test_page(self):
        """没声明的不出现，声明了才有；网页里照常；没登记的名字直接报错。声明跟着新对话带给后台。"""
        def cut(a, b):
            i = HTML.index(a)
            return HTML[i:HTML.index(b, i)]
        code = cut("function appHas(", "// 来源核对过以后") + cut("function appCfg(){", "function appAt(")
        js = """
const assert = require("node:assert/strict"), APP_FEATURES = {share: "分享"}, location = {search: ""}, made = [];
let EMBED_APP = true, APP = {init: {app: "notes", name: "笔记"}, pick: undefined};
const appBases = () => [], api = async (p, b) => { made.push(b.temp.app); return {id: "w-1"}; }, appDrawsWho = () => false, appBound = () => null;
""" + code + """
(async () => {
  assert.equal(appHas("share"), false); await appCreate();
  for (const bad of ["share", {share: true}, [1, null]]) { APP.init.features = bad; assert.equal(appHas("share"), false); }
  APP.init.features = ["share", "later"]; assert.equal(appHas("share"), true); await appCreate();
  EMBED_APP = false; APP.init = null; assert.equal(appHas("share"), true); assert.throws(() => appHas("none"));
  assert.deepEqual(made, [{id: "notes", name: "笔记"}, {id: "notes", name: "笔记", features: ["share", "later"]}]);
})().catch(e => { console.error(e); process.exit(1); });
"""
        p = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=10)
        self.assertEqual(p.returncode, 0, p.stderr)


class ServerTests(PlatformCase):
    def test_wants(self):
        """后台改行为的功能：网页对话照常；应用开的要声明，@ 的成员、分叉跟着它。"""
        with patch.dict(appconn.FEATURES, {"share": "分享"}):
            self.assertEqual(self.api("GET", "/api/appconn/info?app=demo")[1]["features"], ["share"])
            new = lambda **t: self.api("POST", "/api/chat/new", {"temp": {"base": BASE, **t}})[1]["id"]
            app = {"id": "demo", "name": "示例"}
            web, off, on = new(), new(app=app), new(app={**app, "features": ["share", "Bad Name", 3, "share"]})
            chats = self.pf.chats()
            self.assertEqual(chats[on]["temp"]["app"], {**app, "features": ["share"]})
            self.assertEqual(chats[off]["temp"]["app"], app)
            chats["sub"], chats["fork"], chats["task"] = {"mention_of": on}, {"parent": off}, {"bg_task": True}
            self.assertEqual([appconn.wants(chats, c, "share") for c in (web, off, on, "sub", "fork", "task")], [True, False, True, True, False, False])
            with self.assertRaises(KeyError):
                appconn.wants(chats, on, "none")


if __name__ == "__main__":
    unittest.main()
