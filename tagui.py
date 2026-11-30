#!/usr/bin/env python3
"""Tag browser and tablet sync for the reMarkable catalogue.

usage: python3 tagui.py [catalogue_dir] [--backup <backup>/xochitl] [--port 8765]
then open http://127.0.0.1:8765

Edits are saved to <catalogue_dir>/tags-final.json (with undo history).
Nothing is written to the tablet unless you press Apply in the Sync panel.
"""
import csv
import datetime
import glob
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import tabletstate as ts  # noqa: E402
import backup_mirror  # noqa: E402

import settings  # noqa: E402

TABLET = settings.TABLET
TABLET_DIR = "/home/root/.local/share/remarkable/xochitl"
BACKUPS = settings.BACKUPS
SSH = ["ssh", "-o", "ConnectTimeout=8", "-o", "BatchMode=yes", TABLET]

args = sys.argv[1:]
CAT = os.path.abspath(args[0] if args and not args[0].startswith("--") else os.path.join(HERE, "catalogue"))
BACKUP = os.path.expanduser(args[args.index("--backup") + 1]) if "--backup" in args else \
    os.path.expanduser(settings.get("backup_xochitl", os.path.join(settings.BACKUPS, "latest", "xochitl")))
PORT = int(args[args.index("--port") + 1]) if "--port" in args else 8765

FINAL = os.path.join(CAT, "tags-final.json")
# Mark every file Apply changes as "changed, needs upload" (lastModified, metadatamodified,
# modified, synced=false), like an edit made on the tablet itself, so reMarkable cloud sync
# picks it up. Start with --no-cloud-flags to write the changes without these marks.
CLOUD_FLAGS = "--no-cloud-flags" not in args
# After each Apply, the main backup follows the tablet (see backup_mirror.py); --frozen-backup to leave it
FOLLOW_BACKUP = "--frozen-backup" not in args
HISTORY = os.path.join(CAT, "tags-history.jsonl")
TABLET_STATE = ts.MIRROR   # latest copy of the tablet's .content/.metadata (shared with watch.py)
THUMBS = os.path.join(CAT, "thumbs")

lock = threading.RLock()
apply_lock = threading.Lock()


def tag_norm(t):
    return re.sub(r"[^a-z0-9-]+", "-", str(t).strip().lower()).strip("-")


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


# ---------------- documents and tags ----------------

def load_docs():
    inv = load_json(os.path.join(CAT, "inventory.json"), [])
    docs = {}
    for r in inv:
        if r["kind"] == "folder" or r["folder"] == "Trash" or r["folder"].startswith("Trash/"):
            continue
        ai = load_json(os.path.join(CAT, "ai", r["id"] + ".json"), {})
        docs[r["id"]] = {
            "id": r["id"], "name": r["name"], "folder": r["folder"], "kind": r["kind"],
            "pages": r["pages"], "opened": r["opened"], "modified": r["modified"],
            "type": ai.get("type", ""), "summary": ai.get("summary", ""),
            "ai_tags": ai.get("tags", []), "online": ai.get("online_subjects", [])[:10],
            "backup_tags": [t for t in (r["tags"] or "").split(", ") if t],
        }
    return docs


def initial_tags(docs):
    """First run: tablet's own tags + AI tags after tag-rules.json."""
    rules = load_json(os.path.join(CAT, "tag-rules.json"), {})
    drop, merge = set(rules.get("drop", [])), rules.get("merge", {})
    final = {}
    for d in docs.values():
        tags = list(d["backup_tags"])
        for t in d["ai_tags"]:
            t = merge.get(t, t)
            if t not in drop and t not in tags:
                tags.append(t)
        final[d["id"]] = tags
    return final


DOCS = load_docs()
TAGS = load_json(FINAL, None)
if TAGS is None:
    TAGS = initial_tags(DOCS)
    json.dump(TAGS, open(FINAL, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
UNDO = []  # snapshots of (TAGS, MOVES) before each edit (this session)

# ---------------- folder moves ----------------
MOVES_FILE = os.path.join(CAT, "moves-final.json")   # {doc id: target folder path ("" = top level)}
SCHEME_FILE = os.path.join(CAT, "folder-scheme.json")


def load_placements():
    out = {}
    for p in glob.glob(os.path.join(CAT, "placements", "*.json")):
        r = load_json(p, {})
        if r.get("id") in DOCS and r.get("to") is not None:
            out[r["id"]] = r
    return out


def _norm(name):
    return re.sub(r"\s+", " ", name).strip().lower()


def canonical(path, existing):
    """Spell a folder path the way the tablet already does ('Latin' -> 'Latin ',
    'Field Manuals' -> 'Field manuals'), so a move never makes a near-duplicate folder."""
    out = []
    for part in [p for p in path.split("/") if p.strip()]:
        prefix = "/".join(out)
        match = next((f for f in existing
                      if "/".join(f.split("/")[:-1]) == prefix and _norm(f.split("/")[-1]) == _norm(part)), None)
        out.append(match.split("/")[-1] if match else part.strip())
    return "/".join(out)


def existing_folders():
    """Current folder paths plus the paths they get after the folder changes."""
    cur = set(folder_list()) | set(tablet_folders()[0])
    return cur | {p for p in after_tree()["path_to_id"]}


def initial_moves():
    """The AI suggestions for loose (top-level) documents only: every existing folder
    keeps its contents. A document already inside a subfolder of its target stays put."""
    ex = existing_folders()
    moves = {}
    for uid, r in load_placements().items():
        cur = DOCS[uid]["folder"]
        if cur != "":
            continue
        to = map_path(r["to"]) if map_path(r["to"]) is not None else r["to"]
        to = canonical(to, ex)
        if to == cur or (to and cur.startswith(to + "/")):
            continue
        moves[uid] = to
    return moves


MOVES = load_json(MOVES_FILE, None)   # filled from the AI suggestions at start-up if missing
# {current folder path: new path} renames/moves whole folders (keeping their IDs);
# a value of null removes the folder (to the tablet's trash) if it ends up empty.
FOLDER_MAP_FILE = os.path.join(CAT, "folder-map.json")
FOLDER_MAP = load_json(FOLDER_MAP_FILE, {})
# folders you made in the browser; created at Apply even if nothing goes into them
NEW_FOLDERS_FILE = os.path.join(CAT, "new-folders.json")
NEW_FOLDERS = load_json(NEW_FOLDERS_FILE, [])
# Documents to delete: moved to the tablet's trash by Apply (restorable there), then dropped from this list
DELETES_FILE = os.path.join(CAT, "deletes.json")
DELETES = load_json(DELETES_FILE, [])


def save(action):
    for path, data in ((FINAL, TAGS), (MOVES_FILE, MOVES), (FOLDER_MAP_FILE, FOLDER_MAP), (NEW_FOLDERS_FILE, NEW_FOLDERS), (DELETES_FILE, DELETES)):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, ensure_ascii=False)
        os.replace(tmp, path)
    with open(HISTORY, "a", encoding="utf-8") as f:
        f.write(json.dumps({"time": datetime.datetime.now().isoformat(timespec="seconds"), **action}) + "\n")


def snapshot():
    UNDO.append(json.loads(json.dumps([TAGS, MOVES, FOLDER_MAP, NEW_FOLDERS, DELETES])))
    del UNDO[:-50]


# ---------------- tablet state ----------------

def tablet_tags():
    """Tags per document as last fetched from the tablet (or from the backup)."""
    out = {}
    src = TABLET_STATE if os.path.isdir(TABLET_STATE) else BACKUP
    for uid in DOCS:
        c = load_json(os.path.join(src, uid + ".content"), None)
        out[uid] = None if c is None else [t.get("name", "") for t in c.get("tags") or []]
    return out


def tablet_folders():
    """(folder path -> id, doc id -> current folder path) from the tablet's .metadata files."""
    src = TABLET_STATE if os.path.isdir(TABLET_STATE) else BACKUP
    meta = {}
    for p in glob.glob(os.path.join(src, "*.metadata")):
        m = load_json(p, None)
        if m and not m.get("deleted"):
            meta[os.path.basename(p)[:-9]] = m

    def path_of(uid, seen=()):
        m = meta.get(uid)
        if not m or uid in seen or m.get("parent") == "trash":
            return None
        parent = m.get("parent", "")
        if not parent:
            return m.get("visibleName", "")
        pp = path_of(parent, seen + (uid,))
        return None if pp is None else pp + "/" + m.get("visibleName", "")

    folders, doc_folder = {}, {}
    for uid, m in meta.items():
        if m.get("type") == "CollectionType":
            p = path_of(uid)
            if p is not None:
                folders.setdefault(p, uid)
        elif uid in DOCS:
            parent = m.get("parent", "")
            doc_folder[uid] = "" if not parent else (None if parent == "trash" else path_of(parent))
    return folders, doc_folder


def tablet_tree():
    """Folders and documents on the tablet (as last fetched): {id: metadata}."""
    src = TABLET_STATE if os.path.isdir(TABLET_STATE) else BACKUP
    meta = {}
    for p in glob.glob(os.path.join(src, "*.metadata")):
        m = load_json(p, None)
        if m is None:
            # broken JSON (e.g. unescaped quotes in a name): still learn its folder, so a
            # folder holding it is never taken for empty
            try:
                text = open(p, encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            par = re.search(r'"parent"\s*:\s*"([^"]*)"', text)
            typ = re.search(r'"type"\s*:\s*"([^"]*)"', text)
            m = {"parent": par.group(1) if par else "", "type": typ.group(1) if typ else "DocumentType",
                 "visibleName": "(unreadable)", "deleted": '"deleted": true' in text, "broken": True}
        if not m.get("deleted") and m.get("parent") != "trash":
            meta[os.path.basename(p)[:-9]] = m
    folders = {i: m for i, m in meta.items() if m.get("type") == "CollectionType" and not m.get("broken")}

    def path_of(fid, seen=()):
        m = folders.get(fid)
        if m is None or fid in seen:
            return None
        parent = m.get("parent", "")
        if not parent:
            return m.get("visibleName", "")
        pp = path_of(parent, seen + (fid,))
        return None if pp is None else pp + "/" + m.get("visibleName", "")

    fpath = {i: path_of(i) for i in folders}
    fpath = {i: p for i, p in fpath.items() if p is not None}
    return {"meta": meta, "folders": folders, "fpath": fpath}


def map_path(path):
    """Where a folder path ends up after FOLDER_MAP (longest matching prefix wins).
    None means the folder is being removed."""
    if path is None:
        return None
    parts = path.split("/") if path else []
    for i in range(len(parts), 0, -1):
        pre = "/".join(parts[:i])
        if pre in FOLDER_MAP:
            new = FOLDER_MAP[pre]
            if new is None:
                return None
            rest = "/".join(parts[i:])
            return new + ("/" + rest if rest else "")
    return path


def after_tree(tree=None):
    """The folder tree after the folder changes: new path per existing folder id."""
    tree = tree or tablet_tree()
    new = {}
    for fid, p in tree["fpath"].items():
        new[fid] = map_path(p)
    path_to_id = {}
    for fid, p in new.items():
        if p is not None:
            path_to_id.setdefault(p, fid)
    return {"tree": tree, "new": new, "path_to_id": path_to_id}


def auto_after(uid, tree=None, at=None):
    """Where a document ends up without an explicit move: its folder's new path."""
    at = at or after_tree(tree)
    parent = at["tree"]["meta"].get(uid, {}).get("parent", "")
    if not parent:
        return ""
    if parent in at["new"]:
        new = at["new"][parent]
        # a folder marked for removal that still holds this document stays where it is
        return new if new is not None else at["tree"]["fpath"][parent]
    return DOCS.get(uid, {}).get("folder", "")


def structure_changes(move_ids, with_folders, at=None):
    """Work out every metadata write needed. move_ids: documents whose explicit move to do.
    with_folders: also rename/move/remove folders per FOLDER_MAP.
    Returns {folder_writes, created, doc_parent, trash, skipped_trash}."""
    import uuid as uuidlib
    at = at or after_tree()
    tree = at["tree"]
    meta, folders = tree["meta"], tree["folders"]
    # paths -> folder id in the world we are building
    if with_folders:
        world = dict(at["path_to_id"])
        # a folder marked for removal that documents are still sent to stays (same ID),
        # instead of a second folder with the same name being made
        for fid, newp in at["new"].items():
            if newp is None:
                world.setdefault(tree["fpath"][fid], fid)
    else:
        world = {p: i for i, p in tree["fpath"].items()}
        # targets are written in the new layout; find the existing folder they mean
        for p, i in at["path_to_id"].items():
            world.setdefault(p, i)
    created = []          # (path, id, metadata)
    new_meta = {}

    def ensure(path):
        if not path:
            return ""
        if path in world:
            return world[path]
        parent = "/".join(path.split("/")[:-1])
        pid = ensure(parent)
        fid = str(uuidlib.uuid4())
        now = str(int(time.time() * 1000))
        m = {"createdTime": now, "deleted": False, "lastModified": now, "metadatamodified": False,
             "modified": False, "parent": pid, "pinned": False, "synced": False,
             "type": "CollectionType", "version": 0, "visibleName": path.split("/")[-1]}
        world[path] = fid
        created.append((path, fid, m))
        return fid

    folder_writes = {}
    if with_folders:
        for fid, newp in sorted(at["new"].items(), key=lambda kv: (kv[1] or "").count("/")):
            if newp is None:
                continue
            oldp = tree["fpath"][fid]
            if newp == oldp:
                continue
            parent_path = "/".join(newp.split("/")[:-1])
            pid = ensure(parent_path)
            m = dict(folders[fid])
            name = newp.split("/")[-1]
            if m.get("parent", "") != pid or m.get("visibleName") != name:
                m["parent"], m["visibleName"] = pid, name
                folder_writes[fid] = m

    if with_folders:
        for path in NEW_FOLDERS:
            ensure(path)

    doc_parent = {}
    for uid in move_ids:
        target = MOVES.get(uid)
        if target is None or uid not in meta:
            continue
        pid = ensure(target)
        if meta[uid].get("parent", "") != pid:
            doc_parent[uid] = pid

    trash, skipped = [], []
    if with_folders:
        removing = [fid for fid, p in at["new"].items() if p is None and tree["fpath"][fid] in FOLDER_MAP]
        for fid in removing:
            def parent_after(i, m):
                if i in doc_parent:
                    return doc_parent[i]
                if i in folder_writes:
                    return folder_writes[i]["parent"]
                return m.get("parent", "")
            still = [i for i, m in meta.items() if parent_after(i, m) == fid and i not in removing]
            (skipped if still else trash).append(fid)
    return {"folder_writes": folder_writes, "created": created, "doc_parent": doc_parent,
            "trash": trash, "skipped_trash": skipped, "at": at}


def folder_plan(at=None):
    """The folder changes asked for, as shown to the user."""
    at = at or after_tree()
    out = [{"from": None, "to": p} for p in NEW_FOLDERS if p not in at["path_to_id"]]
    for old in sorted(FOLDER_MAP, key=str.lower):
        if old in at["tree"]["fpath"].values():
            out.append({"from": old, "to": FOLDER_MAP[old]})
    return out


def tablet_source():
    stamp = os.path.join(TABLET_STATE, ".fetched")
    if os.path.exists(stamp):
        return "tablet, fetched " + open(stamp).read().strip()
    return "backup of " + os.path.basename(os.path.dirname(BACKUP)) + " (press Fetch to read the tablet now)"


def run(cmd, timeout=120, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)


def tablet_status():
    st = {"reachable": False}
    try:
        r = run(SSH + ["cat /tmp/ghostwriter-state 2>/dev/null | head -n1; echo '|'; systemctl is-active xochitl; "
                       "echo '|'; grep -c devicetoken /home/root/.config/remarkable/xochitl.conf"], timeout=15)
        if r.returncode == 0:
            gw, xo, cloud = [p.strip() for p in r.stdout.split("|")]
            st = {"reachable": True, "ghostwriter": gw.split(" ")[0] if gw else "not running",
                  "xochitl": xo, "cloud_registered": cloud not in ("", "0")}
        else:
            st["error"] = r.stderr.strip()[:200]
    except Exception as e:
        st["error"] = str(e)
    return st


def fetch_from_tablet():
    os.makedirs(TABLET_STATE, exist_ok=True)
    r = run(["rsync", "-a", "--delete", "--include=*.content", "--include=*.metadata", "--exclude=*",
             f"{TABLET}:{TABLET_DIR}/", TABLET_STATE + "/"], timeout=120)
    if r.returncode != 0:
        raise RuntimeError("rsync failed: " + r.stderr.strip()[:300])
    open(os.path.join(TABLET_STATE, ".fetched"), "w").write(datetime.datetime.now().strftime("%Y-%m-%d %H:%M"))
    # documents on the tablet that the catalogue doesn't know about (added after the backup)
    new = []
    for p in glob.glob(os.path.join(TABLET_STATE, "*.metadata")):
        uid = os.path.basename(p)[:-9]
        m = load_json(p, {})
        if m.get("type") == "DocumentType" and not m.get("deleted") and m.get("parent") != "trash" and uid not in DOCS:
            new.append(m.get("visibleName", uid))
    return new


def sync_plan():
    tt = tablet_tags()
    _, doc_folder = tablet_folders()
    at = after_tree()
    plan = []
    for uid, d in DOCS.items():
        cur = tt.get(uid)
        want = TAGS.get(uid, [])
        if cur is None or doc_folder.get(uid) is None:
            continue  # not on the tablet any more (or in its trash)
        if uid in DELETES:
            plan.append({"id": uid, "name": d["name"], "folder": doc_folder[uid], "tablet": cur, "new": cur,
                         "add": [], "remove": [], "delete": True})
            continue
        item = {"id": uid, "name": d["name"], "folder": doc_folder[uid], "tablet": cur, "new": want,
                "add": [t for t in want if t not in cur], "remove": [t for t in cur if t not in want]}
        target = MOVES.get(uid)
        if target is not None and target != auto_after(uid, at=at):
            item["move_to"] = target
        if item["add"] or item["remove"] or "move_to" in item:
            plan.append(item)
    missing = [DOCS[u]["name"] for u, c in tt.items() if c is None]
    return plan, missing


def new_folders_needed(plan, with_folders=True):
    ch = structure_changes([p["id"] for p in plan if p.get("move_to") is not None], with_folders)
    return [c[0] for c in ch["created"]]


def restrict(items, what):
    """Keep only the part of each change asked for: 'tags', 'moves' or 'both'."""
    out = []
    for p in items:
        p = dict(p)
        if what == "moves":
            p["add"], p["remove"] = [], []
        elif what == "tags":
            p.pop("move_to", None)
            p.pop("delete", None)
        if p["add"] or p["remove"] or "move_to" in p or p.get("delete"):
            out.append(p)
    return out


def apply_to_tablet(ids, log, what="both", with_folders=True):
    """Write tags into the tablet's .content files. The notebook app is stopped while
    the files are replaced and started again afterwards."""
    if not apply_lock.acquire(blocking=False):
        raise RuntimeError("an apply is already running")
    try:
        st = tablet_status()
        if not st.get("reachable"):
            raise RuntimeError("tablet not reachable: " + st.get("error", ""))
        if st.get("ghostwriter") not in ("idle", "not running", None, ""):
            raise RuntimeError(f"ghostwriter is busy ({st['ghostwriter']}); try again when it is idle")
        log(f"tablet reachable; notebook app {st['xochitl']}; ghostwriter {st.get('ghostwriter')}")

        log("reading current tags from the tablet...")
        fetch_from_tablet()
        plan = {p["id"]: p for p in restrict(sync_plan()[0], what)}
        ids = [i for i in ids if i in plan]
        log(f"applying: {'tags and folder moves' if what == 'both' else 'folder moves only' if what == 'moves' else 'tags only'}")
        if not ids and not (with_folders and what != "tags" and folder_plan()):
            log("nothing to change: the tablet already matches")
            return 0

        stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
        bdir = os.path.join(BACKUPS, f"{stamp}-before-tags")
        k = 2
        while os.path.exists(bdir):          # two applies in the same second
            bdir = os.path.join(BACKUPS, f"{stamp}-{k}-before-tags")
            k += 1
        os.makedirs(bdir)
        nb = 0
        for uid in ids:
            if plan[uid]["add"] or plan[uid]["remove"]:
                shutil.copy2(os.path.join(TABLET_STATE, uid + ".content"), bdir)
                nb += 1
            if "move_to" in plan[uid] or plan[uid].get("delete") or ((plan[uid]["add"] or plan[uid]["remove"]) and CLOUD_FLAGS):
                shutil.copy2(os.path.join(TABLET_STATE, uid + ".metadata"), bdir)
                nb += 1
        ch = structure_changes([u for u in ids if "move_to" in plan[u]], with_folders) if what != "tags" else None
        if ch:
            for fid in list(ch["folder_writes"]) + ch["trash"]:
                shutil.copy2(os.path.join(TABLET_STATE, fid + ".metadata"), bdir)
                nb += 1
        log(f"backed up {nb} files to {bdir}")

        stage = tempfile.mkdtemp(prefix="tags-")
        now = int(time.time() * 1000)
        files = []
        n_tags = n_moves = 0
        for uid in ids:
            p = plan[uid]
            if p["add"] or p["remove"]:
                path = os.path.join(TABLET_STATE, uid + ".content")
                c = json.load(open(path, encoding="utf-8"))
                old = {t.get("name"): t.get("timestamp", now) for t in c.get("tags") or []}
                c["tags"] = [{"name": t, "timestamp": old.get(t, now)} for t in TAGS.get(uid, [])]
                with open(os.path.join(stage, uid + ".content"), "w", encoding="utf-8") as f:
                    json.dump(c, f, indent=4, ensure_ascii=False)
                files.append(uid + ".content")
                n_tags += 1

        created = []
        n_folders = n_trash = 0
        stamp_ms = str(now)

        def mark(m, content=False):
            """Flag a change the way the notebook app does, so its cloud sync uploads it."""
            if CLOUD_FLAGS:
                m["lastModified"] = stamp_ms
                m["metadatamodified"] = True
                m["synced"] = False
                if content:
                    m["modified"] = True
            return m

        def write_meta(fid, m):
            with open(os.path.join(stage, fid + ".metadata"), "w", encoding="utf-8") as f:
                json.dump(m, f, indent=4, ensure_ascii=False)
            files.append(fid + ".metadata")

        tagged = {u for u in ids if plan[u]["add"] or plan[u]["remove"]}
        moved = set(ch["doc_parent"]) if ch else set()
        if CLOUD_FLAGS:
            for uid in tagged - moved:
                m = json.load(open(os.path.join(TABLET_STATE, uid + ".metadata"), encoding="utf-8"))
                write_meta(uid, mark(m, content=True))
        if ch:
            for path, fid, m in ch["created"]:
                write_meta(fid, mark(m))
                with open(os.path.join(stage, fid + ".content"), "w", encoding="utf-8") as f:
                    f.write("{\n}\n")
                files.append(fid + ".content")
                created.append(path)
            for fid, m in ch["folder_writes"].items():
                write_meta(fid, mark(m))
                n_folders += 1
            for fid in ch["trash"]:
                m = dict(ch["at"]["tree"]["folders"][fid])
                m["parent"] = "trash"
                write_meta(fid, mark(m))
                n_trash += 1
            for uid, pid in ch["doc_parent"].items():
                m = json.load(open(os.path.join(TABLET_STATE, uid + ".metadata"), encoding="utf-8"))
                m["parent"] = pid
                write_meta(uid, mark(m, content=uid in tagged))
                n_moves += 1
            for fid in ch["skipped_trash"]:
                log(f"kept folder {ch['at']['tree']['fpath'][fid]!r}: it isn't empty")
        n_deleted = 0
        for uid in ids:
            if plan[uid].get("delete"):
                m = json.load(open(os.path.join(TABLET_STATE, uid + ".metadata"), encoding="utf-8"))
                m["parent"] = "trash"      # the tablet's trash: it can be restored from there
                write_meta(uid, mark(m))
                n_deleted += 1
        if n_deleted:
            log(f"{n_deleted} documents to the tablet's trash")
        log(f"prepared {n_tags} tag changes, {n_moves} document moves, {n_folders} folder renames/moves, "
            f"{n_trash} empty folders to trash, {len(created)} new folders" + (": " + ", ".join(created) if created else ""))
        tar = subprocess.run(["tar", "-C", stage, "-cf", "-"] + files, capture_output=True, timeout=60)
        if tar.returncode != 0:
            raise RuntimeError("tar failed")
        log("stopping the notebook app, writing files, starting it again...")
        remote = (f"set -e; systemctl stop xochitl; cd {TABLET_DIR}; tar -xf -; sync; "
                  f"systemctl start xochitl; systemctl is-active xochitl")
        r = subprocess.run(SSH + [remote], input=tar.stdout, capture_output=True, timeout=120)
        out = r.stdout.decode(errors="replace").strip()
        if r.returncode != 0:
            # make sure the notebook app is not left stopped
            run(SSH + ["systemctl start xochitl"], timeout=30)
            raise RuntimeError("writing on the tablet failed: " + r.stderr.decode(errors="replace")[:300])
        log(f"notebook app: {out}")

        fetch_from_tablet()
        # The main backup follows the tablet: moves, renames and tags; deleted documents put aside
        if FOLLOW_BACKUP:
            try:
                backup_mirror.apply(BACKUP, TABLET_STATE, log)
            except Exception as e:
                log(f"the backup was not brought up to date: {e}")
        after = ts.read_state(TABLET_STATE)
        stamp_iso = ts.now()
        ts.log_lines(ts.SYNC_LOG, [{"time": stamp_iso, "id": uid, "name": plan[uid]["name"],
                                    "tags_before": plan[uid]["tablet"], "tags_after": after.get(uid, {}).get("tags"),
                                    "folder_before": plan[uid]["folder"],
                                    "folder_after": after.get(uid, {}).get("folder"),
                                    **({"deleted": True} if plan[uid].get("delete") else {}),
                                    "backup": bdir} for uid in ids])
        if created:
            ts.log_lines(ts.SYNC_LOG, [{"time": stamp_iso, "created_folder": f} for f in created])
        if ch and (ch["folder_writes"] or ch["trash"]):
            ts.log_lines(ts.SYNC_LOG, [{"time": stamp_iso, "folder": ch["at"]["tree"]["fpath"][fid],
                                        "folder_to": ch["at"]["new"][fid]} for fid in ch["folder_writes"]] +
                         [{"time": stamp_iso, "folder": ch["at"]["tree"]["fpath"][fid], "folder_to": "(trash)"}
                          for fid in ch["trash"]])
        # Changes made before this sync stay in changes-log; the record now starts from here.
        ts.check(TABLET_STATE, record=True)
        ts.save_expected(after, f"after sync of {len(ids)} documents")
        log("saved to the sync record (records/sync-log.jsonl)")
        # Deleted ones now in the tablet's trash are done with
        gone = [u for u in DELETES if u in ids and after.get(u, {}).get("folder") in (None, "trash", "Trash")]
        if gone:
            with lock:
                DELETES[:] = [u for u in DELETES if u not in gone]
                save({"op": "deleted", "ids": gone})
        left = {p["id"] for p in restrict(sync_plan()[0], what)} & set(ids)
        log(f"checked: {len(ids) - len(left)} of {len(ids)} documents now match" +
            (f"; {len(left)} still differ" if left else ""))
        shutil.rmtree(stage, ignore_errors=True)
        return len(ids) - len(left)
    finally:
        apply_lock.release()


# ---------------- thumbnails ----------------

def thumbnail(uid):
    os.makedirs(THUMBS, exist_ok=True)
    cached = os.path.join(THUMBS, uid + ".png")
    if os.path.exists(cached):
        return open(cached, "rb").read()
    from PIL import Image
    img = None
    content = load_json(os.path.join(BACKUP, uid + ".content"), {})
    if content.get("cPages"):
        pages = sorted((p for p in content["cPages"].get("pages", []) if not p.get("deleted")),
                       key=lambda p: (p.get("idx") or {}).get("value", ""))
        first = pages[0]["id"] if pages else None
    else:
        first = (content.get("pages") or [None])[0]
    tdir = os.path.join(BACKUP, uid + ".thumbnails")
    cand = [os.path.join(tdir, first + ".png")] if first else []
    cand += sorted(glob.glob(os.path.join(tdir, "*.png")))
    for p in cand:
        if os.path.exists(p):
            img = Image.open(p).convert("RGB")
            break
    if img is None:
        kind = DOCS.get(uid, {}).get("kind")
        try:
            if kind in ("pdf", "epub"):
                import fitz
                fitz.TOOLS.mupdf_display_errors(False)
                doc = fitz.open(os.path.join(BACKUP, f"{uid}.{kind}"))
                pg = doc[0]
                z = 512 / max(pg.rect.width, pg.rect.height)
                pix = pg.get_pixmap(matrix=fitz.Matrix(z, z))
                img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            elif first:
                import rmlines
                pg = rmlines.read_page(os.path.join(BACKUP, uid, first + ".rm"))
                imgs = rmlines.render(pg, max_width=384, band_height=1900, max_bands=1)
                if imgs:
                    img = imgs[0].convert("RGB")
        except Exception:
            img = None
    if img is None:
        img = Image.new("RGB", (192, 256), (235, 235, 230))
    img.thumbnail((240, 320))
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    open(cached, "wb").write(buf.getvalue())
    return buf.getvalue()


# ---------------- HTTP ----------------

def folder_list():
    """Every folder path from the inventory (empty ones too), trash left out."""
    out = set()
    for r in load_json(os.path.join(CAT, "inventory.json"), []):
        if r["kind"] == "folder":
            path = "/".join(filter(None, [r["folder"], r["name"]]))
            if not (path == "Trash" or path.startswith("Trash/")):
                out.add(path)
    return sorted(out, key=str.lower)


def state():
    tt = tablet_tags()
    docs = []
    _, doc_folder = tablet_folders()
    pl = load_placements()
    at = after_tree()
    for uid, d in DOCS.items():
        s = pl.get(uid, {})
        auto = auto_after(uid, at=at)
        target = MOVES.get(uid)
        docs.append({**d, "tags": TAGS.get(uid, []), "tablet_tags": tt.get(uid),
                     "tablet_folder": doc_folder.get(uid), "auto": auto,
                     "move_to": target if target is not None and target != auto else None,
                     "after": target if target is not None else auto, "deleting": uid in DELETES,
                     "suggested": s.get("to"), "why": s.get("why", ""), "confidence": s.get("confidence", "")})
    removed = sorted(p for p in FOLDER_MAP if FOLDER_MAP[p] is None)
    sch = load_json(SCHEME_FILE, {})
    ex = existing_folders()
    scheme = [{**f, "path": canonical(f["path"], ex)} for f in sch.get("folders", [])]
    return {"docs": docs, "folders": folder_list(), "scheme": scheme,
            "folder_map": FOLDER_MAP, "folders_after": sorted(at["path_to_id"], key=str.lower), "removed": removed,
            "new_folders": NEW_FOLDERS,
            "scheme_notes": sch.get("notes", ""), "undo": len(UNDO), "tablet_source": tablet_source(),
            "rules_note": "AI tags were tidied with tag-rules.json on first start"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):
        pass

    def send(self, code, body, ctype="application/json"):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=3600" if ctype == "image/png" else "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                self.send(200, open(os.path.join(HERE, "tagui.html"), "rb").read(), "text/html; charset=utf-8")
            elif path == "/api/state":
                with lock:
                    self.send(200, state())
            elif path.startswith("/thumb/"):
                uid = path[7:].split(".")[0]
                if uid not in DOCS:
                    return self.send(404, {"error": "unknown document"})
                self.send(200, thumbnail(uid), "image/png")
            elif path == "/api/sync":
                with lock:
                    plan, missing = sync_plan()
                    ch = structure_changes([p["id"] for p in plan if p.get("move_to") is not None], True)
                    fp = folder_plan(ch["at"])
                    fpath = ch["at"]["tree"]["fpath"]
                self.send(200, {"plan": plan, "missing": missing, "new_folders": [c[0] for c in ch["created"]],
                                "folder_ops": fp, "trash": [fpath[f] for f in ch["trash"]],
                                "kept": [fpath[f] for f in ch["skipped_trash"]], "source": tablet_source()})
            elif path == "/api/changes":
                if not os.path.exists(os.path.join(TABLET_STATE, ".fetched")):
                    return self.send(200, {"baseline": False, "changes": [], "since": None, "never_fetched": True})
                res = ts.check(TABLET_STATE, record=True)
                res["fetched"] = open(os.path.join(TABLET_STATE, ".fetched")).read().strip()
                self.send(200, res)
            elif path == "/api/history":
                self.send(200, {"syncs": ts.read_log(ts.SYNC_LOG, 300)[::-1],
                                "changes": ts.read_log(ts.CHANGES_LOG, 300)[::-1]})
            elif path == "/api/tablet":
                self.send(200, tablet_status())
            elif path == "/api/backup":
                aside = backup_mirror.put_aside(BACKUP)
                out = {"path": BACKUP, "follows": FOLLOW_BACKUP, "aside": aside, "aside_bytes": sum(x["bytes"] for x in aside),
                       "aside_dir": backup_mirror.aside_dir(BACKUP)}
                try:
                    p = backup_mirror.plan(BACKUP, TABLET_STATE)
                    out["pending"] = backup_mirror.summary(p)
                    out["pending_n"] = len(p["patches"]) + len(p["aside"]) + len(p["new_folders"])
                    out["new_docs"] = p["new_docs"]
                except Exception as e:
                    out["pending"], out["pending_n"] = str(e), 0
                self.send(200, out)
            elif path == "/api/export.csv":
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(["folder", "name", "type", "tags", "summary"])
                for uid, d in sorted(DOCS.items(), key=lambda kv: (kv[1]["folder"], kv[1]["name"])):
                    w.writerow([d["folder"], d["name"], d["type"], ", ".join(TAGS.get(uid, [])), d["summary"]])
                self.send(200, buf.getvalue().encode(), "text/csv; charset=utf-8")
            else:
                self.send(404, {"error": "not found"})
        except Exception as e:
            self.send(500, {"error": str(e)})

    def do_POST(self):
        # A custom header can't be sent cross-site without a CORS preflight, which this
        # server never answers, so other web pages can't drive these endpoints.
        if self.headers.get("X-Tag-UI") != "1":
            return self.send(403, {"error": "missing X-Tag-UI header"})
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self.send(400, {"error": "bad json"})
        path = urlparse(self.path).path
        try:
            if path == "/api/tablet/fetch":
                new = fetch_from_tablet()
                return self.send(200, {"ok": True, "new_on_tablet": new, "source": tablet_source()})
            if path == "/api/backup/update":
                if body.get("confirm") is not True:
                    return self.send(400, {"error": "confirm required"})
                lines = []
                with lock:
                    backup_mirror.apply(BACKUP, TABLET_STATE, lambda s: lines.append(s))
                return self.send(200, {"ok": True, "log": lines})
            if path == "/api/backup/empty":
                if body.get("confirm") is not True:
                    return self.send(400, {"error": "confirm required"})
                n, size = backup_mirror.empty(BACKUP, body.get("ids"))
                return self.send(200, {"ok": True, "emptied": n, "bytes": size})
            if path == "/api/changes/accept":
                ts.save_expected(ts.read_state(TABLET_STATE), "marked as seen in the tag browser")
                return self.send(200, {"ok": True})
            if path == "/api/tablet/apply":
                if body.get("confirm") is not True:
                    return self.send(400, {"error": "confirm required"})
                lines = []
                what = body.get("what", "both")
                if what not in ("both", "tags", "moves"):
                    return self.send(400, {"error": "what must be both, tags or moves"})
                with lock:
                    all_ids = [p["id"] for p in restrict(sync_plan()[0], what)]
                    ids = body.get("ids") or all_ids
                # folder renames/moves/removals go with a full apply, not a single-document test
                with_folders = bool(body.get("folders", not body.get("ids")))
                done = apply_to_tablet(ids, lambda s: lines.append(s), what, with_folders)
                return self.send(200, {"ok": True, "done": done, "log": lines})
            with lock:
                result = self.edit(path, body)
            self.send(200, result)
        except KeyError as e:
            self.send(400, {"error": f"unknown {e}"})
        except Exception as e:
            self.send(500, {"error": str(e), "log": locals().get("lines", [])})

    def edit(self, path, body):
        global TAGS, MOVES  # FOLDER_MAP is changed in place
        if path == "/api/undo":
            if not UNDO:
                return {"ok": False, "error": "nothing to undo"}
            snap = UNDO.pop()
            TAGS, MOVES = snap[0], snap[1]
            FOLDER_MAP.clear()
            FOLDER_MAP.update(snap[2] if len(snap) > 2 else {})
            NEW_FOLDERS[:] = snap[3] if len(snap) > 3 else []
            DELETES[:] = snap[4] if len(snap) > 4 else []
            save({"op": "undo"})
            return {"ok": True}
        if path == "/api/doc":
            uid = body["id"]
            if uid not in DOCS:
                raise KeyError("document")
            tags = []
            for t in body["tags"]:
                t = tag_norm(t)
                if t and t not in tags:
                    tags.append(t)
            snapshot()
            TAGS[uid] = tags
            save({"op": "doc", "id": uid, "tags": tags})
            return {"ok": True, "tags": tags}
        if path == "/api/bulk":
            ids = [i for i in body["ids"] if i in DOCS]
            add = [tag_norm(t) for t in body.get("add", []) if tag_norm(t)]
            remove = {tag_norm(t) for t in body.get("remove", [])}
            snapshot()
            for uid in ids:
                cur = [t for t in TAGS.get(uid, []) if t not in remove]
                cur += [t for t in add if t not in cur]
                TAGS[uid] = cur
            save({"op": "bulk", "ids": ids, "add": add, "remove": sorted(remove)})
            return {"ok": True, "changed": len(ids)}
        if path == "/api/move":
            ids = [i for i in body["ids"] if i in DOCS]
            to = body.get("to")
            if to is not None:
                to = canonical(str(to), existing_folders())
            snapshot()
            at = after_tree()
            for uid in ids:
                if to is None or to == auto_after(uid, at=at):
                    MOVES.pop(uid, None)     # stay where it is
                else:
                    MOVES[uid] = to
            save({"op": "move", "ids": ids, "to": to})
            return {"ok": True, "changed": len(ids)}
        if path == "/api/delete":
            ids = [i for i in body["ids"] if i in DOCS]
            snapshot()
            if body.get("undo"):
                DELETES[:] = [u for u in DELETES if u not in ids]
            else:
                DELETES.extend(u for u in ids if u not in DELETES)
            save({"op": "undelete" if body.get("undo") else "delete", "ids": ids})
            return {"ok": True, "changed": len(ids)}
        if path == "/api/folder":
            src = body["path"]
            to = body.get("to")
            if src not in set(tablet_folders()[0]) | set(folder_list()):
                return {"ok": False, "error": "no such folder"}
            snapshot()
            if to == "__keep__":
                FOLDER_MAP.pop(src, None)
            elif to is None:
                FOLDER_MAP[src] = None      # remove if it ends up empty
            else:
                to = "/".join(x.strip() for x in str(to).split("/") if x.strip())
                if not to:
                    return {"ok": False, "error": "empty name"}
                if to == src:
                    FOLDER_MAP.pop(src, None)
                else:
                    FOLDER_MAP[src] = to
            save({"op": "folder", "path": src, "to": to})
            return {"ok": True}
        if path == "/api/newfolder":
            op = body.get("op", "add")
            p_ = "/".join(x.strip() for x in str(body.get("path", "")).split("/") if x.strip())
            if not p_:
                return {"ok": False, "error": "empty name"}
            at = after_tree()
            snapshot()
            if op == "add":
                p_ = canonical(p_, existing_folders())
                if p_ in at["path_to_id"] or p_ in NEW_FOLDERS:
                    return {"ok": False, "error": "that folder already exists"}
                NEW_FOLDERS.append(p_)
                save({"op": "newfolder", "path": p_})
                return {"ok": True, "path": p_}
            if p_ in at["path_to_id"]:
                return {"ok": False, "error": "that's an existing folder: use its ⋯ menu in the Now view"}
            if op == "rename":
                to = "/".join(x.strip() for x in str(body.get("to", "")).split("/") if x.strip())
                if not to:
                    return {"ok": False, "error": "empty name"}
                fix = lambda x: to + x[len(p_):] if x == p_ or x.startswith(p_ + "/") else x
                NEW_FOLDERS[:] = list(dict.fromkeys(fix(x) for x in NEW_FOLDERS))
                for uid, t in list(MOVES.items()):
                    MOVES[uid] = fix(t)
                save({"op": "newfolder-rename", "path": p_, "to": to})
                return {"ok": True}
            if op == "delete":
                NEW_FOLDERS[:] = [x for x in NEW_FOLDERS if not (x == p_ or x.startswith(p_ + "/"))]
                n = 0
                for uid, t in list(MOVES.items()):
                    if t == p_ or t.startswith(p_ + "/"):
                        del MOVES[uid]
                        n += 1
                save({"op": "newfolder-delete", "path": p_, "docs": n})
                return {"ok": True, "docs": n}
            return {"ok": False, "error": "unknown op"}
        if path == "/api/moves/reset":
            snapshot()
            MOVES.clear()
            MOVES.update(initial_moves() if body.get("to") == "suggested" else {})
            if body.get("to") != "suggested":
                FOLDER_MAP.clear()          # "keep everything where it is" includes folders
                NEW_FOLDERS.clear()
            save({"op": "moves-reset", "to": body.get("to")})
            return {"ok": True, "moves": len(MOVES)}
        if path == "/api/tag":
            op, tag = body["op"], tag_norm(body["tag"])
            to = tag_norm(body.get("to", ""))
            if op in ("rename", "merge") and not to:
                return {"ok": False, "error": "new name needed"}
            snapshot()
            n = 0
            for uid, tags in TAGS.items():
                if tag not in tags:
                    continue
                n += 1
                new = []
                for t in tags:
                    if t == tag:
                        if op == "drop":
                            continue
                        t = to
                    if t not in new:
                        new.append(t)
                TAGS[uid] = new
            save({"op": op, "tag": tag, "to": to, "docs": n})
            return {"ok": True, "docs": n}
        raise KeyError("endpoint")


def init_moves():
    global MOVES
    if MOVES is None:
        MOVES = initial_moves() if load_placements() else {}
        if MOVES:
            json.dump(MOVES, open(MOVES_FILE, "w", encoding="utf-8"), indent=1, ensure_ascii=False)


if __name__ == "__main__":
    init_moves()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"tag browser on http://127.0.0.1:{PORT}  ({len(DOCS)} documents; edits -> {FINAL})", flush=True)
    srv.serve_forever()
