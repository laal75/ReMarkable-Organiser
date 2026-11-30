#!/usr/bin/env python3
"""Summarise and tag every document in the inventory with a local LM Studio
model. Reads the backup only; nothing leaves this PC.

  PDFs/EPUBs: contents list + text of the first pages (page images if there is
              no text, e.g. comics and scans) + online subjects from lookup.py
  notebooks:  the first two pages with ink and the last one, drawn as images

usage: python3 summarize.py <backup>/xochitl <catalogue_dir> [--limit N] [--ids a,b]
         [--model NAME] [--workers 2] [--redo]
Results are cached in <catalogue_dir>/ai/<id>.json, so it can be stopped and rerun.
"""
import base64
import concurrent.futures as cf
import io
import json
import os
import re
import sys
import threading
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rmlines  # noqa: E402

import settings  # noqa: E402

LM_URL = settings.LM_URL
DEFAULT_MODEL = settings.LM_MODEL

# Tags to start the shared pool with, when it is empty: yours in settings.json ("suggested_tags")
SUGGESTED_TAGS = settings.get("suggested_tags", (
    "language-learning, linguistics, religion, mythology, history, philosophy, psychology, science, "
    "physics, nature, electronics, programming, ai, art, drawing-reference, architecture, comics, fiction, "
    "poetry, literature, rpg, video-games, game-guide, survival, diy, home, legal, finance, planner, "
    "calendar, journal, notes, sketches"))

SYSTEM = (
    "You catalogue the documents on someone's e-ink tablet so they can be found and sorted later. "
    "You get a document's name, folder and some of its content (text or page images, handwriting included). "
    "Reply with JSON only, no other text, in this shape:\n"
    '{"summary": "one or two plain sentences on what this document is and covers", '
    '"tags": ["3 to 6 short lowercase tags"], '
    '"type": "book | comic | notebook-notes | worksheet | form | manual | guide | planner | article | other"}\n'
    "TAG POOL (tags already in use, with how many documents have each): {pool}\n"
    "Take tags from the pool whenever one fits, even loosely. Make up a new tag only when nothing in the pool "
    "covers the subject; it then joins the pool for the next documents. Keep new tags short and general "
    "(a subject, not a title), singular or plural to match the pool, hyphens instead of spaces. "
    "Base everything on what you are shown; if the content is unreadable or blank, say so in the summary "
    "and tag from the name and folder.")


class TagPool:
    """Tags the AI has used so far, shared by every document and saved to tags.json,
    so later documents reuse earlier tags and new ones are remembered."""

    def __init__(self, path, seed_tags=()):
        self.path = path
        self.lock = threading.Lock()
        self.counts = {}
        if os.path.exists(path):
            self.counts = json.load(open(path, encoding="utf-8"))
        for t in seed_tags:
            self.counts.setdefault(t, 0)

    def prompt_text(self):
        with self.lock:
            items = sorted(self.counts.items(), key=lambda kv: (-kv[1], kv[0]))
        return ", ".join(f"{t} ({n})" if n else t for t, n in items)

    def _match(self, tag):
        """Reuse an existing tag that differs only by a plural s or hyphens."""
        if tag in self.counts:
            return tag
        flat = tag.replace("-", "")
        for t in self.counts:
            tf = t.replace("-", "")
            if tf == flat or tf == flat + "s" or tf + "s" == flat:
                return t
        return tag

    def add(self, tags):
        """Records a document's tags; returns them mapped onto the pool and which were new."""
        with self.lock:
            out, new = [], []
            for t in tags:
                t = self._match(t)
                if t in out:
                    continue
                if t not in self.counts:
                    new.append(t)
                self.counts[t] = self.counts.get(t, 0) + 1
                out.append(t)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(dict(sorted(self.counts.items())), f, indent=1)
            os.replace(tmp, self.path)
            return out, new


print_lock = threading.Lock()


def log(*a):
    with print_lock:
        print(*a, flush=True)


def png_data_url(img, max_side=1100):
    img = img.convert("L")
    if max(img.size) > max_side:
        s = max_side / max(img.size)
        img = img.resize((int(img.size[0] * s), int(img.size[1] * s)))
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


# ---------- material for each kind of document ----------

def page_ids_of(content):
    if content.get("cPages"):
        pages = [p for p in content["cPages"].get("pages", []) if not p.get("deleted")]
        pages.sort(key=lambda p: (p.get("idx") or {}).get("value", ""))
        return [p["id"] for p in pages]
    return content.get("pages") or []


def inked_pages(src, uid, page_ids):
    """[(page number, page)] for pages that have handwriting or typed text."""
    out = []
    for n, pid in enumerate(page_ids):
        path = os.path.join(src, uid, pid + ".rm")
        if not os.path.exists(path):
            continue
        try:
            pg = rmlines.read_page(path)
        except Exception:
            continue
        if pg["strokes"] or pg["text"].strip():
            out.append((n + 1, pg))
    return out


def notebook_material(src, uid, content):
    page_ids = page_ids_of(content)
    inked = []  # (page number, page)
    inked = inked_pages(src, uid, page_ids)
    picks = inked[:2] + (inked[-1:] if len(inked) > 2 else [])
    images, text = [], []
    for n, pg in picks:
        if pg["text"].strip():
            text.append(f"[typed text on page {n}]\n{pg['text'][:1500]}")
        for img in rmlines.render(pg, band_height=2400, max_bands=1):
            images.append((f"page {n}", img))
    note = f"{len(page_ids)} pages, {len(inked)} with writing; showing pages " + \
        ", ".join(str(n) for n, _ in picks) if picks else f"{len(page_ids)} pages, all blank"
    return note, "\n\n".join(text), images


def book_material(src, uid, kind, content=None):
    import fitz  # PyMuPDF

    fitz.TOOLS.mupdf_display_errors(False)  # e-book style sheet warnings
    path = os.path.join(src, f"{uid}.{kind}")
    if not os.path.exists(path):
        return "file missing from backup", "", []
    doc = fitz.open(path)
    parts = []
    toc = doc.get_toc(simple=True)[:40]
    if toc:
        parts.append("Contents:\n" + "\n".join(("  " * (lvl - 1)) + t.strip() for lvl, t, _ in toc))
    text_len = 0
    for i in range(min(doc.page_count, 12)):
        t = doc[i].get_text().strip()
        if len(t) < 80:
            continue
        parts.append(f"[page {i + 1}]\n{t[:1800]}")
        text_len += len(t)
        if text_len > 3500:
            break
    images = []
    if text_len < 300:  # comics, scans: look at the pages instead
        from PIL import Image
        n = doc.page_count
        # cover, a page where the contents usually are, and one from the middle
        for i in sorted({0, min(5, n - 1), n // 2}):
            page = doc[i]
            # about 1100 px on the long side, so printed text stays readable
            zoom = 1100 / max(page.rect.width, page.rect.height, 1)
            pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
            images.append((f"page {i + 1}", Image.frombytes("RGB", (pix.width, pix.height), pix.samples)))
    note = f"{doc.page_count} pages" + ("; little text, page images attached" if images else "")
    # Handwriting added on the tablet lives in separate .rm files, not in the PDF.
    marked = inked_pages(src, uid, page_ids_of(content or {}))
    if marked:
        note += f"; handwritten notes on {len(marked)} page(s): " + ", ".join(str(n) for n, _ in marked[:15])
        for n, pg in marked[:2]:
            if pg["text"].strip():
                parts.append(f"[typed note on page {n}]\n{pg['text'][:800]}")
            for img in rmlines.render(pg, band_height=2400, max_bands=1):
                images.append((f"handwritten notes on page {n} (ink only, without the printed page)", img))
        images = images[-4:] if len(images) > 4 else images
    return note, "\n\n".join(parts)[:6000], images


def online_subjects(cat, uid):
    path = os.path.join(cat, "lookups", uid + ".json")
    if not os.path.exists(path):
        return None
    rec = json.load(open(path, encoding="utf-8"))
    m = rec.get("match") or {}
    if not rec.get("matched") or not m.get("subjects"):
        return None
    return m


# ---------- model call ----------

def ask_model(model, prompt_text, images, system):
    content = [{"type": "text", "text": prompt_text}]
    for label, img in images[:4]:
        content.append({"type": "text", "text": f"({label})"})
        content.append({"type": "image_url", "image_url": {"url": png_data_url(img)}})
    body = {"model": model, "temperature": 0.2, "max_tokens": 3000,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}]}
    req = urllib.request.Request(LM_URL, json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=600) as r:
        resp = json.load(r)
    msg = resp["choices"][0]["message"]
    text = (msg.get("content") or "").strip() or (msg.get("reasoning_content") or "")
    m = re.search(r"\{.*\}", re.sub(r"<think>.*?</think>", "", text, flags=re.S), re.S)
    if not m:
        raise ValueError("no JSON in reply: " + text[:200])
    out = json.loads(m.group(0))
    tags = [re.sub(r"[^a-z0-9-]+", "-", str(t).lower()).strip("-") for t in out.get("tags") or []]
    return {"summary": str(out.get("summary", "")).strip(), "tags": [t for t in tags if t][:6],
            "type": str(out.get("type", "")).strip(), "usage": resp.get("usage")}


def process(src, cat, row, model, pool):
    uid = row["id"]
    content = {}
    try:
        content = json.load(open(os.path.join(src, uid + ".content"), encoding="utf-8"))
    except (OSError, ValueError):
        pass
    if row["kind"] == "notebook":
        note, text, images = notebook_material(src, uid, content)
    else:
        note, text, images = book_material(src, uid, row["kind"], content)
    online = online_subjects(cat, uid)
    lines = [f"Name: {row['name']}", f"Folder: {row['folder'] or '(top level)'}", f"Kind: {row['kind']}, {note}"]
    if row.get("title") and row["title"] != row["name"]:
        lines.append(f"Built-in title: {row['title']}")
    if row.get("authors"):
        lines.append(f"Built-in author: {row['authors']}")
    if row.get("tags"):
        lines.append(f"Existing tags: {row['tags']}")
    if online:
        lines.append(f"Online catalogue match: {online['match_title']} by {online['match_authors']} "
                     f"({online['year']}); subjects: {'; '.join(online['subjects'][:25])}")
    if text:
        lines.append("\nContent:\n" + text)
    if images:
        lines.append(f"\n{len(images[:4])} page image(s) follow.")
    t0 = time.time()
    result = ask_model(model, "\n".join(lines), images, SYSTEM.replace("{pool}", pool.prompt_text()))
    result["tags"], result["new_tags"] = pool.add(result["tags"])
    result.update({"id": uid, "model": model, "seconds": round(time.time() - t0, 1),
                   "images": len(images[:4]), "online_subjects": (online or {}).get("subjects", [])[:25]})
    return result


def main():
    a = sys.argv[1:]
    if len(a) < 2:
        sys.exit(__doc__)
    src, cat = a[0], a[1]

    def opt(name, default=None):
        return a[a.index(name) + 1] if name in a else default
    model = opt("--model", DEFAULT_MODEL)
    workers = int(opt("--workers", 2))
    limit = int(opt("--limit")) if opt("--limit") else None
    ids = set(opt("--ids").split(",")) if opt("--ids") else None
    redo = "--redo" in a

    rows = json.load(open(os.path.join(cat, "inventory.json"), encoding="utf-8"))
    todo = [r for r in rows if r["kind"] != "folder" and not r["folder"].startswith("Trash")]
    if ids:
        todo = [r for r in todo if r["id"] in ids]
    out_dir = os.path.join(cat, "ai")
    os.makedirs(out_dir, exist_ok=True)
    if not redo:
        todo = [r for r in todo if not os.path.exists(os.path.join(out_dir, r["id"] + ".json"))]
    todo = todo[:limit]
    log(f"{len(todo)} documents to summarise with {model} ({workers} at a time)")

    # Seed the pool with the starter list, the tablet's own tags, and tags from earlier runs.
    pool = TagPool(os.path.join(cat, "tags.json"), [t.strip() for t in SUGGESTED_TAGS.split(",")])
    if not os.path.exists(pool.path):
        for r in rows:
            for t in filter(None, (r.get("tags") or "").split(", ")):
                pool.counts.setdefault(t.lower(), 0)
        for name in os.listdir(out_dir):
            if name.endswith(".json"):
                pool.add(json.load(open(os.path.join(out_dir, name), encoding="utf-8")).get("tags", []))

    def run(row):
        try:
            res = process(src, cat, row, model, pool)
        except Exception as e:
            log(f"  ! {row['name'][:60]}: {e}")
            return
        with open(os.path.join(out_dir, row["id"] + ".json"), "w", encoding="utf-8") as f:
            json.dump(res, f, indent=1, ensure_ascii=False)
        new = f"  new: {', '.join(res['new_tags'])}" if res["new_tags"] else ""
        log(f"{res['seconds']:5.1f}s {row['kind']:8} {row['name'][:45]:45} [{', '.join(res['tags'])}]{new}")

    with cf.ThreadPoolExecutor(workers) as ex:
        list(ex.map(run, todo))


if __name__ == "__main__":
    main()
