"""对话里的文档预览和编辑（#34）：Markdown、HTML 能看能改，Word、PDF（#311）只能看。

Agent 每发一次文档存一份副本（snaps/<对话>/），面板里能切换看各版本；最新的一版读原文件。
文档里用相对路径引用的图片（HTML 还有样式表、脚本）读出来打包成 data: 地址一起交给网页，
这样别的电脑、服务器上打开也能显示，HTML 放进隔离的 iframe（srcdoc）里也不用再请求。
"""
import base64, hashlib, html as htmllib, mimetypes, os, re, shutil, subprocess, tarfile, tempfile, threading, time, uuid, zipfile
import xml.etree.ElementTree as ET

KINDS = {".md": "md", ".markdown": "md", ".html": "html", ".htm": "html", ".docx": "docx", ".pdf": "pdf",
         ".pptx": "pptx", ".ppt": "pptx"}
# 工作区（#206）里能直接看、直接改的纯文本和代码
TEXT_EXT = {".txt", ".text", ".log", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env",
            ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".vue", ".svelte", ".css", ".scss", ".less", ".sh", ".zsh", ".bash",
            ".go", ".rs", ".java", ".kt", ".swift", ".c", ".h", ".cc", ".cpp", ".hpp", ".m", ".rb", ".php", ".lua", ".sql",
            ".xml", ".svg", ".gitignore", ".dockerfile", ".r", ".tex", ".bib", ".srt", ".vtt"}
TEXT_NAMES = {"Makefile", "Dockerfile", "LICENSE", "README", ".gitignore", ".env"}
EDITABLE = ("md", "html", "text")
ASSET_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".avif", ".css", ".js", ".mp4", ".webm"}
ARCHIVES = (".zip", ".tar", ".tar.gz", ".tgz")   # 压缩包（#402）：预览里看目录结构
MAX_ENTRIES = 5000          # 压缩包里最多列这么多项
MAX_DOC = 20 << 20          # 文档本身
MAX_ASSET = 15 << 20        # 单个附带文件
MAX_ASSETS = 40 << 20       # 附带文件合计


class Problem(Exception):
    pass


def kind(name):
    if (name or "").lower().endswith(ARCHIVES):
        return "archive"
    ext = os.path.splitext(name or "")[1].lower()
    if ext in KINDS:
        return KINDS[ext]
    if ext in TEXT_EXT or os.path.basename(name or "") in TEXT_NAMES:
        return "text"
    return None


def snap_dir(folder, chat):
    return os.path.join(folder, "snaps", re.sub(r"[^\w-]", "_", chat))


def snapshot(folder, chat, path):
    """存一份副本，返回副本路径；不是文档或太大就不存。"""
    if kind(path) in (None, "archive"):   # 压缩包不存副本：往往很大，预览只看目录
        return None
    try:
        if os.path.getsize(path) > MAX_DOC:
            return None
        d = snap_dir(folder, chat)
        os.makedirs(d, exist_ok=True)
        dest = os.path.join(d, f"{uuid.uuid4().hex[:10]}-{os.path.basename(path)}")
        shutil.copy(path, dest)
        return dest
    except OSError:
        return None


def remove_snaps(folder, chat):
    shutil.rmtree(snap_dir(folder, chat), ignore_errors=True)


def _read(path):
    try:
        if os.path.getsize(path) > MAX_DOC:
            raise Problem("文件太大，打不开预览。")
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        raise Problem("文件已经不在了。")
    except OSError as e:
        raise Problem(f"读不了这个文件：{e.strerror or e}")


def _data_uri(path, data=None):
    ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
    if path.lower().endswith(".svg"):
        ctype = "image/svg+xml"
    if data is None:
        with open(path, "rb") as f:
            data = f.read()
    return f"data:{ctype};base64,{base64.b64encode(data).decode()}"


class _Assets:
    """文档里引用的本地文件：按引用时写的样子（相对路径）记下 data: 地址。"""

    def __init__(self, base):
        self.base, self.map, self.total = base, {}, 0

    def get(self, ref):
        ref = htmllib.unescape(ref.strip())
        if ref in self.map:
            return self.map[ref]
        if not ref or re.match(r"^([a-z][\w+.-]*:|//|#)", ref, re.I):
            return None
        p = ref.split("#")[0].split("?")[0]
        try:
            from urllib.parse import unquote
            p = unquote(p)
        except Exception:
            pass
        full = os.path.realpath(p if os.path.isabs(p) else os.path.join(self.base, p))
        if os.path.splitext(full)[1].lower() not in ASSET_EXT or not os.path.isfile(full):
            return None
        size = os.path.getsize(full)
        if size > MAX_ASSET or self.total + size > MAX_ASSETS:
            return None
        self.total += size
        self.map[ref] = _data_uri(full)
        return self.map[ref]


MD_IMG = re.compile(r"!\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
HTML_REF = re.compile(r"""(\s(?:src|href|poster)\s*=\s*)(["'])([^"']+)\2""", re.I)
CSS_URL = re.compile(r"""url\(\s*(["']?)([^)"']+)\1\s*\)""", re.I)
SCRIPT = re.compile(r"(<script\b[^>]*>)(.*?)(</script\s*>|$)", re.I | re.S)


def _md_assets(text, base):
    a = _Assets(base)
    for m in MD_IMG.finditer(text):
        a.get(m.group(1))
    for m in HTML_REF.finditer(text):          # Markdown 里直接写的 <img src=…>
        a.get(m.group(3))
    return a.map


def _inline_html(text, base):
    """把相对路径引用的图片、样式表、脚本换成 data: 地址（样式表里的 url() 也换）。"""
    a = _Assets(base)

    def ref(m):
        uri = a.get(m.group(3))
        if uri and m.group(3).lower().split("?")[0].endswith(".css"):
            css_path = os.path.realpath(os.path.join(base, htmllib.unescape(m.group(3)).split("?")[0]))
            try:
                with open(css_path, encoding="utf-8", errors="replace") as f:
                    css = f.read()
                sub = _Assets(os.path.dirname(css_path))
                css = CSS_URL.sub(lambda u: f'url("{sub.get(u.group(2)) or u.group(2)}")', css)
                uri = _data_uri(css_path, css.encode())
            except OSError:
                pass
        return f"{m.group(1)}{m.group(2)}{uri or m.group(3)}{m.group(2)}" if uri else m.group(0)

    def css(u):
        uri = a.get(u.group(2))
        return f'url("{uri}")' if uri else u.group(0)

    def part(t):
        return CSS_URL.sub(css, HTML_REF.sub(ref, t))

    # <script> 里是代码，不能按 HTML / CSS 去换（getDataURL(t) 会被当成 url(t) 改坏）；只换开头标签里的 src
    out, pos = [], 0
    for m in SCRIPT.finditer(text):
        out += [part(text[pos:m.start()]), HTML_REF.sub(ref, m.group(1)), m.group(2), m.group(3)]
        pos = m.end()
    out.append(part(text[pos:]))
    return "".join(out)


def view(path, base=None):
    """给预览面板的内容。path 可以是副本，base 是原文件所在的目录（相对路径按它算）。"""
    k = kind(path)
    if not k:
        raise Problem("这种文件不能预览。")
    if k == "archive":
        try:
            return {"kind": k, "mtime": os.path.getmtime(path), "editable": False, **archive_list(path)}
        except OSError:
            raise Problem("文件已经不在了。")
    if k == "pdf":      # 网页拿原文件交给浏览器自带的阅读器，这里不读内容
        try:
            return {"kind": k, "mtime": os.path.getmtime(path), "editable": False}
        except OSError:
            raise Problem("文件已经不在了。")
    if k == "pptx":     # PPT（#651）：有 LibreOffice 就转成 PDF，网页按 PDF 显示（/api/file 带 as=pdf 取）；没有就按页列文字
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            raise Problem("文件已经不在了。")
        if ppt_pdf(path):
            return {"kind": k, "mtime": mtime, "editable": False, "pdf": True}
        html = ppt_text_html(path)
        if html is None:
            return {"kind": "other", "mtime": mtime, "editable": False, "error": "这个文件不能在这里预览"}
        return {"kind": k, "mtime": mtime, "editable": False, "html": html}
    if k == "docx":     # 正文转网页，图片不塞进来，网页翻到哪张再按 parts 里的名字单独取（#495）
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            raise Problem("文件已经不在了。")
        html, parts = docx_html(path)
        return {"kind": k, "mtime": mtime, "editable": False, "html": html, "parts": parts}
    base = base or os.path.dirname(path)
    try:
        big = os.path.getsize(path) > MAX_DOC
    except OSError:
        big = False      # 不在了：交给 _read 报
    if big:              # 太大不预览，面板照样打开，能下载、在访达中显示（#495）
        return {"kind": "other", "mtime": os.path.getmtime(path), "editable": False, "error": "文件太大，不能在这里预览"}
    data = _read(path)
    out = {"kind": k, "mtime": os.path.getmtime(path), "editable": k in EDITABLE}
    text = data.decode("utf-8", errors="replace")
    out["text"] = text
    if k == "text":
        return out
    if k == "md":
        out["assets"] = _md_assets(text, base)
    else:
        out["html"] = _inline_html(text, base)
    return out


def _zip_name(info):
    """不标 UTF-8 的 zip（Mac 的 zip 命令、Windows 打的），zipfile 当成 cp437 读出来是乱码：先按 UTF-8、再按 GBK 还原。"""
    n = info.filename
    if info.flag_bits & 0x800:
        return n
    try:
        raw = n.encode("cp437")
    except UnicodeEncodeError:
        return n
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return n


def archive_list(path):
    """压缩包里的文件（#402）：{entries: [{n: 路径, s: 大小, d: 是不是文件夹}], total}。只读目录，不解压。"""
    out = []
    try:
        if path.lower().endswith(".zip"):
            with zipfile.ZipFile(path) as z:
                infos = z.infolist()
                for i in infos[:MAX_ENTRIES]:
                    out.append({"n": _zip_name(i).rstrip("/"), "s": i.file_size, "d": i.is_dir()})
                total = len(infos)
        else:
            with tarfile.open(path) as t:
                total = 0
                for m in t:
                    total += 1
                    if len(out) < MAX_ENTRIES:
                        out.append({"n": m.name.lstrip("./").rstrip("/") or m.name, "s": m.size, "d": m.isdir()})
    except (zipfile.BadZipFile, tarfile.TarError, EOFError, ValueError):
        raise Problem("这个压缩包打不开，可能已经损坏，或者有密码。")
    return {"entries": [e for e in out if e["n"]], "total": total}


def save(path, text, mtime):
    """写回原文件。打开以后文件被别人（Agent）改过就不写，免得盖掉。"""
    if not kind(path) in EDITABLE:
        raise Problem("这种文件不能在这里改。")
    try:
        now = os.path.getmtime(path)
    except OSError:
        raise Problem("文件已经不在了。")
    if mtime is not None and abs(now - float(mtime)) > 0.001:
        raise Problem("这个文件刚被改过，重新打开看看最新的再改。")
    tmp = f"{path}.ccim-{uuid.uuid4().hex[:6]}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    try:
        shutil.copymode(path, tmp)
    except OSError:
        pass
    os.replace(tmp, path)
    return os.path.getmtime(path)


# ---------- Word ----------

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
V = "{urn:schemas-microsoft-com:vml}"
REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
WP = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"
DOCX_XML = 30 << 20         # Word 正文（document.xml 解压后）最多这么大；图片不算，按需单独取


def docx_html(path):
    """够看就行的 Word 转网页：标题、段落、加粗斜体下划线删除线、链接、列表、表格、图片。"""
    try:
        z = zipfile.ZipFile(path)
        if z.getinfo("word/document.xml").file_size > DOCX_XML:
            raise Problem("这个 Word 文件的文字太多，不能在这里预览")
        doc = ET.fromstring(z.read("word/document.xml"))
    except (zipfile.BadZipFile, KeyError, ET.ParseError, OSError):
        raise Problem("这个 Word 文件打不开。")
    rels = {}
    try:
        for r in ET.fromstring(z.read("word/_rels/document.xml.rels")).iter(REL + "Relationship"):
            rels[r.get("Id")] = (r.get("Target"), r.get("TargetMode"))
    except (KeyError, ET.ParseError):
        pass
    styles = {}
    try:
        for s in ET.fromstring(z.read("word/styles.xml")).iter(W + "style"):
            n = s.find(W + "name")
            styles[s.get(W + "styleId")] = (n.get(W + "val") if n is not None else "").lower()
    except (KeyError, ET.ParseError):
        pass
    members = set(z.namelist())
    pics, index, size = [], {}, [None]   # size：正在处理的图片在 Word 里排的大小（像素）

    def image(rid):
        """图片只记名字（pics 里的第几个），网页按 /api/file 带 part 单独取。"""
        target, mode = rels.get(rid) or (None, None)
        if not target or mode == "External":
            return ""
        name = os.path.normpath("word/" + target if not target.startswith("/") else target[1:]).replace("\\", "/")
        if name not in members:
            return ""
        if name not in index:
            index[name] = len(pics)
            pics.append(name)
        wh = f' width="{size[0][0]}" height="{size[0][1]}"' if size[0] else ""
        return f'<img data-p="{index[name]}"{wh} alt="">'

    def runs(p):
        out = []
        for el in p:
            if el.tag == W + "r":
                out.append(run(el))
            elif el.tag == W + "hyperlink":
                inner = "".join(run(r) for r in el.iter(W + "r"))
                t, mode = rels.get(el.get(R + "id")) or (None, None)
                out.append(f'<a href="{htmllib.escape(t)}" target="_blank" rel="noopener">{inner}</a>' if t and mode == "External" and re.match(r"(https?:|mailto:)", t, re.I) else inner)
            elif el.tag in (W + "ins", W + "smartTag", W + "sdt", W + "fldSimple"):
                out.append("".join(run(r) for r in el.iter(W + "r")))
        return "".join(out)

    def run(r):
        parts = []
        for el in r.iter():
            if el.tag == WP + "extent":
                try:
                    size[0] = (round(int(el.get("cx")) / 9525), round(int(el.get("cy")) / 9525))   # EMU → 像素
                except (TypeError, ValueError):
                    size[0] = None
            elif el.tag == W + "t":
                parts.append(htmllib.escape(el.text or ""))
            elif el.tag == W + "tab":
                parts.append("&emsp;")
            elif el.tag in (W + "br", W + "cr"):
                parts.append("<br>")
            elif el.tag == A + "blip":
                parts.append(image(el.get(R + "embed")))
                size[0] = None
            elif el.tag == V + "imagedata":
                parts.append(image(el.get(R + "id")))
                size[0] = None
        s = "".join(parts)
        pr = r.find(W + "rPr")
        if pr is not None and s:
            on = lambda tag: pr.find(W + tag) is not None and pr.find(W + tag).get(W + "val") not in ("0", "false", "none")
            if on("b"):
                s = f"<b>{s}</b>"
            if on("i"):
                s = f"<i>{s}</i>"
            if on("u"):
                s = f"<u>{s}</u>"
            if on("strike"):
                s = f"<s>{s}</s>"
        return s

    def para(p):
        """返回 (类型, html)：类型 h1-h6 / li / p。"""
        pr = p.find(W + "pPr")
        style, numbered = "", False
        if pr is not None:
            ps = pr.find(W + "pStyle")
            if ps is not None:
                style = styles.get(ps.get(W + "val"), ps.get(W + "val") or "").lower()
            numbered = pr.find(W + "numPr") is not None
        body = runs(p)
        m = re.match(r"(?:heading|标题)\s*(\d)", style)
        if style == "title":
            return "h1", body
        if m:
            return f"h{min(6, max(1, int(m.group(1))))}", body
        if numbered or "list" in style:
            return "li", body
        return "p", body

    def block(children):
        out, items = [], []

        def flush():
            if items:
                out.append("<ul>" + "".join(f"<li>{x}</li>" for x in items) + "</ul>")
                items.clear()

        for el in children:
            if el.tag == W + "p":
                t, body = para(el)
                if t == "li":
                    items.append(body)
                    continue
                flush()
                out.append(f"<{t}>{body or '<br>'}</{t}>" if t != "p" or body else "<p><br></p>")
            elif el.tag == W + "tbl":
                flush()
                rows = []
                for tr in el.findall(W + "tr"):
                    cells = []
                    for tc in tr.findall(W + "tc"):
                        span = tc.find(f"{W}tcPr/{W}gridSpan")
                        cs = f' colspan="{span.get(W + "val")}"' if span is not None else ""
                        cells.append(f"<td{cs}>{block(list(tc))}</td>")
                    rows.append("<tr>" + "".join(cells) + "</tr>")
                out.append("<table>" + "".join(rows) + "</table>")
            elif el.tag == W + "sdt":
                c = el.find(W + "sdtContent")
                if c is not None:
                    flush()
                    out.append(block(list(c)))
        flush()
        return "".join(out)

    body = doc.find(W + "body")
    return block(list(body) if body is not None else []), pics


def docx_part(path, name):
    """Word 里的一张图：(字节, 类型)。只给 word/ 下的图片。"""
    ctype = mimetypes.guess_type(name)[0] or ""
    if not name.startswith("word/") or ".." in name.split("/") or not ctype.startswith("image/"):
        raise Problem("找不到这张图。")
    try:
        with zipfile.ZipFile(path) as z:
            info = z.getinfo(name)
            if info.file_size > MAX_DOC:
                raise Problem("这张图太大了。")
            return z.read(info), ctype
    except (zipfile.BadZipFile, KeyError, OSError):
        raise Problem("找不到这张图。")


# ----- 两版比一比（#513）：按段比，改了几段、新增几段、删了几段，在哪几个标题下面 -----

class _Blocks(__import__("html.parser", fromlist=["HTMLParser"]).HTMLParser):
    """从 docx_html 的结果里按段取文字：标题、段落、列表项（表格里的段落也算）。"""
    TAGS = {"h1", "h2", "h3", "h4", "h5", "h6", "p", "li"}

    def __init__(self):
        super().__init__()
        self.out, self.cur = [], None

    def handle_starttag(self, tag, attrs):
        if tag in self.TAGS:
            self._end()
            self.cur = [tag, []]

    def handle_endtag(self, tag):
        if self.cur and tag == self.cur[0]:
            self._end()

    def handle_data(self, data):
        if self.cur:
            self.cur[1].append(data)

    def _end(self):
        if self.cur:
            t = " ".join("".join(self.cur[1]).split())
            if t:
                self.out.append((self.cur[0][0] == "h", t))
        self.cur = None


def blocks(path):
    """文档按段落取出文字：[(是不是标题, 文字)]；不是 Markdown、Word 返回 None。"""
    k = kind(path)
    if k == "md":
        out, fence = [], False
        for line in _read(path).decode("utf-8", "replace").splitlines():
            s = line.strip()
            if s.startswith(("```", "~~~")):
                fence = not fence
                continue
            if not s or re.fullmatch(r"[-*_=|:\s]{3,}", s):
                continue
            head = not fence and bool(re.match(r"#{1,6}\s", s))
            t = s if fence else re.sub(r"^(#{1,6}\s+|>\s*|[-*+]\s+(\[[ xX]\]\s+)?|\d+[.)]\s+)", "", s)
            t = " ".join(t.split())
            if t:
                out.append((head, t))
        return out
    if k == "docx":
        p = _Blocks()
        p.feed(docx_html(path)[0])
        p._end()
        return p.out
    return None


def change_summary(old, new):
    """新的一版比旧的一版：{"mod": 改了几段, "add": 新增几段, "del": 删了几段, "where": [所在标题，最多 3 个], "more": 还有别处}。
    比不了返回 None；一样返回 {}。"""
    import difflib
    try:
        a, b = blocks(old), blocks(new)
    except (Problem, OSError):
        return None
    if a is None or b is None:
        return None
    head, heads = "", []
    for h, t in b:
        if h:
            head = t
        heads.append(head)
    old_head, oh = "", []
    for h, t in a:
        if h:
            old_head = t
        oh.append(old_head)
    sm = difflib.SequenceMatcher(None, [t for _, t in a], [t for _, t in b], autojunk=False)
    n = {"mod": 0, "add": 0, "del": 0}
    where = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        no, nn = i2 - i1, j2 - j1
        m = 0                              # 换掉的几段：一对一像的算改了，不像的算删了一段又加了一段
        if tag == "replace":
            m = sum(difflib.SequenceMatcher(None, a[i1 + k][1], b[j1 + k][1], autojunk=False).ratio() >= 0.4
                    for k in range(min(no, nn)))
        n["mod"] += m
        n["add"] += nn - m
        n["del"] += no - m
        w = heads[j1] if j1 < j2 else oh[i1] if i1 < len(oh) else ""
        if w and w not in where:
            where.append(w)
    if not any(n.values()):
        return {}
    return dict(n, where=where[:3], more=len(where) > 3)


def prev_snap(rows, path):
    """记录里这个文件最近一版的留底（比新的一版用）。"""
    rp = os.path.realpath(path)
    for r in reversed(rows):
        ps = [(r.get("path"), r.get("snap"))] if r.get("type") in ("file", "edit", "ver") else \
            [(f.get("path"), f.get("path")) for f in r.get("files") or []] if r.get("type") == "user" else []
        for p, s in ps:
            if p and s and os.path.realpath(p) == rp and os.path.isfile(s):
                return s
    return None


def office_open(path):
    """这个文件是不是正在 Word、WPS、LibreOffice 里开着（#515）：开着时同一个文件夹里有锁文件，关掉就没了。
    Word 是 ~$ 开头、WPS 是 .~ 开头（文件名长的，把开头两个字换掉），LibreOffice 是 .~lock.名字#。"""
    d, name = os.path.split(path)
    try:
        files = os.listdir(d or ".")
    except OSError:
        return False
    if f".~lock.{name}#" in files:
        return True
    locks = [x[2:] for x in files if x.startswith(("~$", ".~")) and not x.startswith(".~lock.")]
    return any(r == name or len(r) >= len(name) - 2 and r and name.endswith(r) for r in locks)


# ----- PPT（#651） -----

PPT_KEEP = 60               # 转好的 PDF 最多留这么多份
PPT_TIMEOUT = 180
_ppt_lock = threading.Lock()  # LibreOffice 同一份配置不能同时开两个，一个个转


def soffice():
    for p in (shutil.which("soffice"), "/Applications/LibreOffice.app/Contents/MacOS/soffice"):
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


def _ppt_cache():
    from . import registry
    return os.path.join(registry.HOME, "cache", "ppt")


def ppt_pdf(path):
    """PPT 转成的 PDF（按文件路径、修改时间、大小留着，没改过不重转）。没装 LibreOffice 返回 None；转失败报 Problem。"""
    exe = soffice()
    if not exe:
        return None
    st = os.stat(path)
    key = hashlib.sha1(f"{os.path.realpath(path)}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()[:20]
    d = _ppt_cache()
    out = os.path.join(d, key + ".pdf")
    if os.path.isfile(out):
        return out
    with _ppt_lock:
        if os.path.isfile(out):
            return out
        os.makedirs(d, exist_ok=True)
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "deck" + os.path.splitext(path)[1].lower())   # 文件名里的空格、特殊字符不交给它
            shutil.copy(path, src)
            prof = "file://" + os.path.join(d, ".profile")
            try:
                subprocess.run([exe, f"-env:UserInstallation={prof}", "--headless", "--norestore", "--convert-to", "pdf",
                                "--outdir", tmp, src], capture_output=True, timeout=PPT_TIMEOUT)
            except subprocess.TimeoutExpired:
                raise Problem("这个文件太大了，转不出来预览。")
            got = os.path.join(tmp, "deck.pdf")
            if not os.path.isfile(got):
                raise Problem("这个文件打不开，可能已经损坏。")
            shutil.move(got, out + ".tmp")
            os.replace(out + ".tmp", out)
        olds = sorted((os.path.join(d, f) for f in os.listdir(d) if f.endswith(".pdf")), key=os.path.getmtime)
        for f in olds[:-PPT_KEEP]:
            try:
                os.remove(f)
            except OSError:
                pass
    return out


def ppt_text_html(path):
    """没有 LibreOffice 时：按页列出每页的文字。老的 .ppt（不是 zip）读不了，返回 None。"""
    A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
    try:
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)]
            names.sort(key=lambda n: int(re.search(r"(\d+)\.xml$", n).group(1)))
            pages = []
            for n in names:
                if z.getinfo(n).file_size > DOCX_XML:
                    pages.append([])
                    continue
                root = ET.fromstring(z.read(n))
                paras = ["".join(t.text or "" for t in p.iter(A + "t")).strip() for p in root.iter(A + "p")]
                pages.append([x for x in paras if x])
    except (zipfile.BadZipFile, OSError, ET.ParseError, KeyError):
        return None
    out = []
    for i, paras in enumerate(pages, 1):
        body = "".join(f"<h2>{htmllib.escape(x)}</h2>" if j == 0 else f"<p>{htmllib.escape(x)}</p>" for j, x in enumerate(paras))
        out.append(f'<section class="ppt-page"><div class="ppt-no">{i}</div>{body}</section>')
    return "".join(out)
