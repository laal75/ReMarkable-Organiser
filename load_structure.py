#!/usr/bin/env python3
"""Load a folder structure you decided on into folder-map.json + moves-final.json, for the tag
browser to apply.

usage: python3 load_structure.py <catalogue_dir> [--dry-run] [--structure <file>]

The structure is <catalogue_dir>/structure.json (see examples/structure.example.json):
  "folder_map": {current folder path: new path, or null to remove it once empty}; IDs are kept
  "moves": {target folder: [[current folder, name starts with], ...]}
Keeps the previous moves-final.json / folder-map.json as *.before-structure.json.
Documents are matched by (current folder, start of name); anything unmatched is reported.
"""
import json
import os
import shutil
import sys

def main():
    cat = sys.argv[1]
    dry = "--dry-run" in sys.argv
    path = sys.argv[sys.argv.index("--structure") + 1] if "--structure" in sys.argv else os.path.join(cat, "structure.json")
    structure = json.load(open(path, encoding="utf-8"))
    FOLDER_MAP, MOVES = structure.get("folder_map", {}), structure.get("moves", {})
    inv = json.load(open(os.path.join(cat, "inventory.json"), encoding="utf-8"))
    docs = [r for r in inv if r["kind"] != "folder" and not r["folder"].startswith("Trash")]
    moves, used, problems = {}, {}, []
    for target, rules in MOVES.items():
        for folder, start in rules:
            hits = [d for d in docs if d["folder"] == folder and d["name"].strip().startswith(start)]
            # exact-name rules for short names ("idea", "Notebook", "test", "plan"...)
            if start and len(start) <= 8:
                exact = [d for d in hits if d["name"].strip() == start]
                hits = exact or hits
            if not hits:
                problems.append(f"no match: {folder!r} / {start!r}")
            for d in hits:
                if d["id"] in used and used[d["id"]] != target:
                    problems.append(f"two targets for {d['name']!r}: {used[d['id']]} and {target}")
                used[d["id"]] = target
                moves[d["id"]] = target
    loose_left = [d["name"] for d in docs if d["folder"] == "" and d["id"] not in moves]
    print(f"{len(moves)} documents moved, {len(FOLDER_MAP)} folder changes")
    print("still loose:", loose_left)
    for p in problems:
        print("  !", p)
    if dry:
        return
    for name in ("moves-final.json", "folder-map.json"):
        path = os.path.join(cat, name)
        if os.path.exists(path):
            shutil.copy2(path, path.replace(".json", ".before-structure.json"))
    json.dump(moves, open(os.path.join(cat, "moves-final.json"), "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    json.dump(FOLDER_MAP, open(os.path.join(cat, "folder-map.json"), "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    print("written")


if __name__ == "__main__":
    main()
