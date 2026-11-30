"""Remember what the tablet looks like and spot what changed since.

records/expected.json     the tablet as it should be after the last sync (or last "mark as seen")
records/sync-log.jsonl    one line per document changed by an Apply (tags / folder before -> after)
records/changes-log.jsonl one line per change found on the tablet that we didn't make
"""
import datetime
import glob
import json
import os
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
RECORDS = os.path.join(HERE, "records")
EXPECTED = os.path.join(RECORDS, "expected.json")
SYNC_LOG = os.path.join(RECORDS, "sync-log.jsonl")
CHANGES_LOG = os.path.join(RECORDS, "changes-log.jsonl")
MIRROR = os.path.join(RECORDS, "tablet-mirror")   # .metadata/.content copied from the tablet

import settings  # noqa: E402

TABLET = settings.TABLET
TABLET_DIR = "/home/root/.local/share/remarkable/xochitl"


def now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def _load(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def fetch(dest=MIRROR):
    """Copy the tablet's .metadata and .content files (small) into dest."""
    os.makedirs(dest, exist_ok=True)
    r = subprocess.run(["rsync", "-a", "--delete", "--include=*.content", "--include=*.metadata", "--exclude=*",
                        f"{TABLET}:{TABLET_DIR}/", dest.rstrip("/") + "/"],
                       capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        raise RuntimeError("rsync from tablet failed: " + r.stderr.strip()[:300])
    open(os.path.join(dest, ".fetched"), "w").write(datetime.datetime.now().strftime("%Y-%m-%d %H:%M"))


def read_state(src):
    """{doc id: {name, folder, tags, kind, modified}} for every document not in the trash."""
    meta = {}
    for p in glob.glob(os.path.join(src, "*.metadata")):
        m = _load(p)
        if m and not m.get("deleted"):
            meta[os.path.basename(p)[:-9]] = m

    def path_of(uid, seen=()):
        m = meta.get(uid)
        if not m or uid in seen or m.get("parent") == "trash":
            return None
        parent = m.get("parent", "")
        name = m.get("visibleName", "")
        if not parent:
            return name
        pp = path_of(parent, seen + (uid,))
        return None if pp is None else pp + "/" + name

    state = {}
    for uid, m in meta.items():
        if m.get("type") != "DocumentType":
            continue
        parent = m.get("parent", "")
        if parent == "trash":
            continue
        folder = "" if not parent else path_of(parent)
        if folder is None:
            continue  # inside a trashed folder
        c = _load(os.path.join(src, uid + ".content"), {}) or {}
        state[uid] = {"name": m.get("visibleName", ""), "folder": folder,
                      "tags": sorted(t.get("name", "") for t in c.get("tags") or []),
                      "kind": c.get("fileType", ""), "modified": str(m.get("lastModified", ""))}
    return state


def load_expected():
    return _load(EXPECTED)


def save_expected(state, why):
    os.makedirs(RECORDS, exist_ok=True)
    data = {"saved": now(), "why": why, "docs": state}
    tmp = EXPECTED + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
    os.replace(tmp, EXPECTED)


def diff(expected_docs, current):
    """List of changes between the remembered tablet and the tablet now."""
    out = []
    for uid, cur in current.items():
        old = expected_docs.get(uid)
        if old is None:
            out.append({"id": uid, "change": "added", "name": cur["name"], "folder": cur["folder"], "kind": cur["kind"]})
            continue
        if cur["name"] != old["name"]:
            out.append({"id": uid, "change": "renamed", "name": cur["name"], "from": old["name"]})
        if cur["folder"] != old["folder"]:
            out.append({"id": uid, "change": "moved", "name": cur["name"], "from": old["folder"], "to": cur["folder"]})
        if cur["tags"] != old["tags"]:
            out.append({"id": uid, "change": "retagged", "name": cur["name"], "from": old["tags"], "to": cur["tags"]})
        if cur["modified"] != old["modified"] and cur["name"] == old["name"] and cur["folder"] == old["folder"] \
                and cur["tags"] == old["tags"]:
            out.append({"id": uid, "change": "edited", "name": cur["name"], "folder": cur["folder"]})
    for uid, old in expected_docs.items():
        if uid not in current:
            out.append({"id": uid, "change": "removed", "name": old["name"], "folder": old["folder"]})
    order = {"added": 0, "removed": 1, "renamed": 2, "moved": 3, "retagged": 4, "edited": 5}
    return sorted(out, key=lambda c: (order[c["change"]], c["name"].lower()))


def log_lines(path, rows):
    if not rows:
        return
    os.makedirs(RECORDS, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def read_log(path, last=200):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        lines = f.readlines()[-last:]
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def check(src=MIRROR, record=True):
    """Compare the tablet (as last fetched into src) with what we remember.
    With record=True new changes are appended to changes-log.jsonl (once each)."""
    exp = load_expected()
    current = read_state(src)
    if exp is None:
        save_expected(current, "first look at the tablet")
        return {"baseline": True, "changes": [], "since": now()}
    changes = diff(exp["docs"], current)
    if record and changes:
        seen = {(c.get("id"), c.get("change"), json.dumps(c.get("to")), c.get("name"))
                for c in read_log(CHANGES_LOG, 5000) if c.get("since") == exp["saved"]}
        new = [c for c in changes if (c["id"], c["change"], json.dumps(c.get("to")), c["name"]) not in seen]
        log_lines(CHANGES_LOG, [{"seen": now(), "since": exp["saved"], **c} for c in new])
    return {"baseline": False, "changes": changes, "since": exp["saved"], "why": exp.get("why", "")}
