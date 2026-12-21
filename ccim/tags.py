"""对话标签（#880）：按事情类型给对话分类，一个对话可以有几个。

- 对话打了哪些：网页对话记在对话 meta 的 tags，飞书 / 微信 / 终端的对话记在平台 state 的 marks（和置顶、已完成一样走 mark_chat）。
  手动改过的记 tags_set，自动打标签不再动它；自动打的记 tags_auto。
- 有哪些标签：全局配置（~/.ccim/config.json）的 tags，按建的先后排。每台电脑各一份，网页把几台的合起来显示，
  改名、合并、删除时一起改（和「已完成多久清理」一样）。打标签时用了新名字就顺手记进去。
- auto_tags=on：起标题时顺便从已有的标签里挑一个（board.refresh_brief）。
"""
from . import registry

MAX_LEN = 20          # 一个标签最多几个字
MAX_PER_CHAT = 10
MAX_TAGS = 200
NONE = "*"            # /api/chats?tag=* 是「未分类」


def clean(name):
    """标签名：去掉开头的 #、首尾空白，中间的空白并成一个；不许的字符去掉。"""
    s = " ".join(str(name or "").split()).lstrip("#＃").strip()
    s = "".join(ch for ch in s if ch not in "#＃,，\"'<>`\\")
    s = s[:MAX_LEN].strip()
    return "" if s == NONE else s


def clean_list(names):
    out = []
    for n in names if isinstance(names, (list, tuple)) else []:
        n = clean(n)
        if n and n not in out:
            out.append(n)
    return out[:MAX_PER_CHAT]


def vocab(config=None):
    v = (registry.global_config() if config is None else config).get("tags")
    return clean_list_all(v)


def clean_list_all(names):
    out = []
    for n in names if isinstance(names, list) else []:
        n = clean(n)
        if n and n not in out:
            out.append(n)
    return out[:MAX_TAGS]


def _save(names):
    registry.set_global(tags=clean_list_all(names) or None)


def remember(names):
    """打标签时用了新名字：记进这台电脑的标签列表，排在最后。"""
    have = vocab()
    new = [n for n in names if n not in have]
    if new:
        _save(have + new)


def auto_on(config=None):
    return (registry.global_config() if config is None else config).get("auto_tags") == "on"


def set_auto(on):
    registry.set_global(auto_tags="on" if on else None)
    return {"auto_tags": "on" if on else None}


def _rewrite(pf, fn):
    """把这台电脑上所有对话的标签过一遍 fn(旧列表) -> 新列表；返回改了几个。"""
    n = 0
    chats = pf.chats()
    for m in chats.values():
        old = m.get("tags") or []
        new = clean_list(fn(list(old)))
        if new != old:
            n += 1
            if new:
                m["tags"] = new
            else:
                m.pop("tags", None)
    if n:
        pf.store.write(chats)
    marks = registry.read_state(pf.home).get("marks") or {}
    k = 0
    for mk in marks.values():
        old = mk.get("tags") or []
        new = clean_list(fn(list(old)))
        if new != old:
            k += 1
            if new:
                mk["tags"] = new
            else:
                mk.pop("tags", None)
    if k:
        registry.write_state(pf.home, marks=marks)
    return n + k


def edit(pf, op, name, to=None):
    """设置里管标签：add 新建、rename 改名（改成已有的名字就是合并）、merge 合并到 to、delete 删除（对话还在，只是去掉这个标签）。"""
    from .platform import Problem
    name, to = clean(name), clean(to)
    if not name:
        raise Problem("标签名不能是空的。")
    have = vocab()
    if op == "add":
        if name not in have:
            _save(have + [name])
        return {"tags": vocab()}
    if op in ("rename", "merge"):
        if not to:
            raise Problem("新名字不能是空的。")
        if to == name:
            return {"tags": have}
        if name in have:
            have = [to if n == name else n for n in have] if to not in have else [n for n in have if n != name]
        elif to not in have:
            have.append(to)
        _save(have)
        _rewrite(pf, lambda ts: [to if t == name else t for t in ts])
        return {"tags": vocab()}
    if op == "delete":
        _save([n for n in have if n != name])
        _rewrite(pf, lambda ts: [t for t in ts if t != name])
        return {"tags": vocab()}
    raise Problem("不支持这个操作。")


def counts(rows):
    """每个标签有几个对话（已完成的也算）。rows：[(编号, 记录)…]。"""
    out = {}
    for _, m in rows:
        for t in m.get("tags") or []:
            out[t] = out.get(t, 0) + 1
    return out
