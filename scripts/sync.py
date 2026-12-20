#!/usr/bin/env python3
"""Sync GPT Image 2.6 prompt cases from the public repos listed in sources.yml.

- Clones every source (git clone --depth 1) into .cache/sources
- Parses each with a per-source parser; a failing parser is logged and skipped
- Dedupes by normalized prompt text and near-duplicate similarity
- Adds NEW cases only, merges metadata into existing cases, never wipes data
- Writes data/cases.json (structured DB), data/sync-report.json,
  SYNCED_CASES.md (human-readable index) and updates the README sync section.

Usage: python3 scripts/sync.py [--no-fetch] [--src DIR]
"""
import datetime, glob, hashlib, json, os, re, subprocess, sys, traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data", "cases.json")
REMOVED = os.path.join(ROOT, "data", "removed.json")
INDEX = os.path.join(ROOT, "SYNCED_CASES.md")
README = os.path.join(ROOT, "README.md")
TODAY = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d")
LOG = []

# README markers for the auto-managed sync section
SEC_START = "<!-- SYNC:START -->"
SEC_END = "<!-- SYNC:END -->"


def log(msg):
    LOG.append(msg)
    print(msg, flush=True)


# ---------------------------------------------------------------- sources.yml
def load_sources(path):
    """Tiny YAML subset reader: a list of flat maps ("- key: value" / "  key: value")."""
    out, cur = [], None
    for raw in open(path, encoding="utf-8"):
        line = raw.rstrip("\n")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = re.match(r"^(-\s+|\s+)([A-Za-z_]+):\s*(.*)$", line)
        if not m:
            continue
        if m.group(1).startswith("-"):
            cur = {}
            out.append(cur)
        if cur is not None:
            cur[m.group(2)] = m.group(3).strip().strip('"')
    return out


# ---------------------------------------------------------------- helpers
def norm(text):
    t = (text or "").lower()
    t = re.sub(r"\{argument name=\"[^\"]*\" default=\"([^\"]*)\"\}", r"\1", t)
    t = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def fp(text):
    n = norm(text)
    return hashlib.sha1(n.encode()).hexdigest()[:16] if len(n) >= 20 else None


def shingles(text, k=4):
    words = norm(text).split()
    if len(words) < k:
        return set(words)
    return {" ".join(words[i:i + k]) for i in range(len(words) - k + 1)}


def jaccard(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


STATUS_RE = re.compile(r"(?:x|twitter)\.com/[^/\s]+/status(?:es)?/(\d+)")


def status_id(url):
    m = STATUS_RE.search(url or "")
    return m.group(1) if m else None


def code_block(md):
    m = re.search(r"\x60\x60\x60[^\n]*\n(.*?)\n\x60\x60\x60", md or "", re.S)
    return m.group(1).strip() if m else None


def first(*vals):
    for v in vals:
        if v:
            return v
    return None


def item(src, **kw):
    it = {
        "source": src["id"], "title": None, "title_zh": None, "summary": None,
        "prompt": None, "category_hint": "", "tags": [],
        "author": None, "author_url": None, "source_url": None, "original_url": None,
        "published_at": None, "image_url": None, "full": src["mode"] == "full",
    }
    it.update({k: v for k, v in kw.items() if v is not None})
    if isinstance(it["tags"], str):
        it["tags"] = [it["tags"]]
    return it


def gh_blob(src, path):
    return "https://github.com/%s/blob/%s/%s" % (src["repo"], src.get("_branch", src.get("branch", "main")), path)


def abs_image(value):
    if not value or not isinstance(value, str):
        return None
    if value.startswith("http://"):
        return "https://" + value[len("http://"):]
    return value if value.startswith("https://") else None


def jload(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------- parsers
def p_raphael(src, d):
    """RaphaelAI: cases/<id>/README.md, one case per directory."""
    out = []
    for path in sorted(glob.glob(os.path.join(d, "cases", "*", "README.md"))):
        try:
            md = open(path, encoding="utf-8", errors="ignore").read()
        except Exception:  # noqa: BLE001
            continue
        title = None
        m = re.search(r"^#\s+(.+)$", md, re.M)
        if m:
            title = m.group(1).strip()
        pm = re.search(r"##\s+Original prompt\s*\n+\x60\x60\x60[^\n]*\n(.*?)\n\x60\x60\x60", md, re.S)
        prompt = pm.group(1).strip() if pm else None
        au = re.search(r"-\s*Author:\s*\[@?([^\]]+)\]\(([^)]+)\)", md)
        author, author_url = (au.group(1), au.group(2)) if au else (None, None)
        srcu = re.search(r"-\s*\[Original source\]\(([^)]+)\)", md)
        original_url = srcu.group(1) if srcu else None
        tag = re.search(r"\*\*[^\n]*?\*\*\s*·\s*`([^`]+)`", md)
        cat_hint = tag.group(1) if tag else ""
        im = re.search(r"<img src=\"(https://[^\"]+)\"", md)
        rel = os.path.relpath(path, d).replace(os.sep, "/")
        out.append(item(src, title=title, prompt=prompt, author=author, author_url=author_url,
                        original_url=original_url, source_url=gh_blob(src, rel),
                        category_hint=cat_hint, image_url=abs_image(im.group(1)) if im else None))
    return out


def p_evolink(src, d):
    """Evolink: cases/*.md with '### Case N: [title](url) (by [@a](url))' + **Prompt:** block."""
    out = []
    files = [os.path.join(d, "cases", "gpt-image-2-6.md")]
    files += sorted(glob.glob(os.path.join(d, "cases", "*.md")))
    seen = set()
    for path in files:
        if path in seen or not os.path.isfile(path):
            continue
        seen.add(path)
        md = open(path, encoding="utf-8", errors="ignore").read()
        cats = re.split(r"(?m)^<a id=\"[^\"]+\"></a>\s*\n###\s+Case\s+\d+:\s*", md)
        for chunk in cats[1:]:
            head = chunk.split("\n", 1)[0]
            tm = re.match(r"\[([^\]]+)\]\(([^)]+)\)", head)
            title = tm.group(1) if tm else head.strip()
            original_url = tm.group(2) if tm else None
            am = re.search(r"\(by\s+\[@?([^\]]+)\]\(([^)]+)\)\)", head)
            author, author_url = (am.group(1), am.group(2)) if am else (None, None)
            pm = re.search(r"\*\*Prompt:\*\*\s*\n+\x60\x60\x60[^\n]*\n(.*?)\n\x60\x60\x60", chunk, re.S)
            prompt = pm.group(1).strip() if pm else None
            im = re.search(r"<img src=\"(https://[^\"]+)\"", chunk)
            rel = os.path.relpath(path, d).replace(os.sep, "/")
            out.append(item(src, title=title, prompt=prompt, author=author, author_url=author_url,
                            original_url=original_url, source_url=gh_blob(src, rel),
                            image_url=abs_image(im.group(1)) if im else None))
    return out


def p_wuyoscar(src, d):
    """wuyoscar: docs/community-prompt-picks.json, structured array."""
    path = os.path.join(d, "docs", "community-prompt-picks.json")
    if not os.path.isfile(path):
        return []
    data = jload(path)
    out = []
    for row in data:
        if not isinstance(row, dict):
            continue
        prompt = row.get("prompt")
        title = row.get("title")
        plat = row.get("platform")
        out.append(item(src, title=title, prompt=prompt, category_hint=row.get("category"),
                        author=("@" + plat) if plat else None,
                        original_url=row.get("source_url"),
                        source_url=gh_blob(src, "docs/community-prompt-picks.json"),
                        tags=[row.get("source_title")] if row.get("source_title") else []))
    return out


def p_zerolu(src, d):
    """ZeroLu: README '### Title' sections with **Prompt:** block and **Source:** line."""
    path = os.path.join(d, "README.md")
    if not os.path.isfile(path):
        return []
    md = open(path, encoding="utf-8", errors="ignore").read()
    out = []
    parts = re.split(r"(?m)^###\s+", md)
    for chunk in parts[1:]:
        title = chunk.split("\n", 1)[0].strip()
        if title.lower() in ("sponsor", "table of contents"):
            continue
        pm = re.search(r"\*\*Prompt:\*\*\s*\n+\x60\x60\x60[^\n]*\n(.*?)\n\x60\x60\x60", chunk, re.S)
        prompt = pm.group(1).strip() if pm else None
        sm = re.search(r"(?:\*\*Source:\*\*|\*Source:)\s*\[([^\]]+)\]\(([^)]+)\)", chunk)
        author, original_url = (sm.group(1), sm.group(2)) if sm else (None, None)
        im = re.search(r"<img[^>]+src=\"(https://[^\"]+)\"", chunk)
        out.append(item(src, title=title, prompt=prompt, author=author, original_url=original_url,
                        source_url=gh_blob(src, "README.md"),
                        image_url=abs_image(im.group(1)) if im else None))
    return out


def p_vane(src, d):
    """Vane: resource only, no codified prompts; emit one link item for visibility."""
    return [item(src, title="Vane GPT Image Skills（开源玩法合集）",
                 summary="7 个 GPT Image 2.6 开源生图 Skill 合集，含示例与说明。",
                 source_url="https://github.com/" + src["repo"], full=False)]


PARSERS = {k[2:]: v for k, v in globals().items() if k.startswith("p_")}


# ---------------------------------------------------------------- categorize
CAT_RULES = [
    ("海报 / 排版", ["poster", "typography", "logo", "封面", "海报", "字体", "排版", "banner", "editorial", "广告", "advertis"]),
    ("GIF / 动画", ["gif", "animation", "animate", "loop", "动画", "循环", "sprite", "帧", "frame"]),
    ("SVG / 图标", ["svg", "icon", "图标", "vector", "矢量", "markup"]),
    ("人像 / 摄影", ["portrait", "photograph", "photo", "人像", "摄影", "写真", "自拍"]),
    ("角色 / 一致性", ["character", "consistency", "角色", "人物", "一致性", "三视图", "表情包"]),
    ("编辑 / 局部修改", ["edit", "markup", "remove", "recolor", "编辑", "修改", "换色", "移除", "抠图", "透明"]),
    ("信息图 / UI", ["infographic", "ui ", "interface", "信息图", "界面", "图表", "slide", "ppt", "演示"]),
    ("电商 / 产品", ["product", "ecommerce", "e-commerce", "商品", "产品", "电商", "包装"]),
    ("漫画 / 故事", ["comic", "storyboard", "漫画", "分镜", "故事", "绘本"]),
    ("3D / 插画", ["3d", "isometric", "illustration", "插画", "像素", "pixel"]),
]


def categorize(it):
    hay = " ".join(str(it.get(k) or "") for k in ("title", "title_zh", "summary", "category_hint", "prompt")).lower()
    for cat, kws in CAT_RULES:
        if any(k in hay for k in kws):
            return cat
    return "其他案例"


# ---------------------------------------------------------------- fetch
def fetch(sources, src_dir, do_fetch):
    os.makedirs(src_dir, exist_ok=True)
    for s in sources:
        d = os.path.join(src_dir, s["repo"].replace("/", "__"))
        s["_dir"] = d
        if s["mode"] == "skip":
            continue
        if do_fetch:
            try:
                if os.path.isdir(os.path.join(d, ".git")):
                    subprocess.run(["git", "-C", d, "fetch", "-q", "--depth", "1", "origin"], check=True, timeout=600)
                    subprocess.run(["git", "-C", d, "reset", "-q", "--hard", "FETCH_HEAD"], check=True)
                else:
                    subprocess.run(["git", "clone", "-q", "--depth", "1",
                                    "https://github.com/%s.git" % s["repo"], d], check=True, timeout=600)
            except Exception as e:  # noqa: BLE001
                log("! fetch failed for %s: %s" % (s["repo"], e))
        s["_branch"] = s.get("branch", "main")


# ---------------------------------------------------------------- main
def main():
    args = sys.argv[1:]
    src_dir = args[args.index("--src") + 1] if "--src" in args else os.path.join(ROOT, ".cache", "sources")
    sources = load_sources(os.path.join(ROOT, "sources.yml"))
    fetch(sources, src_dir, "--no-fetch" not in args)

    removed = set(jload(REMOVED)) if os.path.exists(REMOVED) else set()
    db = jload(DATA) if os.path.exists(DATA) else {"cases": []}
    cases = db.get("cases", [])

    items, report = [], {}
    for s in sources:
        if s["mode"] == "skip" or s.get("parser") in (None, "", "none"):
            report[s["id"]] = {"status": "skipped"}
            continue
        fn = PARSERS.get(s["parser"])
        if not fn or not os.path.isdir(s.get("_dir", "")):
            report[s["id"]] = {"status": "error", "error": "parser or checkout missing"}
            log("! %s: parser or checkout missing" % s["id"])
            continue
        try:
            got = [it for it in fn(s, s["_dir"]) if it.get("title") or it.get("prompt")]
            for it in got:
                it["license"] = it.pop("license_override", None) or s["license"]
                if s["mode"] == "link-only":
                    it["full"] = False
            items.extend(got)
            report[s["id"]] = {"status": "ok", "parsed": len(got), "mode": s["mode"]}
            log("%s: parsed %d" % (s["id"], len(got)))
        except Exception as e:  # noqa: BLE001
            report[s["id"]] = {"status": "error", "error": "%s: %s" % (type(e).__name__, e)}
            log("! %s parser failed: %s" % (s["id"], e))
            traceback.print_exc()

    for it in items:
        it["_fp"] = fp(it["prompt"])
        it["_sh"] = shingles(it["prompt"]) if it["prompt"] else set()
        it["_sid"] = status_id(it["original_url"])

    # union-find clustering
    parent = list(range(len(items)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    by_fp, by_sid = {}, {}
    for i, it in enumerate(items):
        if it["_fp"]:
            if it["_fp"] in by_fp:
                union(i, by_fp[it["_fp"]])
            by_fp.setdefault(it["_fp"], i)
        if it["_sid"]:
            by_sid.setdefault(it["_sid"], []).append(i)
    for idx in by_sid.values():
        for a in idx:
            for b in idx:
                if a < b and (not items[a]["_sh"] or not items[b]["_sh"] or jaccard(items[a]["_sh"], items[b]["_sh"]) >= 0.3):
                    union(a, b)
    order = sorted((i for i in range(len(items)) if len(items[i]["_sh"]) >= 8), key=lambda i: len(items[i]["_sh"]))
    for x, a in enumerate(order):
        la = len(items[a]["_sh"])
        for b in order[x + 1:]:
            if len(items[b]["_sh"]) * 0.75 > la:
                break
            if items[a]["source"] == items[b]["source"]:
                continue
            if jaccard(items[a]["_sh"], items[b]["_sh"]) >= 0.8:
                union(a, b)
    clusters = {}
    for i in range(len(items)):
        clusters.setdefault(find(i), []).append(items[i])

    key_to_case = {}
    for c in cases:
        for k in c.get("keys", []):
            key_to_case.setdefault(k, c)
    added = 0
    src_meta = {s["id"]: s for s in sources}
    for members in clusters.values():
        keys = sorted({("fp:" + m["_fp"]) for m in members if m["_fp"]} |
                      {("x:" + m["_sid"]) for m in members if m["_sid"]} |
                      {("src:" + m["source_url"]) for m in members if m["source_url"]})
        if any(k in removed for k in keys):
            continue
        existing = next((key_to_case[k] for k in keys if k in key_to_case), None)
        members.sort(key=lambda m: (not m["full"], -(len(m["prompt"] or "")), m["source"]))
        p = members[0]
        if existing is None:
            cid = hashlib.sha1(keys[0].encode()).hexdigest()[:10] if keys else hashlib.sha1(
                (p["title"] or "").encode()).hexdigest()[:10]
            if cid in removed:
                continue
            existing = {"id": cid, "added_at": TODAY, "keys": []}
            cases.append(existing)
            added += 1
        c = existing
        c["keys"] = sorted(set(c.get("keys", [])) | set(keys))
        for k in c["keys"]:
            key_to_case.setdefault(k, c)
        was_full = c.get("mode") == "full"
        if (p["full"] and not was_full) or not c.get("source"):
            c["mode"] = "full" if p["full"] else "link-only"
            c["prompt"] = p["prompt"] if p["full"] else None
            c["source"] = {"id": p["source"], "repo": src_meta[p["source"]]["repo"],
                           "url": p["source_url"], "license": p["license"]}
            c["author"] = {"name": p["author"], "url": p["author_url"]}
        c["title"] = c.get("title") or first(*[m["title"] for m in members])
        if not c.get("original_url"):
            c["original_url"] = first(*[m["original_url"] for m in members])
        if c.get("mode") == "full" and not c.get("image"):
            c["image"] = next((m["image_url"] for m in members if m["full"] and m["image_url"]), None)
        c.setdefault("category", categorize(p))
        also = {(a["source"], a["url"]) for a in c.get("also_in", [])}
        for m in members:
            if m["source"] != c["source"]["id"] and m["source_url"]:
                also.add((m["source"], m["source_url"]))
        c["also_in"] = [{"source": s, "url": u} for s, u in sorted(also)]

    cases = [c for c in cases if c["id"] not in removed and not any(k in removed for k in c.get("keys", []))]
    for c in cases:
        c.setdefault("image", None)
        c.setdefault("category", "其他案例")
    cases.sort(key=lambda c: (c["added_at"], c["id"]))

    counts = {}
    for c in cases:
        sid = c["source"]["id"]
        counts.setdefault(sid, {"full": 0, "link-only": 0})
        counts[sid][c["mode"]] += 1

    db = {
        "name": "awesome-gpt-images-2.6",
        "model": "gpt-image-2.6 (Flare / Sunburst)",
        "updated_at": TODAY if added or not db.get("updated_at") else db["updated_at"],
        "count": len(cases),
        "sources": [{k: v for k, v in s.items() if not k.startswith("_")} for s in sources],
        "source_counts": counts,
        "cases": cases,
    }
    os.makedirs(os.path.dirname(DATA), exist_ok=True)
    with open(DATA, "w", encoding="utf-8") as f:
        json.dump(db, f, ensure_ascii=False, indent=1)
        f.write("\n")
    with open(os.path.join(ROOT, "data", "sync-report.json"), "w", encoding="utf-8") as f:
        json.dump({"added": added, "total": len(cases), "sources": report}, f, ensure_ascii=False, indent=1)
        f.write("\n")

    write_index(db)
    update_readme(db)

    with open(os.path.join(ROOT, ".sync-summary"), "w") as f:
        f.write("sync: +%d new cases (total %d)" % (added, len(cases)))
    log("added %d, total %d" % (added, len(cases)))


def write_index(db):
    """Human-readable Markdown index of all synced cases, grouped by category."""
    lines = [
        "# 自动同步案例库（GPT Image 2.6）",
        "",
        "> 本页由 GitHub Actions 从多个公开上游仓库每日自动合并生成，按提示词去重并保留作者与来源署名。",
        "> 共 **%d** 条案例，最后同步：**%s**。结构化数据见 `data/cases.json`。" % (db["count"], db["updated_at"]),
        "",
        "## 案例目录",
        "",
    ]
    by_cat = {}
    for c in db["cases"]:
        by_cat.setdefault(c["category"], []).append(c)
    for cat in sorted(by_cat):
        lines.append("### %s（%d）" % (cat, len(by_cat[cat])))
        lines.append("")
        for c in by_cat[cat]:
            title = c.get("title") or c["id"]
            url = c.get("original_url") or c["source"]["url"]
            au = (c.get("author") or {}).get("name")
            bits = ["- [%s](%s)" % (title, url)]
            if au:
                bits.append(" — %s" % au)
            bits.append(" · 来源 `%s`" % c["source"]["id"])
            if c["mode"] == "link-only":
                bits.append(" · 仅链接")
            lines.append("".join(bits))
        lines.append("")
    lines += ["## 来源统计", "", "| 来源仓库 | 许可 | 完整提示词 | 仅链接 |", "|---|---|---:|---:|"]
    smap = {s["id"]: s for s in db["sources"]}
    for sid, c in sorted(db["source_counts"].items(), key=lambda x: -(x[1]["full"] + x[1]["link-only"])):
        s = smap.get(sid, {})
        lines.append("| [%s](https://github.com/%s) | %s | %d | %d |" %
                     (sid, s.get("repo", ""), s.get("license", ""), c["full"], c["link-only"]))
    lines.append("")
    with open(INDEX, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def _md_escape(s):
    return str(s).replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def _case_image(c):
    for k in ("image", "thumbnail", "poster_url", "img", "image_url"):
        v = c.get(k)
        if isinstance(v, str) and v.startswith("http"):
            return v
    return None


def _first_val(*vals):
    for v in vals:
        if v:
            return v
    return None


def _case_title(c):
    return _first_val(c.get("title_zh"), c.get("title"), c.get("title_en"), c.get("id"))


def _case_url(c):
    return _first_val(c.get("original_url"), c.get("url"))


def _case_author(c):
    a = c.get("author")
    if isinstance(a, dict):
        return a.get("name")
    return a


def _case_source(c):
    s = c.get("source")
    return s.get("id") if isinstance(s, dict) else s


def update_readme(db):
    """Refresh the auto-managed sync block: embed a browsable, image+prompt
    gallery (cases directly visible on README open) while keeping full-index
    links. Images are remote URLs (no repo bytes); prompts use expandable
    details blocks. Block position in the README is preserved."""
    gallery_link = " 与 [GALLERY.md](GALLERY.md)" if os.path.exists(os.path.join(ROOT, "GALLERY.md")) else ""
    cases = db.get("cases", [])
    # prefer image+prompt cases so the preview is truly visual; fall back to
    # prompt cases if there are too few illustrated ones
    pool = [c for c in cases if _case_image(c) and c.get("prompt")]
    if len(pool) < 12:
        pool = [c for c in cases if c.get("prompt")] or cases
    by_cat = {}
    for c in pool:
        by_cat.setdefault(c.get("category") or "其他案例", []).append(c)

    model = db.get("model")
    if not model:
        try:
            model = REPO_MODEL
        except NameError:
            model = db.get("name") or "多上游 GitHub 仓库"

    PER_CAT = 10
    MAX_TOTAL = 30
    preview = []
    shown = 0
    for cat in sorted(by_cat, key=lambda k: -len(by_cat[k])):
        rows = by_cat[cat]
        block = ["### %s（%d）" % (cat, len(rows)), ""]
        took = 0
        for c in rows:
            if took >= PER_CAT or shown >= MAX_TOTAL:
                break
            title = _md_escape(_case_title(c) or c.get("id"))
            url = _case_url(c)
            au = _case_author(c)
            src = _case_source(c)
            meta = []
            if au:
                meta.append("@%s" % _md_escape(str(au)))
            if src:
                meta.append("来源 `%s`" % src)
            if url and isinstance(url, str) and url.startswith("http"):
                head = "**[ %s ](%s)**" % (title, url)
            else:
                head = "**%s**" % title
            if meta:
                head += " · " + " · ".join(meta)
            block.append(head)
            block.append("")
            img = _case_image(c)
            if img:
                block.append('<img src="%s" width="240" alt="%s" />' % (img, _md_escape(title)))
                block.append("")
            prompt = (c.get("prompt") or "").strip()
            if prompt:
                block.append("<details open><summary>📝 提示词（点击折叠/展开）</summary>")
                block.append("")
                block.append("```text")
                block.append(prompt)
                block.append("```")
                block.append("")
                block.append("</details>")
                block.append("")
            block.append("---")
            block.append("")
            took += 1
            shown += 1
        preview.extend(block)
        if shown >= MAX_TOTAL:
            preview.append("> 以上为图文速览（每类最多 %d 条，共 %d 条）。完整 **%d** 条见 [SYNCED_CASES.md](SYNCED_CASES.md)%s。" % (PER_CAT, shown, len(cases), gallery_link))
            preview.append("")
            break

    lines = [
        SEC_START,
        "## 自动同步案例库（%s）" % model,
        "",
        "> 由 GitHub Actions 每日从多个公开仓库合并、去重、署名后自动生成。图片为原帖/官方外链，提示词点开即可复制。",
        "",
        "**当前合计 %d 条案例**（%s 更新）· 完整索引见 [SYNCED_CASES.md](SYNCED_CASES.md)%s，结构化数据见 `data/cases.json`。" % (db["count"], db["updated_at"], gallery_link),
        "",
        "### 🖼️ 图文案例速览（打开即看）",
        "",
    ] + preview + [
        "同步逻辑见 `scripts/sync.py`，上游清单见 `sources.yml`，可在 Actions 页面手动触发。",
        SEC_END,
    ]
    section = "\n".join(lines)
    path = os.path.join(ROOT, "README.md")
    try:
        md = open(path, encoding="utf-8").read()
    except Exception:  # noqa: BLE001
        md = "# Collection\n"
    if SEC_START in md and SEC_END in md:
        md = md.split(SEC_START)[0] + section + md.split(SEC_END)[1]
    else:
        md = md.rstrip("\n") + "\n\n---\n\n" + section + "\n"
    with open(path, "w", encoding="utf-8") as f:
        f.write(md)

if __name__ == "__main__":
    main()
