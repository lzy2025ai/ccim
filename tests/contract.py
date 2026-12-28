"""照 contract/ 里的样例核对真实的返回：样例里有的字段都要在、类型不变，多出来的字段不管。"""
import json
from pathlib import Path

DIR = Path(__file__).resolve().parents[1] / "contract"


def load(name):
    return json.loads((DIR / name).read_text(encoding="utf-8"))


def _kind(v):
    return "null" if v is None else "bool" if isinstance(v, bool) else "number" if isinstance(v, (int, float)) else \
        "string" if isinstance(v, str) else "list" if isinstance(v, list) else "object"


class Shape:
    """一份样例。nullable 可以是 null，optional 可以没有，any 不管内容，maps 是键不固定的对象，values 是能取的值。
    路径的写法：a.b、a[].b、a[card].b（列表里 type 是 card 的）、a.*.b（maps 里每一项）。"""

    def __init__(self, sample, spec, seen):
        self.sample, self.seen = sample, seen
        self.nullable, self.optional, self.any, self.maps = (set(spec.get(k) or ()) for k in ("nullable", "optional", "any", "maps"))
        self.values = spec.get("values") or {}
        self.known = set(self._paths(sample, ""))
        stray = (self.nullable | self.optional | self.any | self.maps | set(self.values)) - self.known
        assert not stray, f"样例里没有这些路径：{sorted(stray)}"

    def _paths(self, s, at):
        yield at
        if at in self.any:
            return
        if at in self.maps:
            yield from self._paths(next(iter(s.values())), at + ".*")
        elif isinstance(s, dict):
            for k, v in s.items():
                yield from self._paths(v, f"{at}.{k}".strip("."))
        elif isinstance(s, list):
            for v in s:
                yield from self._paths(v, self._item(at, v))

    @staticmethod
    def _item(at, v):
        return f"{at}[{v['type']}]" if isinstance(v, dict) and isinstance(v.get("type"), str) else at + "[]"

    def kinds(self, out):
        """路径 → 样例里是哪几种类型。"""
        def go(v, at):
            out.setdefault(at, set()).add(_kind(v))
            if at in self.maps:
                go(next(iter(v.values())), at + ".*")
            elif at not in self.any and isinstance(v, dict):
                for k, x in v.items():
                    go(x, f"{at}.{k}".strip("."))
            elif at not in self.any and isinstance(v, list):
                for x in v:
                    go(x, self._item(at, x))
        go(self.sample, "")

    def check(self, real):
        """返回对不上的地方。"""
        out = []
        self._check(self.sample, real, "", out)
        return out

    def _check(self, s, r, at, out):
        self.seen.add(at)
        if r is None and (s is None or at in self.nullable):
            return
        if s is None or at in self.any:
            return
        if _kind(s) != _kind(r):
            return out.append(f"{at or '整个返回'}：要 {_kind(s)}，得到 {_kind(r)}")
        if at in self.values and r not in self.values[at]:
            out.append(f"{at}：没写过的取值 {r!r}")
        if at in self.maps:
            for v in r.values():
                self._check(next(iter(s.values())), v, at + ".*", out)
        elif isinstance(s, dict):
            for k, v in s.items():
                p = f"{at}.{k}".strip(".")
                if k in r:
                    self._check(v, r[k], p, out)
                elif p not in self.optional:
                    out.append(f"{p}：没有了")
        elif isinstance(s, list) and s:
            if len({_kind(v) for v in s}) > 1:            # 位置固定的，如 [0, "说过的话"]
                for a, b in zip(s, r):
                    self._check(a, b, at + "[]", out)
                if len(r) < len(s):
                    out.append(f"{at}：少了几项")
                return
            kinds = {self._item(at, v): v for v in s}
            for v in r:
                p = self._item(at, v)
                if p in kinds:
                    self._check(kinds[p], v, p, out)
                elif at + "[]" in kinds:
                    self._check(kinds[at + "[]"], v, at + "[]", out)


class Book:
    """一组样例和哪些字段核对到过。"""

    def __init__(self):
        self.shapes, self.seen, self.problems = {}, {}, []

    def add(self, key, sample, spec):
        self.seen[key] = set()
        self.shapes[key] = Shape(sample, spec, self.seen[key])

    def check(self, key, real):
        self.problems += [f"{key} {p}" for p in self.shapes[key].check(real)]
        return real

    def missed(self):
        """样例里有、但这次一次都没核对到的字段。"""
        return sorted(f"{k} {p}" for k, s in self.shapes.items() for p in s.known - self.seen[k])


def flat(data):
    """一个样例文件摊平成 {哪份样例: Shape 或直接比的值}，用来和旧的比。"""
    out = {}

    def add(key, sample, spec=None):
        out.setdefault(key, []).append(Shape(sample, spec or {}, set()))
    if "endpoints" in data:
        for e in data["endpoints"]:
            out[f"{e['id']} 的地址"] = [e["method"], e["path"]]
            if "response" in e:
                add(e["id"], e["response"], e)
            for k in ("query", "body"):
                if k in e:
                    add(f"{e['id']} 的 {k}", e[k])
    elif "events" in data:
        for e in data["events"]:
            add(e["id"], e["sample"], e)
    else:
        out["caps"] = data["caps"]
        add("地址参数", data["url"])
        for way in ("to_page", "to_app"):
            for m in data[way]:
                add(f"{way} {m['type']}", m, {"nullable": data["nullable"].get(m["type"])} if way == "to_app" else None)
    return out


def broken(old, new):
    """新样例比旧样例少了、改了什么：只许加。old、new 都是 flat 的结果。"""
    out = []
    for key, a in old.items():
        b = new.get(key)
        if b is None:
            out.append(f"{key}：删掉了")
        elif not isinstance(a[0], Shape):
            out += [f"{key}：{v} 没有了" for v in a if v not in b]
        else:
            have, kinds = set().union(*(x.known for x in b)), {}
            for x in b:
                x.kinds(kinds)
            was = {}
            for x in a:
                x.kinds(was)
                out += [f"{key} {p}：删掉了" for p in sorted(x.known - have)]
                loose = lambda y: y.nullable | y.optional | y.any
                out += [f"{key} {p}：以前一定有值，现在不一定了" for p in sorted(set().union(*map(loose, b)) & x.known - loose(x))]
                out += [f"{key} {p}：去掉了取值 {v}" for p, vs in x.values.items() for v in vs if v not in (b[0].values.get(p) or [v])]
            out += [f"{key} {p}：类型变了" for p, k in was.items() if not (k - {"null"}) <= kinds.get(p, k)]
    return out
