#!/usr/bin/env python3
"""Combine inventory + AI results + tag rules into the finished catalogue.

usage: python3 build.py <catalogue_dir>
writes catalogue.csv, catalogue.json, catalogue.md (by folder) and tags.md (by tag)
"""
import csv
import json
import os
import sys
from collections import Counter, defaultdict


def main(cat):
    inv = json.load(open(os.path.join(cat, "inventory.json"), encoding="utf-8"))
    rules_path = os.path.join(cat, "tag-rules.json")
    rules = json.load(open(rules_path, encoding="utf-8")) if os.path.exists(rules_path) else {"drop": [], "merge": {}}
    drop, merge = set(rules.get("drop", [])), rules.get("merge", {})

    rows = []
    for r in inv:
        if r["kind"] == "folder":
            continue
        path = os.path.join(cat, "ai", r["id"] + ".json")
        ai = json.load(open(path, encoding="utf-8")) if os.path.exists(path) else {}
        tags = []
        for t in ai.get("tags", []):
            t = merge.get(t, t)
            if t not in drop and t not in tags:
                tags.append(t)
        rows.append({**{k: r[k] for k in ("id", "kind", "name", "folder", "pages", "opened")},
                     "existing_tags": r["tags"], "type": ai.get("type", ""),
                     "new_tags": ", ".join(tags), "summary": ai.get("summary", ""),
                     "online_subjects": "; ".join(ai.get("online_subjects", [])[:10])})

    with open(os.path.join(cat, "catalogue.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    json.dump(rows, open(os.path.join(cat, "catalogue.json"), "w", encoding="utf-8"), indent=1, ensure_ascii=False)

    live = [r for r in rows if not r["folder"].startswith("Trash")]
    counts = Counter(t for r in live for t in r["new_tags"].split(", ") if t)

    md = ["# Tablet catalogue", "",
          f"{len(live)} documents (trash not included), {len(counts)} tags.", ""]
    by_folder = defaultdict(list)
    for r in live:
        by_folder[r["folder"]].append(r)
    for folder in sorted(by_folder, key=str.lower):
        md += [f"## {folder or '(top level)'}", ""]
        for r in sorted(by_folder[folder], key=lambda r: r["name"].lower()):
            md.append(f"- **{r['name']}** ({r['type'] or r['kind']}, {r['pages']} p) `{r['new_tags']}`  ")
            md.append(f"  {r['summary']}")
        md.append("")
    open(os.path.join(cat, "catalogue.md"), "w", encoding="utf-8").write("\n".join(md))

    by_tag = defaultdict(list)
    for r in live:
        for t in filter(None, r["new_tags"].split(", ")):
            by_tag[t].append(r)
    tm = ["# Tags", "", f"{len(counts)} tags over {len(live)} documents. Most used first.", ""]
    tm.append(" · ".join(f"{t} ({n})" for t, n in counts.most_common()))
    tm.append("")
    for t, n in counts.most_common():
        tm += [f"## {t} ({n})", ""]
        tm += [f"- {(r['folder'] + '/') if r['folder'] else ''}{r['name']}" for r in by_tag[t]]
        tm.append("")
    untagged = [r for r in live if not r["new_tags"]]
    if untagged:
        tm += ["## (no tags left after tidying)", ""] + [f"- {r['folder']}/{r['name']}" for r in untagged]
    open(os.path.join(cat, "tags.md"), "w", encoding="utf-8").write("\n".join(tm))

    print(f"{len(live)} documents, {len(counts)} tags, {len(untagged)} without tags")
    print(" ".join(f"{t}({n})" for t, n in counts.most_common()))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
