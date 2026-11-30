#!/usr/bin/env python3
"""Keep the main backup following the tablet, after each sync.

Compares the backup's xochitl folder with the latest copy of the tablet's .metadata/.content files
(records/tablet-mirror, read by every Fetch and Apply):
  - a document or folder moved or renamed on the tablet: its parent and name are changed in the backup;
  - tags changed: the backup's own .content gets the tablet's tags (nothing else in it changes, so it
    still matches the pages the backup holds);
  - a document now in the tablet's trash, or gone from the tablet: all its files are put aside, in
    <backup>/../deleted/, listed in deleted/index.jsonl, until you empty that for good;
  - a new folder on the tablet: copied into the backup.
Every backup file changed is first copied to <backup>/../replaced/<time>/. New documents are not
copied (that needs a fresh backup of their pages); they are counted.

usage: python3 backup_mirror.py <backup>/xochitl [--apply]   (without --apply: only says what it would do)
"""
import datetime
import glob
import json
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
MIRROR = os.path.join(HERE, "records", "tablet-mirror")


def _load(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _metas(folder):
    return {os.path.basename(p)[:-9]: p for p in glob.glob(os.path.join(folder, "*.metadata"))}


def root_of(backup):
    """The folder the backup's xochitl folder is in: where deleted/ and replaced/ go"""
    return os.path.dirname(os.path.abspath(backup.rstrip("/")))


def aside_dir(backup):
    return os.path.join(root_of(backup), "deleted")


def files_of(folder, uid):
    """Every file and folder of a document: <uid>.*, and <uid>/ with its pages"""
    return [p for p in glob.glob(os.path.join(folder, uid + "*")) if os.path.basename(p) == uid or os.path.basename(p).startswith(uid + ".")]


def _size(paths):
    total = 0
    for p in paths:
        if os.path.isdir(p):
            for dirpath, _, names in os.walk(p):
                total += sum(os.path.getsize(os.path.join(dirpath, n)) for n in names)
        elif os.path.exists(p):
            total += os.path.getsize(p)
    return total


def _paths(metas):
    """Folder path of every item, from its parents"""
    out = {}

    def path_of(uid, seen=()):
        if uid in out:
            return out[uid]
        m = metas.get(uid) or {}
        parent = m.get("parent", "")
        if parent in ("", None):
            p = ""
        elif parent == "trash":
            p = "Trash"
        elif parent in seen or parent not in metas:
            p = "?"
        else:
            above = path_of(parent, seen + (uid,))
            p = "/".join(filter(None, [above, (metas[parent] or {}).get("visibleName", "")]))
        out[uid] = p
        return p

    for uid in metas:
        path_of(uid)
    return out


def tag_names(content):
    return sorted(t.get("name", "") for t in (content or {}).get("tags") or [])


def plan(backup, mirror=MIRROR):
    """What following the tablet would change in the backup"""
    if not os.path.exists(os.path.join(mirror, ".fetched")):
        raise RuntimeError("the tablet hasn't been read yet (Fetch first)")
    bpaths, tpaths = _metas(backup), _metas(mirror)
    # A copy of the tablet that is missing most of the backup's files is a failed read, not deletions
    if len(tpaths) < 0.5 * len(bpaths):
        raise RuntimeError(f"the copy of the tablet has only {len(tpaths)} items against {len(bpaths)} in the backup: read the tablet again first")
    bmeta = {uid: _load(p) for uid, p in bpaths.items()}
    where = _paths(bmeta)
    patches, aside, new_folders, new_docs = [], [], [], []
    for uid, b in bmeta.items():
        if b is None:
            continue  # unreadable in the backup: left alone
        name = b.get("visibleName", uid)
        if uid not in tpaths:
            aside.append({"id": uid, "name": name, "folder": where.get(uid, ""), "kind": b.get("type", ""), "why": "no longer on the tablet"})
            continue
        t = _load(tpaths[uid])
        if t is None:
            continue  # unreadable on the tablet: never taken for deleted
        if t.get("parent") == "trash" and b.get("parent") != "trash":
            aside.append({"id": uid, "name": name, "folder": where.get(uid, ""), "kind": b.get("type", ""), "why": "moved to the tablet's trash"})
            continue
        meta = {k: t[k] for k in ("parent", "visibleName") if k in t and t[k] != b.get(k)}
        tags = None
        if b.get("type") == "DocumentType":
            bc, tc = _load(os.path.join(backup, uid + ".content")), _load(os.path.join(mirror, uid + ".content"))
            if bc is not None and tc is not None and tag_names(bc) != tag_names(tc):
                tags = tc.get("tags") or []
        if meta or tags is not None:
            patches.append({"id": uid, "name": name, "meta": meta, "tags": tags})
    for uid, p in tpaths.items():
        if uid in bpaths:
            continue
        t = _load(p)
        if not t or t.get("parent") == "trash" or t.get("deleted"):
            continue
        if t.get("type") == "CollectionType":
            new_folders.append({"id": uid, "name": t.get("visibleName", uid)})
        elif t.get("type") == "DocumentType":
            new_docs.append(t.get("visibleName", uid))
    for item in aside:
        item["bytes"] = _size(files_of(backup, item["id"]))
    return {"patches": patches, "aside": aside, "new_folders": new_folders, "new_docs": new_docs}


def summary(p):
    moved = sum(1 for x in p["patches"] if x["meta"])
    tagged = sum(1 for x in p["patches"] if x["tags"] is not None)
    return (f"{moved} moved or renamed, {tagged} with new tags, {len(p['aside'])} put aside "
            f"({_mb(sum(x['bytes'] for x in p['aside']))}), {len(p['new_folders'])} new folders"
            + (f"; {len(p['new_docs'])} new documents on the tablet need a fresh backup" if p["new_docs"] else ""))


def _mb(n):
    return f"{n / 1e6:.1f} MB"


def apply(backup, mirror=MIRROR, log=print):
    """Make the backup follow the tablet. What was done, as plan() gives it."""
    p = plan(backup, mirror)
    if not (p["patches"] or p["aside"] or p["new_folders"]):
        log("backup: already follows the tablet" + (f" ({len(p['new_docs'])} new documents on the tablet need a fresh backup)" if p["new_docs"] else ""))
        return p
    stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    replaced = os.path.join(root_of(backup), "replaced", stamp)
    os.makedirs(replaced, exist_ok=True)

    def keep(path):
        if os.path.exists(path):
            shutil.copy2(path, replaced)

    for x in p["patches"]:
        uid = x["id"]
        mpath = os.path.join(backup, uid + ".metadata")
        if x["meta"]:
            m = _load(mpath)
            keep(mpath)
            m.update(x["meta"])
            _write(mpath, m)
        if x["tags"] is not None:
            cpath = os.path.join(backup, uid + ".content")
            c = _load(cpath)
            keep(cpath)
            c["tags"] = x["tags"]
            _write(cpath, c)
    for x in p["new_folders"]:
        for ext in (".metadata", ".content"):
            src = os.path.join(mirror, x["id"] + ext)
            if os.path.exists(src):
                shutil.copy2(src, backup)
    if p["aside"]:
        dest = aside_dir(backup)
        os.makedirs(dest, exist_ok=True)
        with open(os.path.join(dest, "index.jsonl"), "a", encoding="utf-8") as index:
            for x in p["aside"]:
                for f in files_of(backup, x["id"]):
                    target = os.path.join(dest, os.path.basename(f))
                    if os.path.exists(target):  # put aside before (e.g. restored since): keep the newer
                        shutil.rmtree(target) if os.path.isdir(target) else os.remove(target)
                    shutil.move(f, target)
                index.write(json.dumps({**x, "time": datetime.datetime.now().isoformat(timespec="seconds")}, ensure_ascii=False) + "\n")
    if not os.listdir(replaced):
        os.rmdir(replaced)
    log("backup now follows the tablet: " + summary(p) + (f"; old copies of changed files in {replaced}" if os.path.isdir(replaced) else ""))
    return p


def _write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4, ensure_ascii=False)
    os.replace(tmp, path)


def put_aside(backup):
    """The documents put aside and still kept, newest first"""
    dest = aside_dir(backup)
    seen, out = set(), []
    lines = []
    try:
        with open(os.path.join(dest, "index.jsonl"), encoding="utf-8") as f:
            lines = [json.loads(line) for line in f if line.strip()]
    except OSError:
        pass
    for x in reversed(lines):
        if x["id"] in seen:
            continue
        seen.add(x["id"])
        files = files_of(dest, x["id"])
        if files:
            out.append({**x, "bytes": _size(files)})
    return out


def empty(backup, ids=None):
    """Erase put-aside documents for good (all, or those in ids). How many, and how much."""
    dest = aside_dir(backup)
    n = size = 0
    for x in put_aside(backup):
        if ids is not None and x["id"] not in ids:
            continue
        files = files_of(dest, x["id"])
        size += _size(files)
        for f in files:
            shutil.rmtree(f) if os.path.isdir(f) else os.remove(f)
        n += 1
    return n, size


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    backup = os.path.expanduser(sys.argv[1])
    if "--apply" in sys.argv:
        apply(backup)
    else:
        p = plan(backup)
        print("would do:", summary(p))
        for x in p["patches"][:40]:
            print("  change", x["name"], x["meta"] or "", "tags" if x["tags"] is not None else "")
        for x in p["aside"]:
            print("  put aside", repr(x["name"]), "from", repr(x["folder"]), "-", x["why"], _mb(x["bytes"]))
        for x in p["new_folders"]:
            print("  new folder", x["name"])
