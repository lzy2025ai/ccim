"""中英翻译（#966）：译哪些、占位和校验、交给模型的内容、记录里的译文；不调用真实模型。"""
import asyncio
import json
import re
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ccim import dsh, oneshot, registry, translate
from ccim.platform import Logs, WebChannel
from ccim.session import Chat, Turn

EN = "I fixed it.\n\n```py\nx = 1\n\ny = 2\n```\n\nAll tests pass."


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        p = patch.object(registry, "HOME", self.dir.name)
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(dsh, "KEY", self.dir.name + "/api-key")      # 不碰这台电脑真的 Key
        p.start()
        self.addCleanup(p.stop)
        translate._done.clear()
        translate._fast.update(key=None, fails=0, until=0)
        self.asked = []

    def model(self, fn):
        async def ask(prompt, text):
            self.asked.append(text)
            await asyncio.sleep(0)
            return fn(text)
        p = patch.object(translate, "_ask", ask)
        p.start()
        self.addCleanup(p.stop)


class TextTests(Base):
    def test_settings(self):
        self.assertEqual(translate.settings(), {"on": False, "show": "zh", "bases": None})
        translate.save({"on": True})
        translate.save({"show": "both"})
        self.assertEqual(translate.settings(), {"on": True, "show": "both", "bases": None})
        with self.assertRaises(ValueError):
            translate.save({"show": "x"})

    async def test_only_some_bases(self):
        self.model(lambda t: "修好了。")
        translate.save({"on": True, "bases": ["codex", "kimi", "没有的"]})
        self.assertEqual(translate.settings()["bases"], ["codex", "kimi"])
        self.assertEqual([translate.on(None, b) for b in ("codex", "kimi", "claude")], [True, True, False])
        self.assertIsInstance(translate.said("改一下", "改一下", base="codex"), translate.Said)
        self.assertNotIsInstance(translate.said("改一下", "改一下", base="claude"), translate.Said)
        self.assertEqual(await translate.reply("Fixed it.", base="claude"), "Fixed it.")
        self.assertEqual(await translate.reply("Fixed it.", base="codex"), "修好了。")
        translate.save({"on": False})
        self.assertFalse(translate.on(None, "codex"))
        for v in ([], list(registry.BASES), None):        # 没单独选、全选了：全部，以后新加的底座也算
            translate.save({"on": True, "bases": v})
            self.assertIsNone(translate.settings()["bases"])
            self.assertTrue(translate.on(None, "claude"))

    def test_language(self):
        for t in ("帮我看下 a/b.py", "把按钮改成红色/蓝色", "修好main.py的报错"):
            self.assertTrue(translate.chinese(t), t)
        for t in ("fix it", "rename to 「保存」", "`中文`", "see /tmp/中文.md"[:9]):
            self.assertFalse(translate.chinese(t), t)
        for t in (EN, "Done.", "Renamed the button to 「保存」 and restarted the server"):
            self.assertTrue(translate.english(t), t)
        for t in ("我改了 session.py 的 inject 函数", "`git status`", "https://a.com/b", "#12", ""):
            self.assertFalse(translate.english(t), t)

    async def test_code_untouched(self):
        self.model(lambda t: t.replace("I fixed it.", "我修好了。").replace("All tests pass.", "测试全过了。"))
        self.assertEqual(await translate.to_zh(EN), "我修好了。\n\n```py\nx = 1\n\ny = 2\n```\n\n测试全过了。")
        self.assertNotIn("x = 1", self.asked[0])
        await translate.to_zh(EN)
        self.assertEqual(len(self.asked), 1)              # 译过的不再译

    async def test_bad_output_rejected(self):
        self.model(lambda t: "丢了代码")
        self.assertIsNone(await translate.to_zh(EN))
        self.assertEqual(len(self.asked), 2)              # 再试一次还不行就算了
        self.model(lambda t: "短")
        self.assertIsNone(await translate.to_zh("word " * 200))

    async def test_untranslated_echo_retried(self):
        out = ["这个文件里有几个函数？", "How many functions are in this file?"]
        self.model(lambda t: out.pop(0))
        self.assertEqual(await translate.to_en("这个文件里有几个函数？"), "How many functions are in this file?")
        self.model(lambda t: "Ask 王小明 to rename it to \"两数之和\"")
        self.assertIsNotNone(await translate.to_en("让王小明把那个函数的名字改成「两数之和」再提交一次"))
        self.model(lambda t: t)
        self.assertIsNone(await translate.to_zh("I restarted the server and all the tests pass now."))
        self.assertEqual(await translate.to_zh("LGTM"), "LGTM")

    async def test_context_without_code(self):
        code = "```py\n" + "SECRET = 1\n" * 200 + "```"
        self.assertEqual(translate.tail(f"I fixed it.\n\n{code}\n\nAll tests pass."), "I fixed it.\n\nAll tests pass.")
        self.assertEqual(translate.tail(f"Here it is:\n\n{code}"), "Here it is:")      # 结尾就是一大段代码，截 800 字会落在代码里
        self.assertEqual(translate.tail(None), "")
        self.assertEqual(len(translate.tail("word " * 500)), 800)
        prompts = []

        async def ask(prompt, text):
            prompts.append(prompt)
            return "Why?"
        with patch.object(translate, "_ask", ask):
            await translate.to_en("为什么", translate.tail(f"Here it is:\n\n{code}"))
        self.assertIn("Here it is:", prompts[0])
        self.assertNotIn("SECRET", prompts[0])

    async def test_long_split_keeps_order(self):
        self.model(lambda t: t.replace("para", "段"))
        text = "\n\n".join(f"para {i} " + "x" * 500 for i in range(20))
        self.assertEqual(await translate.to_zh(text), text.replace("para", "段"))
        self.assertGreater(len(self.asked), 2)

    async def test_many(self):
        self.model(lambda t: t.replace("Reading", "在读").replace("Running", "在跑"))
        self.assertEqual(await translate.many_zh(["Reading files", "Running tests"]), ["在读 files", "在跑 tests"])
        self.assertEqual(len(self.asked), 1)

    def test_both(self):
        zh = "修好了。\n\n```py\nx = 1\n```\n\n全过。"
        self.assertEqual(translate.both(EN, zh), "I fixed it.\n\n⋯\n\nAll tests pass.\n\n---\n\n" + zh)
        self.assertEqual(translate.both("```\nx\n```", "```\nx\n```"), "```\nx\n```")

    async def test_chinese_paragraphs_kept(self):
        """替用户写的中文稿子前后带着英文说明：只译英文，稿子不交出去、也不重复显示。"""
        text = "Here is the script for the next episode, ready to paste into the tool.\n\n建国：今天下雪了，咱去滑爬犁。\n\n英子：好啊。"
        self.assertTrue(translate.english(text))
        self.assertFalse(translate.english("改好了，用的是 Claude Code。\n\nOK\n\n都跑过了。"))
        self.model(lambda t: t.replace("Here is the script for the next episode, ready to paste into the tool.", "这是下一集的脚本，可以直接粘贴。"))
        zh = await translate.to_zh(text)
        self.assertEqual(zh, "这是下一集的脚本，可以直接粘贴。\n\n建国：今天下雪了，咱去滑爬犁。\n\n英子：好啊。")
        self.assertNotIn("建国", self.asked[0])
        self.assertEqual(translate.source(text, zh), text.split("\n\n")[0] + "\n\n⋯")

    async def test_names_kept(self):
        self.model(lambda t: "Give me the script for the next episode of 建国英子")
        self.assertIsNotNone(await translate.to_en("建国英子下一集脚本给我"))
        self.assertEqual(len(self.asked), 1)

    async def test_slow_one_raced(self):
        n = []

        async def ask(prompt, text):
            n.append(1)
            if len(n) == 1:
                await asyncio.sleep(30)
            return "Change it"
        with patch.object(translate, "_ask", ask), patch.object(translate, "SLOW_EN", 0.05):
            self.assertEqual(await asyncio.wait_for(translate.to_en("改一下"), 2), "Change it")
        self.assertEqual(len(n), 2)

        async def stuck(prompt, text):
            await asyncio.sleep(30)
        with patch.object(translate, "_ask", stuck), patch.object(translate, "SLOW_EN", 0.05), patch.object(translate, "WAIT_EN", 0.2):
            self.assertIsNone(await asyncio.wait_for(translate.to_en("改两下"), 2))

    async def test_reply_for_other_channels(self):
        self.model(lambda t: "修好了。")
        self.assertEqual(await translate.reply("Fixed it."), "Fixed it.")      # 没打开
        translate.save({"on": True})
        self.assertEqual(await translate.reply("Fixed it."), "修好了。")
        translate.save({"show": "both"})
        self.assertEqual(await translate.reply("Fixed it."), "Fixed it.\n\n---\n\n修好了。")
        self.assertEqual(await translate.reply("本来就是中文"), "本来就是中文")

    def test_said(self):
        self.assertIs(type(translate.said("改一下", "改一下")), str)      # 没打开
        translate.save({"on": True})
        for t in ("/compact 留重点", "fix it", ""):
            self.assertIs(type(translate.said(t, t)), str, t)
        s = translate.said("（说明）\n改一下\n\n用户发来了文件", "改一下")
        self.assertEqual(s, "（说明）\n改一下\n\n用户发来了文件")
        self.assertEqual(s.tr.put(s, "Change it"), translate.HEAD + "（说明）\nChange it\n\n用户发来了文件" + translate.NOTE)
        self.assertEqual(translate.strip(s.tr.put(s, "Change it")), "（说明）\nChange it\n\n用户发来了文件")


class Client:
    def __init__(self):
        self.got = []

    async def query(self, text):
        self.got.append(text)


class ChatTests(Base):
    def chat(self):
        translate.save({"on": True})
        c = object.__new__(Chat)
        self.marks, self.kept = [], {}
        c.b = SimpleNamespace(home="/x", entry={}, app_translate=lambda cid: None, saved=lambda cid: self.kept, save=lambda cid, **kw: self.kept.update(kw), channel=SimpleNamespace(translated=lambda *a: self.marks.append(a)))
        c.chat_id, c.told, c.stopping, c.skipping, c.as_fence = "w-1", "", False, False, None
        c.injecting, c.client, c.turn = asyncio.Lock(), Client(), Turn()
        c.turn.ready = 1
        return c

    async def test_model_gets_english(self):
        self.model(lambda t: "Change it")
        c = self.chat()
        s = translate.said("改一下", "改一下", "u-1")
        self.assertEqual(await c._to_model(s), translate.HEAD + "Change it" + translate.NOTE)
        self.assertEqual(self.marks, [("w-1", "u-1", {"wait": True}), ("w-1", "u-1", {"en": "Change it"})])
        self.assertEqual(await c._to_model("原样"), "原样")

    async def test_told_once_when_turned_off(self):
        self.model(lambda t: "Change it")
        c = self.chat()
        await c._to_model(translate.said("改一下", "改一下", "u-1"))
        self.assertEqual(await c._to_model("ok"), "ok")                    # 还开着：没有中文的照原样
        translate.save({"on": False})
        self.assertEqual(await c._to_model("/compact"), "/compact")
        self.assertEqual(await c._to_model("再改一下"), "再改一下" + translate.BACK)
        self.assertEqual(await c._to_model("还有"), "还有")                 # 只说一次
        self.assertEqual(translate.strip("再改一下" + translate.BACK), "再改一下")

    async def test_failure_sends_original(self):
        self.model(lambda t: None)
        c = self.chat()
        self.assertEqual(await c._to_model(translate.said("改一下", "改一下", "u-1")), "改一下")
        self.assertEqual(self.marks[-1][2], {"fail": True})

    async def test_followups_keep_order(self):
        async def ask(prompt, text):
            await asyncio.sleep(0.05 if "一" in text else 0)
            return "one" if "一" in text else "two"
        c = self.chat()
        with patch.object(translate, "_ask", ask):
            r = await asyncio.gather(c.inject(translate.said("第一", "第一")), c.inject(translate.said("第二", "第二")))
        self.assertEqual(r, [True, True])
        self.assertEqual([translate.strip(g) for g in c.client.got], ["one", "two"])
        self.assertEqual([p for p, _ in c.turn.unseen], ["第一", "第二"])

    async def test_followup_waits_for_first(self):
        self.model(lambda t: "Two")
        c = self.chat()
        c.turn.ready, c.turn.wording = None, True         # 第一句还在译
        job = asyncio.create_task(c.inject(translate.said("第二", "第二")))
        await asyncio.sleep(0.05)
        c.client.got.append("first")
        c.turn.ready = 1
        self.assertTrue(await asyncio.wait_for(job, 2))
        self.assertEqual([translate.strip(g) for g in c.client.got], ["first", "Two"])

    async def test_stop_or_end_while_translating(self):
        gate = asyncio.Event()

        async def ask(prompt, text):
            await gate.wait()
            return "Change it"
        with patch.object(translate, "_ask", ask):
            c = self.chat()
            job = asyncio.create_task(c.inject(translate.said("改一下", "改一下")))
            await asyncio.sleep(0.05)
            c.stopping = True
            self.assertTrue(await asyncio.wait_for(job, 2))      # 停了：这条跟着停，不会之后又冒出来
            self.assertEqual(c.client.got, [])
            c = self.chat()
            job = asyncio.create_task(c.inject(translate.said("改二下", "改二下")))
            await asyncio.sleep(0.05)
            c.turn = None
            gate.set()
            self.assertFalse(await asyncio.wait_for(job, 2))     # 这一轮正常做完了：排到下一轮
            self.assertEqual(c.client.got, [])

    async def test_said_batched(self):
        self.model(lambda t: t.replace("Reading", "在读").replace("Running", "在跑"))
        c, t = self.chat(), Turn()
        t.say("Reading files")
        t.say("Running tests")
        t.say("已经是中文")
        c._read_said(t)
        await t.reading
        self.assertEqual(t.zh, {"Reading files": "在读 files", "Running tests": "在跑 tests"})
        c._read_said(t)
        self.assertEqual(len(self.asked), 1)


class FastTests(Base):
    """填了 DeepSeek 的 Key 先用它，不行退回 haiku（self.asked 是交给 haiku 的）。"""

    def fast(self, fn):
        Path(dsh.KEY).write_text("sk-secret")
        self.sent = []

        def post(key, ask, text, wait):
            self.sent.append((key, text))
            return fn(text)
        p = patch.object(translate, "_post", post)
        p.start()
        self.addCleanup(p.stop)
        self.model(lambda t: "haiku 译的")

    def boom(self, e):
        def fn(text):
            raise e
        return fn

    async def test_used_when_key_set(self):
        self.fast(lambda t: t.replace("I fixed it.", "我修好了。").replace("All tests pass.", "测试全过了。"))
        self.assertEqual(await translate.to_zh(EN), "我修好了。\n\n```py\nx = 1\n\ny = 2\n```\n\n测试全过了。")
        self.assertEqual((len(self.sent), self.sent[0][0], self.asked), (1, "sk-secret", []))
        self.assertNotIn("x = 1", self.sent[0][1])

    async def test_no_key(self):
        self.fast(lambda t: "不该用到")
        Path(dsh.KEY).unlink()
        self.assertEqual(await translate.to_zh("Fixed it."), "haiku 译的")
        self.assertEqual(self.sent, [])

    async def test_guest_uses_it_too(self):
        self.fast(lambda t: "修好了。")
        with patch.object(translate, "settings", lambda acct=None: {"on": acct == "g", "show": "zh", "bases": None}):
            self.assertEqual(await translate.reply("Fixed it.", "g"), "修好了。")
        self.assertEqual((len(self.sent), self.asked), (1, []))

    async def test_errors_fall_back(self):
        for e in (oneshot.Refused(401), oneshot.Refused(402), oneshot.Refused(429), OSError("x"),
                  ValueError("Invalid header value b'Bearer sk-secret'")):
            translate._done.clear()
            translate._fast.update(fails=0, until=0)
            self.fast(self.boom(e))
            with self.assertLogs("ccim.translate") as logs:
                self.assertEqual(await translate.to_zh("Fixed it."), "haiku 译的")
            self.assertNotIn("sk-secret", "".join(logs.output))
            self.assertEqual(len(self.sent), 1)

    async def test_bad_output_falls_back(self):
        for out in (None, "短", "word " * 100):        # 没按格式给、太短、没译
            translate._done.clear()
            self.fast(lambda t: out)
            self.model(lambda t: "字" * 200)
            self.assertEqual(await translate.to_zh("word " * 100), "字" * 200)
            self.assertEqual(len(self.sent), 1)

    async def test_timeout_does_not_block(self):
        self.fast(lambda t: time.sleep(0.6))
        ticks = []

        async def tick():
            while True:
                ticks.append(1)
                await asyncio.sleep(0.01)
        job = asyncio.create_task(tick())
        with patch.object(translate, "FAST_WAIT", 0.2):
            at = time.monotonic()
            self.assertEqual(await translate.to_zh("Fixed it."), "haiku 译的")
            self.assertLess(time.monotonic() - at, 0.5)
        job.cancel()
        self.assertGreater(len(ticks), 5)

    async def test_rests_after_failures(self):
        self.fast(self.boom(oneshot.Refused(402)))
        for i in range(translate.FAST_FAILS + 2):
            self.assertEqual(await translate.to_zh(f"Fixed {i} things."), "haiku 译的")
        self.assertEqual(len(self.sent), translate.FAST_FAILS)
        Path(dsh.KEY).write_text("sk-new")                 # 换了 Key 马上重新用
        await translate.to_zh("Fixed more things.")
        self.assertEqual(self.sent[-1][0], "sk-new")
        self.assertEqual(translate._fast["fails"], 1)
        translate._fast.update(fails=translate.FAST_FAILS, until=time.monotonic() - 1)      # 停用时间到了再试，成了就清零
        self.fast(lambda t: "修好了。")
        Path(dsh.KEY).write_text("sk-new")
        self.assertEqual(await translate.to_zh("Fixed the last one."), "修好了。")
        self.assertEqual(translate._fast["fails"], 0)

    def test_request(self):
        """请求的样子、空行不断时按时间停下、出错只带状态码。"""
        made = []

        class Conn:
            status, chunks = 200, []

            def __init__(self, host, timeout, context):
                self.host, self.left = host, list(Conn.chunks)
                made.append(self)

            def request(self, method, path, headers, body):
                self.headers, self.body = headers, json.loads(body)

            def getresponse(self):
                return self

            def read1(self, n):
                if self.left is None:
                    return b"\n"
                return self.left.pop(0) if self.left else b""

            def close(self):
                self.closed = True
        ok = json.dumps({"choices": [{"message": {"content": "<out>修好了。</out>"}}]}).encode()
        with patch.object(oneshot.http.client, "HTTPSConnection", Conn):
            Conn.chunks = [b"\n\n", ok[:20], ok[20:]]
            self.assertEqual(translate._post("k", "ask", "Fixed it.", 2), "修好了。")
            c = made[-1]
            self.assertEqual((c.host, c.body["model"], c.body["thinking"]), ("api.deepseek.com", "deepseek-flash", {"type": "disabled"}))
            self.assertEqual(c.headers["Authorization"], "Bearer k")
            with patch.object(Conn, "getresponse", lambda self: setattr(self, "left", None) or self), self.assertRaises(TimeoutError):
                translate._post("k", "ask", "Fixed it.", 0.05)
            Conn.status = 402
            with self.assertRaises(oneshot.Refused) as r:
                translate._post("k", "ask", "Fixed it.", 2)
            self.assertEqual(r.exception.args, (402,))
            self.assertTrue(all(c.closed for c in made))


class LogTests(Base):
    async def test_answer_translated_later(self):
        translate.save({"on": True})
        ch = object.__new__(WebChannel)
        out = []
        ch.logs, ch.reading, ch.shown_in = Logs(self.dir.name + "/web"), set(), lambda c: c
        ch._emit = lambda c, r: out.append(r)
        self.model(lambda t: t.replace("Reading", "在读").replace("Done", "好了"))
        ch.logs.append("w", {"type": "user", "id": "u-1", "text": "改一下"})
        rec = ch.logs.append("w", {"type": "answer", "tid": "a-1", "text": "Done", "tr": {"wait": True},
                                   "said": [[0, "Reading files"], [1, "Done"]]})
        ch.translated("w", "u-1", {"wait": True})
        self.assertNotIn("tr", ch.logs.read("w")[0])          # 正在译只告诉网页，重启后不会一直转圈
        ch.translated("w", "u-1", {"en": "Change it"})
        ch._read_zh("w", rec)
        await asyncio.gather(*ch.reading)
        rows = ch.logs.read("w")
        self.assertEqual([r["type"] for r in rows], ["user", "answer"])
        self.assertEqual(rows[0]["tr"], {"en": "Change it"})
        self.assertEqual(rows[1]["tr"], {"zh": "好了", "said": ["在读 files", None]})
        self.assertEqual((rows[1]["text"], out[-1]["type"], out[-1]["of"]), ("Done", "tr", "a-1"))
        ch.logs.replace("w", ch.logs.read("w")[:1])                          # 退回之后译文还在留下的那条上
        self.assertEqual(ch.logs.read("w")[0]["tr"], {"en": "Change it"})


class PageTests(unittest.TestCase):
    def test_pairs(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")
        src = html[html.index("const trCfg ="):html.index("const trWaiting =")]
        script = r"""
const assert=require("node:assert/strict"); let S={global:{translate:{show:"zh"}}}, detail={base:"claude"}; const md=t=>`<${t}>`;
""" + src + r"""
const en="Fixed.\n\n```py\na\n\nb\n```\n\nPass.", zh="修好了。\n\n```py\na\n\nb\n```\n\n通过。";
assert.equal(trSrc(en,zh),"Fixed.\n\n⋯\n\nPass."); assert.equal(trSrc("Hi\n\n稿子\n\n```\nx\n\ny","你好\n\n稿子"),"Hi\n\n⋯");
const r={type:"answer",text:en,tr:{zh}};
assert.equal(trMd(en,zh),`<${zh}>`); assert.equal(trMd(en,null,true),`<${en}>`); assert.equal(shownText(r),zh);
S.global.translate={on:true,show:"both"};
assert.equal(trMd(en,null,true),`<div class="tr-src"><${en}></div>`); assert.equal(trMd(en,null),`<${en}>`);
assert.equal(trMd(en,zh),`<div class="tr-src"><Fixed.\n\n⋯\n\nPass.></div><div class="tr-zh"><${zh}></div>`);
assert.equal(shownText(r),"Fixed.\n\n⋯\n\nPass.\n\n---\n\n"+zh); assert.equal(plainOf({...r,trRaw:true}),en);
assert.ok(trLive("I fixed it")); assert.ok(!trLive("我改了 session.py 的 inject"));
S.global.translate.bases=["codex"]; assert.ok(!trLive("I fixed it")); detail.base="codex"; assert.ok(trLive("I fixed it"));
"""
        subprocess.run(["node", "-e", script], check=True, timeout=10)


if __name__ == "__main__":
    unittest.main()
