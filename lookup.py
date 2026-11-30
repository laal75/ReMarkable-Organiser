#!/usr/bin/env python3
"""Look up published books from the inventory in free online catalogues
(Open Library, then Google Books) and save their subject tags.

Only a cleaned book title (and author, when known) is sent. Personal documents,
notebooks, the trash and anything on the skip lists below are never looked up.

usage: python3 lookup.py <catalogue_dir> [--dry-run] [--limit N]
  --dry-run  only write lookup-queries.csv (what would be sent); no network
"""
import csv
import difflib
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

import settings

USER_AGENT = "remarkable-organiser/0.1 (library tagging script)"

# Folders whose documents are personal or not findable by title (Trash always), and names that
# mean a personal or home-made document: the common ones here, your own in settings.json
# ("lookup": {"skip_folders": [...], "skip_names": [regex, ...], "bad_authors": [regex, ...]})
LOOKUP = settings.get("lookup", {}) or {}
SKIP_FOLDERS = ("Trash",) + tuple(LOOKUP.get("skip_folders", []))
SKIP_NAME = re.compile("|".join(
    [r"contract|deposit|mortgage|letter to|deed|\bTR1\b|\bform\b|calendar|planner|character sheet|"
     r"maps and portraits|report|revision[ _]guide|practice[ _]sheet|^\d{6,}|^[0-9a-f]{20,}$"]
    + list(LOOKUP.get("skip_names", []))), re.I)
BAD_TITLES = {"", "unbekannt", "untitled", "djvu document", "test", "(anonymous)"}
# Authors in a file's details that are not authors: the program or computer that made it
BAD_AUTHORS = re.compile(r"^(user|pc|pc-\d+|administrator|test|\(anonymous\)" + "".join("|" + a for a in LOOKUP.get("bad_authors", [])) + r")$", re.I)


def clean_title(s):
    s = re.sub(r"^Microsoft Word - ", "", s or "")
    s = re.sub(r"\((z-library[^)]*|Z-Library)\)", "", s, flags=re.I)
    s = re.sub(r"\.(pdf|epub|docx?)$", "", s.strip(), flags=re.I)
    s = re.sub(r"\b(NoOCR|\(pdf\)|\(digital\).*|\(for True Epub\))", "", s, flags=re.I)
    s = re.sub(r"\(\d{4}\)\(.*$", "", s)           # "(1981)(John Wiley and Sons)..."
    s = s.replace("_", " ")
    s = re.sub(r"^\d{1,2}\s+(?=[A-Za-z])", "", s)   # "08 Latin An Intensive Course"
    s = re.sub(r"-\d$", "", s.strip())              # "...Programming-1"
    return re.sub(r"\s+", " ", s).strip(" -–:")


def author_from_name(name):
    """'Title (Author Name) (Z-Library)' -> 'Author Name'."""
    m = re.search(r"\(([^()]{3,60})\)\s*(\(Z-Library\)|\(z-library[^)]*\))?\s*(\.pdf)?$", name)
    if m and not re.search(r"\d{4}|library|digital|edition|vol", m.group(1), re.I):
        return m.group(1).split(",")[0].strip()
    return ""


def build_query(row):
    if row["kind"] not in ("pdf", "epub"):
        return None
    folder = row["folder"]
    if any(folder == f or folder.startswith(f + "/") or folder.strip() == f for f in SKIP_FOLDERS):
        return None
    name, title = row["name"], (row["title"] or "").strip()
    if SKIP_NAME.search(name) or SKIP_NAME.search(title):
        return None
    t_meta = clean_title(title)
    t_name = clean_title(re.sub(r"\([^)]*\)", "", name))
    # The file name is often cut short ("Pagan and Christian mysteri_"), so
    # prefer the built-in title unless it is junk.
    use = t_meta if t_meta.lower() not in BAD_TITLES and len(t_meta) >= 4 else t_name
    if use.lower() in BAD_TITLES or len(use) < 4:
        return None
    use = use[:120]
    author = ""
    for a in (row["authors"] or "").split(","):
        a = re.sub(r"^Author:\s*|/\s*Scanned.*$|^Scanned:.*$|\(.*?\)|\d{4}-\d{4}", "", a).strip()
        if a and not BAD_AUTHORS.match(a):
            author = a
            break
    if not author:
        guess = author_from_name(name)
        author = "" if BAD_AUTHORS.match(guess) else guess
    return {"title": use, "author": author}


def get_json(url, tries=3):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except Exception as e:
            code = getattr(e, "code", None)
            if attempt == tries - 1 or code in (400, 403, 404, 429) and "googleapis" in url:
                raise
            time.sleep(5 * (attempt + 1))


GOOGLE_OK = [True]  # switched off for the run after Google refuses (it needs an API key)


def norm(s):
    return re.sub(r"[^a-z0-9 ]", "", (s or "").lower())


def similarity(a, b):
    a, b = norm(a), norm(b)
    # Compare against the start of the longer title so subtitles don't hurt.
    n = min(len(a), len(b))
    return difflib.SequenceMatcher(None, a[:max(n, 12)], b[:max(n, 12)]).ratio()


def short_title(t):
    """Main title only: drop subtitle, edition, volume noise."""
    t = re.split(r"\s[:;]\s?|:\s|\s-\s|\s–\s|,\s(?=(second|third|fourth|\d+(st|nd|rd|th))\s+edition)", t, flags=re.I)[0]
    t = re.sub(r"\b(second|third|fourth|\d+(st|nd|rd|th))\s+edition\b", "", t, flags=re.I)
    return re.sub(r"\s+", " ", t).strip(" ,.-")


def ol_search(params):
    params = dict(params, limit=5, fields="key,title,author_name,first_publish_year,subject")
    return get_json("https://openlibrary.org/search.json?" + urllib.parse.urlencode(params)).get("docs", [])


def open_library(q):
    title, short = q["title"], short_title(q["title"])
    surname = q["author"].split()[-1] if q["author"] else ""
    attempts = []
    if surname:
        attempts.append({"q": f"{short} {surname}"})
    attempts.append({"title": short})
    if short != title:
        attempts.append({"q": title})
    best, best_score = None, 0.0
    for params in attempts:
        docs = ol_search(params)
        time.sleep(1)
        for d in docs:
            sc = max(similarity(title, d.get("title")), similarity(short, d.get("title")))
            if sc > best_score + 0.01 or (abs(sc - best_score) <= 0.01 and len(d.get("subject") or []) > len((best or {}).get("subject") or [])):
                best, best_score = d, sc
        if best_score >= 0.85:
            break
    if not best:
        return None
    subjects = best.get("subject") or []
    if not subjects and best.get("key"):
        try:
            subjects = get_json("https://openlibrary.org" + best["key"] + ".json").get("subjects") or []
            time.sleep(1)
        except Exception:
            pass
    return {"source": "openlibrary", "match_title": best.get("title", ""),
            "match_authors": ", ".join(best.get("author_name") or [])[:200],
            "year": best.get("first_publish_year", ""), "url": "https://openlibrary.org" + best.get("key", ""),
            "subjects": [x for x in subjects if isinstance(x, str)][:40],
            "score": round(best_score, 2)}


def google_books(q):
    terms = f'intitle:"{q["title"][:80]}"' + (f' inauthor:"{q["author"]}"' if q["author"] else "")
    items = get_json("https://www.googleapis.com/books/v1/volumes?" +
                     urllib.parse.urlencode({"q": terms, "maxResults": 5})).get("items", [])
    vols = [i.get("volumeInfo", {}) for i in items]
    best = max(vols, key=lambda v: (similarity(q["title"], v.get("title")), len(v.get("categories") or [])), default=None)
    if not best:
        return None
    return {"source": "googlebooks", "match_title": best.get("title", ""),
            "match_authors": ", ".join(best.get("authors") or [])[:200],
            "year": (best.get("publishedDate") or "")[:4], "url": best.get("infoLink", ""),
            "subjects": best.get("categories") or [],
            "score": round(similarity(q["title"], best.get("title")), 2)}


def main():
    args = sys.argv[1:]
    if not args:
        sys.exit(__doc__)
    cat = args[0]
    dry = "--dry-run" in args
    limit = int(args[args.index("--limit") + 1]) if "--limit" in args else None
    rows = json.load(open(os.path.join(cat, "inventory.json"), encoding="utf-8"))

    queries = []
    for r in rows:
        q = build_query(r)
        if q:
            queries.append((r, q))
    with open(os.path.join(cat, "lookup-queries.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["id", "folder", "name", "sent_title", "sent_author"])
        for r, q in queries:
            w.writerow([r["id"], r["folder"], r["name"], q["title"], q["author"]])
    print(f"{len(queries)} books to look up (of {len(rows)} items); list in lookup-queries.csv")
    if dry:
        return

    out_dir = os.path.join(cat, "lookups")
    os.makedirs(out_dir, exist_ok=True)
    done = 0
    for r, q in queries[:limit]:
        path = os.path.join(out_dir, r["id"] + ".json")
        if os.path.exists(path):
            continue
        result = None
        try:
            result = open_library(q)
            time.sleep(1)
            if not result or result["score"] < 0.6 or not result["subjects"]:
                gb = None
                if GOOGLE_OK[0]:
                    try:
                        gb = google_books(q)
                    except Exception as e:
                        GOOGLE_OK[0] = False
                        print(f"  (Google Books off for this run: {e})")
                    time.sleep(1)
                if gb and (not result or gb["score"] > result["score"] or not result["subjects"]):
                    if gb["score"] >= 0.6 or not result:
                        result = gb if not result or gb["subjects"] else result
        except Exception as e:  # network trouble: leave it for a rerun
            print(f"  ! {q['title']}: {e}")
            continue
        rec = {"query": q, "match": result, "matched": bool(result and result["score"] >= 0.6)}
        with open(path, "w", encoding="utf-8") as f:
            json.dump(rec, f, indent=1, ensure_ascii=False)
        done += 1
        m = result or {}
        print(f"{'ok ' if rec['matched'] else '-- '} {q['title'][:50]:50} -> {m.get('match_title', '')[:40]} "
              f"[{m.get('source', '')} {m.get('score', '')}] {len(m.get('subjects') or [])} subjects")
    print(f"looked up {done}")


if __name__ == "__main__":
    main()
