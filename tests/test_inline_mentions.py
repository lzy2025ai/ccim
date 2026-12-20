"""行内 @ 使用已有收件人标签，增删只影响选中范围。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class InlineMentionTests(unittest.TestCase):
    def test_chips_and_recipient_ids(self):
        html = (Path(__file__).resolve().parents[1] / "ccim/web.html").read_text(encoding="utf-8")

        def block(start, end):
            i = html.index(start)
            return html[i:html.index(end, i)]

        code = (block("function atChip(", "function liveOf(")
                + block("function editAtRange(", "function removeAtTag(")
                + block("function atBody(", "function atRestore("))
        script = r"""
const assert = require("node:assert/strict");
const agentOf = id => ({name: "同名", id}), seal = a => '<span class="seal">' + a.id + '</span>';
const esc = s => s, ICON = {x:"×"}, syncAt = () => {};
const i = {value:"原文", atTags:[], setRangeText(s,a,b){this.value=this.value.slice(0,a)+s+this.value.slice(b)}};
const tag = (id,pos) => ({id,pos,label:"@同名"});
const add = (id,p) => editAtRange(i,p,p,"@同名 ",[tag(id,p)]);
add("a",0); add("b",4);
assert.deepEqual(i.atTags,[tag("a",0),tag("b",4)]);
assert.equal(atBody(i),"原文");
const chip = atChip("a","remove()",i.atTags[0]);
assert.equal(chip.replace('<span class="at-label">同名</span>', '同名'),atChip("a","remove()"));
assert.match(chip,/class="seal"/);
assert.match(chip,/aria-label="去掉"/);
editAtRange(i,0,4,"");
assert.deepEqual(i.atTags,[tag("b",0)]);
assert.equal(atBody(i),"原文");
add("c",0);
assert.deepEqual(i.atTags,[tag("c",0),tag("b",4)]);
editAtRange(i,4,8,"");
assert.deepEqual(i.atTags,[tag("c",0)]);
editAtRange(i,0,4,"@同名 ");
assert.deepEqual(i.atTags,[]);
assert.equal(atBody(i),"@同名 原文");
"""
        subprocess.run(["node", "-"], input=code + script, text=True, check=True)
