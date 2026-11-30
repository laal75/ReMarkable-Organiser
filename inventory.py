#!/usr/bin/env python3
"""List every folder and document in a reMarkable backup: name, folder path,
tags, type, pages, dates. Reads the backup only; writes inventory files.

usage: python3 inventory.py <backup>/xochitl <out_dir>
"""
import csv
import json
import os
import sys
from datetime import datetime, timezone


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def when(ms):
    try:
        if int(ms) <= 0:
            return ""  # never opened
        return datetime.fromtimestamp(int(ms) / 1000, timezone.utc).astimezone().strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return ""


def main(src, out):
    items = {}
    for name in os.listdir(src):
        if not name.endswith(".metadata"):
            continue
        uid = name[:-9]
        meta = load_json(os.path.join(src, name))
        if not meta or meta.get("deleted"):
            continue
        content = load_json(os.path.join(src, uid + ".content"))
        items[uid] = {"id": uid, "meta": meta, "content": content}

    def path_of(uid, seen=()):
        it = items.get(uid)
        if uid == "trash":
            return ["Trash"]
        if not it or uid in seen:
            return []
        parent = it["meta"].get("parent", "")
        return (path_of(parent, seen + (uid,)) if parent else []) + [it["meta"].get("visibleName", "?")]

    rows = []
    for uid, it in items.items():
        m, c = it["meta"], it["content"]
        is_folder = m.get("type") == "CollectionType"
        parent = m.get("parent", "")
        folder = "/".join(path_of(parent)) if parent else ""
        doc_meta = c.get("documentMetadata") or {}
        if c.get("cPages"):
            pages = sum(1 for p in c["cPages"].get("pages", []) if not p.get("deleted"))
        else:
            pages = c.get("pageCount") or len(c.get("pages") or [])
        rows.append({
            "kind": "folder" if is_folder else (c.get("fileType") or "?"),
            "name": m.get("visibleName", ""),
            "folder": folder,
            "tags": ", ".join(sorted({t.get("name", "") for t in c.get("tags") or [] if t.get("name")})),
            "pages": "" if is_folder else pages,
            "title": doc_meta.get("title", ""),
            "authors": ", ".join(doc_meta.get("authors") or []),
            "pinned": "yes" if m.get("pinned") else "",
            "modified": when(m.get("lastModified")),
            "opened": when(m.get("lastOpened")),
            "size_mb": "" if is_folder else round(int(c.get("sizeInBytes") or 0) / 1e6, 1),
            "id": uid,
        })

    rows.sort(key=lambda r: (r["folder"] == "Trash" or r["folder"].startswith("Trash/"),
                             r["folder"].lower(), r["kind"] != "folder", r["name"].lower()))
    os.makedirs(out, exist_ok=True)

    with open(os.path.join(out, "inventory.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    with open(os.path.join(out, "inventory.json"), "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=1, ensure_ascii=False)

    # Readable tree: folders with their documents underneath.
    by_folder = {}
    for r in rows:
        if r["kind"] != "folder":
            by_folder.setdefault(r["folder"], []).append(r)
    folders = sorted({r["folder"] for r in rows if r["kind"] != "folder"} |
                     {"/".join(filter(None, [r["folder"], r["name"]])) for r in rows if r["kind"] == "folder"},
                     key=lambda p: (p == "Trash" or p.startswith("Trash/"), p.lower()))
    kinds = {}
    for r in rows:
        kinds[r["kind"]] = kinds.get(r["kind"], 0) + 1
    tagged = sum(1 for r in rows if r["tags"])
    lines = [f"# Tablet inventory ({os.path.basename(os.path.dirname(os.path.abspath(src)))})", "",
             "Counts: " + ", ".join(f"{v} {k}" for k, v in sorted(kinds.items())) + f"; {tagged} tagged", ""]
    for folder in folders:
        docs = by_folder.get(folder, [])
        depth = folder.count("/") if folder else 0
        lines.append(f"{'#' * min(2 + depth, 6)} {folder or '(top level)'}  ({len(docs)})")
        lines.append("")
        for r in docs:
            extra = [r["kind"], f"{r['pages']} p"]
            if r["tags"]:
                extra.append("tags: " + r["tags"])
            if r["title"] and r["title"] != r["name"]:
                extra.append("title: " + r["title"])
            if r["opened"]:
                extra.append("opened " + r["opened"])
            lines.append(f"- {r['name']}  _({'; '.join(extra)})_")
        lines.append("")
    with open(os.path.join(out, "inventory.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    print(f"{len(rows)} items -> {out}")
    print(", ".join(f"{v} {k}" for k, v in sorted(kinds.items())), f"; {tagged} tagged")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
