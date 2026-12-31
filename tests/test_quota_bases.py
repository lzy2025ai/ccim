"""任务面板额度卡按底座切换（#1041）：dsh 每轮用量、各底座额度、DeepSeek 余额、网页上的卡片。"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ccim import dsh, usage

HTML = os.path.join(os.path.dirname(__file__), "..", "ccim", "web.html")


class DshUsageTests(unittest.TestCase):
    def test_session_tokens_and_turn_usage(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(dsh, "ROOT", tmp):
            self.assertIsNone(dsh.session_tokens("session-1"))
            d = os.path.join(tmp, "home", "storages", "session_projcache", "sessions")
            os.makedirs(d)
            with open(os.path.join(d, "session-1.json"), "w") as f:
                json.dump({"record": {"rows": {"tokenUsage": {"val": {"totals": {
                    "uncachedInputTokens": 100, "outputTokens": 20, "cacheReadTokens": 900, "cacheWriteTokens": 5}}}}}}, f)
            self.assertEqual(dsh.session_tokens("session-1"), (125, 900))
        self.assertEqual(dsh.turn_usage((0, 0), (125, 900)), [125, 900])
        self.assertEqual(dsh.turn_usage((100, 800), (125, 900)), [25, 100])
        self.assertIsNone(dsh.turn_usage(None, (125, 900)))      # 开始前没读到
        self.assertIsNone(dsh.turn_usage((0, 0), None))           # 结束后没读到
        self.assertIsNone(dsh.turn_usage((200, 0), (125, 900)))   # 变小了


class FakeConn:
    status, body = 200, b""

    def __init__(self, *a, **k):
        pass

    def request(self, method, path, headers=None):
        FakeConn.seen = (method, path, headers)

    def getresponse(self):
        return self

    def read(self):
        return FakeConn.body

    def close(self):
        pass


class BalanceTests(unittest.TestCase):
    def fetch(self, status, body):
        FakeConn.status, FakeConn.body = status, json.dumps(body).encode()
        with patch("http.client.HTTPSConnection", FakeConn):
            return usage._fetch_balance("sk-test")

    def test_fetch_balance(self):
        got = self.fetch(200, {"is_available": True, "balance_infos": [
            {"currency": "USD", "total_balance": "1.00"}, {"currency": "CNY", "total_balance": "23.50"}]})
        self.assertEqual((got["balance"], got["currency"]), ("23.50", "CNY"))
        self.assertEqual(FakeConn.seen[:2], ("GET", "/user/balance"))
        self.assertEqual(self.fetch(200, {"balance_infos": [{"currency": "USD", "total_balance": "2.10"}]})["currency"], "USD")
        self.assertEqual(self.fetch(200, {"balance_infos": [{"currency": "CNY", "total_balance": "-0.00"}]})["balance"], "0.00")
        self.assertEqual(self.fetch(200, {"balance_infos": [{"currency": "CNY", "total_balance": "5"}]})["balance"], "5.00")
        self.assertIsNone(self.fetch(401, {}))
        self.assertIsNone(self.fetch(200, {"balance_infos": []}))

    def test_quotas_without_key_or_data(self):
        with patch.object(usage, "cached", return_value=None), patch.object(usage, "_codex_cached", return_value=None), \
                patch("ccim.dsh.read_key", return_value=None):
            self.assertEqual(usage.quotas(), {})
        rate = {"windows": {"five_hour": {"utilization": .4, "resetsAt": 1}}, "at": 1}
        with patch.object(usage, "cached", return_value=rate), patch.object(usage, "_codex_cached", return_value=None), \
                patch.object(usage, "dsh_balance", return_value={}):
            self.assertEqual(usage.quotas(), {"claude": rate, "dsh": {}})


def card(stats, pick=None):
    """取 web.html 里额度卡的几个函数，在 node 里跑。"""
    with open(HTML, encoding="utf8") as f:
        src = f.read()
    m = re.search(r"^const BASE = .*?;$", src, re.M).group(0)
    part = src[src.index("let quotaBase = "):src.index("function pickQuotaBase(")]
    tok = re.search(r"^function tokParts\(.*?^}$|^const tokParts = .*?;$", src, re.M | re.S).group(0)
    js = f"""{m}
const WEEKDAY = "日一二三四五六";
const esc = s => String(s).replace(/[&<>"]/g, c => ({{"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}})[c]);
const baseLogo = b => `<img class="blogo" data-b="${{b}}">`;
{tok}
const tokBig = n => {{ const [v, u] = tokParts(n); return `${{v}}${{u ? `<small>${{u}}</small>` : ""}}`; }};
{part}
{f"quotaBase = {json.dumps(pick)};" if pick else ""}
console.log(quotaCard({json.dumps(stats)}));"""
    return subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout


@unittest.skipUnless(shutil.which("node"), "没有 node")
class QuotaCardTests(unittest.TestCase):
    SOON = 4102444800      # 2100 年，一直没到刷新时间

    def stats(self):
        win = lambda u: {"utilization": u, "resetsAt": self.SOON}
        return {"quotas": {"claude": {"windows": {"five_hour": win(.48), "seven_day": win(.6)}, "at": 2},
                           "codex": {"windows": {"five_hour": win(.12)}, "at": 1},
                           "dsh": {"balance": "23.50", "currency": "CNY", "at": 3}},
                "base_tokens": {"claude": 5_000_000, "codex": 0, "dsh": 1_100_000, "kimi": 2_400_000}}

    def test_default_claude_with_icons(self):
        out = card(self.stats())
        self.assertIn('id="kpi-quota"', out)
        self.assertIn("48%", out)
        self.assertIn("60%", out)
        self.assertIn("刷新", out)
        icons = re.findall(r'data-b="(\w+)"', out)
        self.assertEqual(icons, ["claude", "codex"])          # 暂时只放 Claude Code 和 Codex
        self.assertRegex(out, r'class="on" onclick="pickQuotaBase\(\'claude\'\)"')

    def test_codex_missing_window_keeps_row(self):
        out = card(self.stats(), "codex")
        self.assertIn("12%", out)
        self.assertEqual(out.count('class="r'), 2)            # 两档都在，高度不跳
        self.assertIn('<div class="r off"><span>本周</span><em></em><b>—</b>', out)
        st = {"quotas": {"claude": self.stats()["quotas"]["claude"]}, "base_tokens": {"codex": 100}}
        out = card(st, "codex")                               # 只有 Token、没有额度：两行都置灰
        self.assertEqual(out.count('class="r off"'), 2)

    def test_single_base_hides_icons_and_empty_hides_card(self):
        st = {"quota": {"windows": {"five_hour": {"utilization": .1, "resetsAt": self.SOON}}, "at": 1}}
        out = card(st)                     # 没升级的电脑只给 quota
        self.assertIn("10%", out)
        self.assertNotIn("qbases", out)
        self.assertEqual(card({"base_tokens": {"claude": 10}}).strip(), "")


    def test_when_next_week(self):
        with open(HTML, encoding="utf8") as f:
            src = f.read()
        fn = src[src.index("function quotaWhen(ts){"):src.index("const QUOTA_BASES")]
        js = f"""const WEEKDAY = "日一二三四五六";
{fn}
const at = (d, h) => {{ const x = new Date(2026, 11, d, h, 5); return x.getTime() / 1000; }};
const RealDate = Date;
globalThis.Date = class extends RealDate {{ constructor(...a) {{ super(...(a.length ? a : [2026, 11, 31, 9, 0])); }} }};
console.log([at(31, 18), at(32, 9), at(33, 9), at(37, 9)].map(quotaWhen).join("|"));"""
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(out, "18:05|明天 9:05|周六 9:05|下周三 9:05")    # 今天 12 月 31 日周四


if __name__ == "__main__":
    unittest.main()
