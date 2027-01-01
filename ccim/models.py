"""能选的模型：和 Claude Code 的 /model、Codex 的模型列表一致。

Claude Code：连一次会话拿 initialize 里的 models（不发消息，不花额度），存 ~/.ccim/models.json，一天刷新一次。
要用和对话同一个 claude（session.CLI）：不同版本的 claude 里 sonnet、haiku 指向的型号不一样。
「更多模型」（旧版本）：Claude Code 按账号缓存的模型目录 ~/.claude/cache/model-catalog/*-cc.json 里 section=overflow 的，
和桌面端模型菜单里的「更多模型」一致。
Codex：读它自己缓存的 ~/.codex/models_cache.json（只要 visibility=list 的），再补上正在用、清单里没有的（#729）。
Codex 的思考深度也按这份清单：每个模型各有各的档位（supported_reasoning_levels，#1049），读不到的按 CODEX_BASIC。
"""
import asyncio, glob, json, logging, os, re, time

from . import registry

log = logging.getLogger("ccim.models")

TTL = 24 * 3600
DESC = {"opus": "复杂任务的首选", "fable": "最强，适合最难、最久的任务", "sonnet": "快，日常够用", "haiku": "最快最省"}


def _file():
    return os.path.join(registry.HOME, "models.json")


def _family(m):
    for k in DESC:
        if k in (m.get("value") or "") or k in (m.get("resolvedModel") or ""):
            return k
    return ""


def claude():
    """[[值, 名字, 说明]]；还没取到时返回空，网页用自带的几个系列。"""
    try:
        with open(_file(), encoding="utf-8") as f:
            raw = json.load(f).get("claude") or []
    except (OSError, ValueError):
        return []
    out = []
    for m in raw:
        if m.get("value") == "default":
            continue
        desc = m.get("description") or ""
        name = _label(m.get("resolvedModel")) or (desc.split("·")[0].strip() if "·" in desc else "") \
            or m.get("displayName") or m["value"]
        out.append([m["value"], name, DESC.get(_family(m), ""), m.get("resolvedModel") or ""])
    if out:                                   # 账号模型目录里有、这个版本的 claude 别名没指到的（比如更新的 Sonnet），也列出来
        cat = _catalog()
        older = {x["id"] for x in cat if x.get("section") != "main"}
        out = [o + ["more"] if o[3] in older else o for o in out]   # 别名指到的是旧型号：放进「更多模型」
        have = {o[3] for o in out}
        for x in cat:
            if x["id"] not in have:
                have.add(x["id"])
                fam = _family({"value": x["id"]})   # 同系列已经有新的了（比如 haiku 指到 5.5），旧的放进「更多模型」
                more = x.get("section") != "main" or any(len(o) < 5 and _family({"value": o[3]}) == fam for o in out)
                out.append([x["id"], _label(x["id"]) or x.get("name") or x["id"], "" if more else DESC.get(_family({"value": x["id"]}), ""),
                            x["id"]] + (["more"] if more else []))
        # 和桌面端一样：Opus、Fable、Sonnet、Haiku；「更多模型」在后面，按账号模型目录里的顺序
        fam, pos = list(DESC), {x["id"]: i for i, x in enumerate(cat)}
        out = [o[:2] + [""] + o[3:] if len(o) > 4 else o for o in out]
        out.sort(key=lambda o: (1, pos.get(o[3], 99)) if len(o) > 4 else
                 (0, fam.index(_family({"value": o[3]})) if _family({"value": o[3]}) else 9))
    return out


def _label(model_id):
    """claude-opus-4-8 → Opus 4.8；claude-haiku-4-5-20251001 → Haiku 4.5。不同版本的 Claude Code 给的名字、说明格式不一样，按编号算最稳。"""
    m = re.match(r"claude-([a-z]+)-(\d+)(?:-(\d{1,2}))?(?:-\d{8})?$", (model_id or "").replace("[1m]", ""))
    if not m:
        return None
    return m.group(1).capitalize() + " " + m.group(2) + (f".{m.group(3)}" if m.group(3) else "")


def _catalog():
    files = sorted(glob.glob(os.path.expanduser("~/.claude/cache/model-catalog/*-cc.json")), key=os.path.getmtime, reverse=True)
    for f in files:
        try:
            with open(f, encoding="utf-8") as fh:
                ms = ((json.load(fh).get("catalog") or {}).get("config") or {}).get("models") or []
        except (OSError, ValueError, AttributeError):
            continue
        return [m for m in ms if m.get("id") and m.get("section") in ("main", "overflow")]
    return []


_CODEX = [None, [], {}, {}]                   # 清单文件的修改时间、读出的列表、每个模型的档位、极速档：文件约 600KB，整体状态每次都要，没变就不重读
CODEX_BASIC = ("minimal", "low", "medium", "high", "xhigh")   # 清单里没有档位（旧版本、没这个模型）时能选的
LONG = "persistent"                           # 持续工作：一轮可以连着做很久，只在单个对话里选，不当默认设置（#1049）


def codex():
    """Codex 能选的模型：它自己缓存的清单，再补上正在用、清单里却没有的（#729）。"""
    return _in_use(_codex_cache())


def _codex_load():
    path = os.path.expanduser("~/.codex/models_cache.json")
    try:
        mt = os.path.getmtime(path)
        if mt == _CODEX[0]:
            return
        with open(path, encoding="utf-8") as f:
            raw = json.load(f).get("models") or []
        raw = [m for m in raw if isinstance(m, dict) and m.get("slug")]
    except (OSError, ValueError, AttributeError):
        _CODEX[:] = [None, [], {}, {}]
        return
    out = [[m["slug"], m.get("display_name") or m["slug"], "", m["slug"]] for m in raw if m.get("visibility", "list") == "list"]
    levels = {}
    for m in raw:
        got = [x.get("effort") if isinstance(x, dict) else x for x in m.get("supported_reasoning_levels") or []]
        got = [e for e in got if isinstance(e, str) and re.fullmatch(r"[a-z]{1,20}", e)]
        if got:
            levels[m["slug"]] = got
    fast = {}                                 # 极速档（#1120）：清单里名字叫 Fast 的那一档的编号（现在是 priority）
    for m in raw:
        for t in m.get("service_tiers") or []:
            if isinstance(t, dict) and str(t.get("name", "")).lower() == "fast" and isinstance(t.get("id"), str):
                fast[m["slug"]] = t["id"]
                break
        else:
            if "fast" in (m.get("additional_speed_tiers") or []):
                fast[m["slug"]] = "fast"
    _CODEX[:] = [mt, out, levels, fast]


def _codex_cache():
    _codex_load()
    return _CODEX[1]


def codex_levels():
    """{模型: [档位…]}：Codex 清单里每个模型能选的思考深度（网页按它列选项，#1049）。"""
    _codex_load()
    return dict(_CODEX[2])


def codex_efforts(model=None, path=None, long=True):
    """这个模型能选的思考深度。没给模型按 ccim 全局设置、再按 Codex 自己的默认模型；清单里查不到的用 CODEX_BASIC。
    long=False：默认设置（全局、项目、Agent）和多模型一起问用，去掉持续工作。"""
    if not model or model == "默认":
        from . import codex as cx
        model = registry.global_config().get("codex_model") or cx.defaults(path or os.path.expanduser("~"))[0]
    got = codex_levels().get(model or "") or list(CODEX_BASIC)
    return got if long else [e for e in got if e != LONG]


def codex_effort_ok(effort, model=None, path=None, long=True):
    return effort in codex_efforts(model, path, long)


def codex_fast_tier(model=None, path=None):
    """这个模型极速档的编号（#1120），没有极速档返回 None。没给模型的取法和 codex_efforts 一样。
    清单里查不到这个模型（清单比模型旧）按 fast 算：Codex 认这个写法，不支持时只是提醒一句、照常用标准速度。"""
    if not model or model == "默认":
        from . import codex as cx
        model = registry.global_config().get("codex_model") or cx.defaults(path or os.path.expanduser("~"))[0]
    _codex_load()
    fast = _CODEX[3] if len(_CODEX) > 3 else {}
    if not fast and not _CODEX[1]:
        return None
    if model in fast:
        return fast[model]
    return None if any(m[0] == model for m in _CODEX[1]) or model in _CODEX[2] else "fast"


def _codex_slug_name(slug):
    """清单里没有的模型按编号起名：gpt-6.2-sol → GPT-6.2-Sol，和清单里的写法一致。"""
    return "-".join(p.upper() if i == 0 and p.isalpha() and len(p) <= 3 else p[:1].upper() + p[1:]
                    for i, p in enumerate(slug.split("-")))


def _in_use(listed):
    """清单比 Codex 新出的模型旧时（只有 Codex 跑起来才更新），正在用的模型列表里找不到：
    Codex 配置的默认模型、ccim 全局设置的 codex_model、各 Codex Agent 设的模型，没在清单里的排到最前。"""
    from . import agents, codex as cx
    used = [cx.defaults(os.path.expanduser("~"))[0], registry.global_config().get("codex_model")]
    for aid in agents.all_agents():
        a = agents.get(aid) or {}
        if a.get("base") == "codex":
            used.append(a.get("model"))
    have = {m[0] for m in listed}
    extra, seen = [], set()
    for m in used:
        m = str(m or "").strip()
        if m and m not in have and m not in seen:
            seen.add(m)
            extra.append([m, _codex_slug_name(m), "", m])
    return extra + listed if extra else listed


def stale():
    try:
        return time.time() - os.path.getmtime(_file()) > TTL
    except OSError:
        return True


async def refresh():
    """问 Claude Code 现在能用哪些模型。失败就留着旧的。"""
    from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
    from .session import CLI
    client = ClaudeSDKClient(ClaudeAgentOptions(cwd=os.path.expanduser("~"), cli_path=CLI))
    try:
        await asyncio.wait_for(client.connect(), 60)
        info = await client.get_server_info() or {}
        if info.get("models"):
            tmp = _file() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"claude": info["models"], "at": time.time()}, f, ensure_ascii=False)
            os.replace(tmp, _file())
    except Exception:
        log.warning("取模型列表失败", exc_info=True)
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
