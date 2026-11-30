#!/usr/bin/env python3
"""Suggest a folder layout for the tablet with the local LM Studio models.

  python3 folders.py <catalogue_dir> scheme   # one call: design the folder tree -> folder-scheme.json
  python3 folders.py <catalogue_dir> place    # one call per document: pick its folder -> placements/<id>.json
     [--model NAME] [--workers 2] [--limit N] [--redo]

Uses names, current folders, summaries and the tags from tags-final.json
(your edits in the tag browser). Reads files on this PC only.
"""
import concurrent.futures as cf
import json
import os
import re
import sys
import threading
import time
import urllib.request
from collections import Counter, defaultdict

import settings  # noqa: E402

LM_URL = settings.LM_URL
SCHEME_MODEL = settings.get("scheme_model", settings.LM_MODEL)
PLACE_MODEL = settings.get("place_model", settings.LM_MODEL)
log_lock = threading.Lock()
THINK = "--think" in sys.argv   # placement runs without thinking unless --think is given


def log(*a):
    with log_lock:
        print(*a, flush=True)


def chat(model, system, user, max_tokens=8000, timeout=1800, think=True):
    body = {"model": model, "temperature": 0.2, "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    if not think:
        body["reasoning_effort"] = "none"   # answer straight away: much faster for simple choices
    req = urllib.request.Request(LM_URL, json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        resp = json.load(r)
    choice = resp["choices"][0]
    msg = choice["message"]
    text = (msg.get("content") or "").strip()
    if not text:  # the thinking ran out of room before the answer
        raise ValueError(f"no answer (finish_reason={choice.get('finish_reason')}, usage={resp.get('usage')})")
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("no JSON in reply: " + text[:300])
    return json.loads(m.group(0)), resp.get("usage")


def load(cat):
    inv = json.load(open(os.path.join(cat, "inventory.json"), encoding="utf-8"))
    tags = json.load(open(os.path.join(cat, "tags-final.json"), encoding="utf-8"))
    docs = []
    for r in inv:
        if r["kind"] == "folder" or r["folder"] == "Trash" or r["folder"].startswith("Trash/"):
            continue
        p = os.path.join(cat, "ai", r["id"] + ".json")
        ai = json.load(open(p, encoding="utf-8")) if os.path.exists(p) else {}
        docs.append({"id": r["id"], "name": r["name"].strip(), "folder": r["folder"], "kind": r["kind"],
                     "type": ai.get("type", ""), "summary": ai.get("summary", ""), "tags": tags.get(r["id"], [])})
    return docs


SCHEME_SYSTEM = """You design the folder layout for the documents on someone's reMarkable e-ink tablet.
The screen is small, so the layout must be easy to browse by tapping: few top-level folders, short names.
Rules:
- 8 to 16 top-level folders. At most 2 levels deep (e.g. "Languages/Latin").
- Keep an existing folder name when it already works; rename or merge folders that are vague, misspelled or tiny.
- Every document must clearly belong somewhere; no "Misc" unless truly unavoidable.
- A folder should hold at least 3 documents; a subfolder is worth it only for 4 or more.
- Keep personal paperwork (legal, house, money) together and apart from reading material.
- Keep handwritten notebooks near the subject they are about, not in a separate "Notebooks" folder.
- Keep the user's D&D / ghostwriter play material together.
Reply with JSON only:
{"folders": [{"path": "Top/Sub", "about": "what goes here, one short line"}], "notes": "two or three sentences on the main changes"}"""


def scheme(cat, model):
    docs = load(cat)
    by_folder = defaultdict(list)
    for d in docs:
        by_folder[d["folder"]].append(d)
    lines = ["Current folders (document count; most used tags):"]
    for f in sorted(by_folder, key=str.lower):
        c = Counter(t for d in by_folder[f] for t in d["tags"])
        lines.append(f"- {f or '(top level, no folder)'} ({len(by_folder[f])}; {', '.join(t for t, _ in c.most_common(5))})")
    lines.append("\nAll documents (current folder | kind/type | name | tags):")
    for d in docs:
        lines.append(f"{d['folder'] or '-'} | {d['kind']}/{d['type']} | {d['name'][:60]} | {', '.join(d['tags'])}")
    t0 = time.time()
    out, usage = chat(model, SCHEME_SYSTEM, "\n".join(lines), max_tokens=30000)
    paths = []
    for f in out.get("folders", []):
        p = "/".join(s.strip() for s in str(f.get("path", "")).split("/") if s.strip())
        if p and p not in [x["path"] for x in paths]:
            paths.append({"path": p, "about": str(f.get("about", "")).strip()})
    # make sure every parent of a subfolder is listed too
    for f in list(paths):
        if "/" in f["path"]:
            parent = f["path"].split("/")[0]
            if parent not in [x["path"] for x in paths]:
                paths.append({"path": parent, "about": ""})
    res = {"model": model, "seconds": round(time.time() - t0), "folders": paths,
           "notes": out.get("notes", ""), "usage": usage}
    json.dump(res, open(os.path.join(cat, "folder-scheme.json"), "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    log(f"{len(paths)} folders in {res['seconds']}s:")
    for f in sorted(paths, key=lambda x: x["path"].lower()):
        log(f"  {f['path']:40} {f['about']}")
    log("notes:", res["notes"])


PLACE_SYSTEM = """You put one document from an e-ink tablet into the right folder.
Pick exactly one folder path from the list you are given (prefer the most specific fitting subfolder).
If the document's current folder is in the list and fits, keep it.
Reply with JSON only: {"folder": "exact path from the list", "confidence": "high | medium | low", "why": "a few words"}"""


def _n(x):
    return "/".join(re.sub(r"\s+", " ", part).strip().lower() for part in str(x).split("/") if part.strip())


def match_path(raw, paths):
    """The listed folder path the model meant, ignoring case, extra spaces and copied descriptions."""
    raw = str(raw or "").strip().strip("-").strip()
    for cand in (raw, raw.split(":")[0], re.sub(r"\s*\(.*?\)\s*$", "", raw)):
        hit = [p for p in paths if _n(p) == _n(cand)]
        if hit:
            return hit[0]
    return None


def place(cat, model, workers, limit, redo, scheme_file="folder-scheme.json", only_loose=False):
    sch = json.load(open(os.path.join(cat, scheme_file), encoding="utf-8"))
    paths = [f["path"] for f in sch["folders"]]
    folder_text = "\n".join(f"- {f['path']}: {f['about']}" for f in sch["folders"])
    out_dir = os.path.join(cat, "placements")
    os.makedirs(out_dir, exist_ok=True)
    docs = load(cat)
    if only_loose:
        docs = [d for d in docs if d["folder"] == ""]
    todo = [d for d in docs if redo or not os.path.exists(os.path.join(out_dir, d["id"] + ".json"))][:limit]
    log(f"{len(todo)} documents to place into {len(paths)} folders with {model}")
    lower = {p.lower(): p for p in paths}

    def one(d):
        user = (f"Folders:\n{folder_text}\n\nDocument:\nName: {d['name']}\nCurrent folder: {d['folder'] or '(top level)'}\n"
                f"Kind: {d['kind']} / {d['type']}\nTags: {', '.join(d['tags'])}\nSummary: {d['summary']}")
        t0 = time.time()
        try:
            out, _ = chat(model, PLACE_SYSTEM, user, max_tokens=3000, timeout=600, think=THINK)
        except Exception as e:
            log(f"  ! {d['name'][:50]}: {e}")
            return
        f = match_path(out.get("folder", ""), paths)
        valid = f is not None
        if f == "(top level)":
            f = ""
        res = {"id": d["id"], "from": d["folder"], "to": f if valid else None, "raw": out.get("folder"),
               "confidence": out.get("confidence", ""), "why": out.get("why", ""), "model": model,
               "seconds": round(time.time() - t0, 1), "thinking": THINK}
        json.dump(res, open(os.path.join(out_dir, d["id"] + ".json"), "w", encoding="utf-8"), indent=1, ensure_ascii=False)
        arrow = "=" if res["to"] == d["folder"] else "->"
        log(f"{res['seconds']:5.1f}s {d['name'][:40]:40} {d['folder'] or '(top)'} {arrow} {res['to'] or '?? ' + str(out.get('folder'))}")

    with cf.ThreadPoolExecutor(workers) as ex:
        list(ex.map(one, todo))


def main():
    a = sys.argv[1:]
    if len(a) < 2 or a[1] not in ("scheme", "place"):
        sys.exit(__doc__)

    def opt(n, d=None):
        return a[a.index(n) + 1] if n in a else d
    if a[1] == "scheme":
        scheme(a[0], opt("--model", SCHEME_MODEL))
    else:
        place(a[0], opt("--model", PLACE_MODEL), int(opt("--workers", 4)),
              int(opt("--limit")) if opt("--limit") else None, "--redo" in a,
              opt("--scheme", "folder-scheme.json"), "--only-loose" in a)


if __name__ == "__main__":
    main()
