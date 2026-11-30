# reMarkable Organiser

Tag, sort and tidy the documents on a reMarkable tablet with a local AI model. It runs on your own
computer, against a backup of the tablet, and shows everything in a browser page before anything
changes on the tablet.

- **Catalogue**: lists every folder and document (name, folder, tags, pages, dates) from a backup.
- **Online lookup** (optional): looks up published books by title in Open Library for their subjects.
  Only a cleaned-up title and author are sent, and personal documents are skipped.
- **AI summaries and tags**: a local vision model (through LM Studio or any OpenAI-style server) reads
  each PDF, EPUB or handwritten notebook. It writes a short summary and picks tags from a shared tag
  pool that grows as it goes, so tags stay consistent.
- **Folder suggestions**: the model designs a folder layout and suggests where each document goes.
- **Tag browser**: a local web page for reviewing everything. You can edit tags, drag documents onto
  folders, rename or move whole folders, make new ones and **delete documents to the tablet's trash**,
  with undo.
- **Sync to the tablet**: writes tags, moves, folder changes and deletions onto the tablet over SSH,
  after backing up every file it changes. The changes are also flagged for reMarkable cloud sync.
- **Change watcher**: keeps a record of what was synced and reports what changed on the tablet since.
- **Backup follows the tablet**: after each sync, moves, renames and tags are copied into your main
  backup, and documents deleted from the tablet are put aside (not erased) until you empty them.

Tested on a reMarkable Paper Pro. The file format is the same on the reMarkable 2, and the `.rm`
reader handles both v5 and v6 pages.

## Requirements

- Python 3.10+, with [Pillow](https://pypi.org/project/pillow/) and
  [PyMuPDF](https://pypi.org/project/PyMuPDF/): `pip install pillow pymupdf`
- SSH access to the tablet as root (the password is under Settings > Help > Copyrights and licenses;
  the Paper Pro needs developer mode turned on first), ideally with an SSH key, and `rsync` on your
  computer.
- For the AI steps: [LM Studio](https://lmstudio.ai) (or another OpenAI-compatible server) with a
  vision model loaded, e.g. Gemma 3 12B.

## Setup

Copy `examples/settings.example.json` to `settings.json` next to the scripts, then edit it. It is
git-ignored, so your addresses and lists stay private.

| Setting | What it is |
|---|---|
| `tablet` | `root@<address>` of the tablet (default `root@10.11.99.1`, over USB) |
| `lm_url`, `lm_model` | the model server and model (also `scheme_model`, `place_model` for folders.py) |
| `backups` | where backups go, and where Apply saves its before-copies |
| `backup_xochitl` | the backup the tag browser reads thumbnails from |
| `suggested_tags` | tags to start the pool with |
| `lookup` | your own folders and name patterns never to look up online, and bad author names |

Environment variables of the same name in capitals (`TABLET`, `LM_URL`, `LM_MODEL`) override the file.

## Step by step

```bash
# 1. Back up the tablet (everything the notebook app keeps)
rsync -a root@<tablet>:/home/root/.local/share/remarkable/xochitl/ ~/Backups/reMarkable/2026-01-01/xochitl/

# 2. Catalogue: names, folders, tags
python3 inventory.py ~/Backups/reMarkable/2026-01-01/xochitl catalogue

# 3. Optional: look up published books online (see first what would be sent with --dry-run)
python3 lookup.py catalogue --dry-run
python3 lookup.py catalogue

# 4. AI summaries and tags (cached in catalogue/ai/, so it can be stopped and run again)
python3 summarize.py ~/Backups/reMarkable/2026-01-01/xochitl catalogue --workers 4

# 5. Tidy the tags (copy examples/tag-rules.example.json to catalogue/tag-rules.json first) and build
python3 build.py catalogue

# 6. Optional: folder suggestions
python3 folders.py catalogue scheme
python3 folders.py catalogue place --workers 4

# 7. Review and sync in the browser
python3 tagui.py catalogue
# then open http://127.0.0.1:8765
```

If you have already decided on a structure yourself, write it as `catalogue/structure.json` (see
`examples/structure.example.json`) and load it with `python3 load_structure.py catalogue`. It renames
and moves whole folders (keeping their IDs) and moves documents by folder and name.

## The tag browser

- **Tags / Folders** side panel: filter by tag; browse the folders as they are now, or as they will be
  after the sync. Each folder has a menu to rename it, move it or remove it once it's empty, and
  **+ New folder** makes one.
- **Cards**: edit tags, drag a card onto a folder or pick one from its folder menu, or press
  **🗑 Delete**. Select several for bulk tagging, moving or deleting.
- **Filters**: not on the tablet yet, untagged, moving, to trash; and **Loose documents** groups the
  documents outside any folder by where they would go.
- **Sync to tablet**: shows exactly what will change, and you can apply *moves only*, *tags only* or
  *both*, or one document at a time to try it out. Apply:
  1. reads the tablet again and backs up every file it will change to `<backups>/<time>-before-tags/`;
  2. stops the notebook app for a few seconds, writes the files and starts it again;
  3. reads the tablet back to check, and adds it all to `records/sync-log.jsonl`.
- **Delete** never erases anything: Apply moves the document to the tablet's own trash, where it can
  be restored or emptied from the tablet.
- **Changes**: what changed on the tablet since the last sync (`python3 watch.py` does the same from
  the command line, and can run on a timer), and the state of your backup.

## The backup follows the tablet

After each Apply (or with **Bring it up to date** in the Changes panel, or
`python3 backup_mirror.py <backup>/xochitl --apply`), the main backup is compared with the tablet:

- documents and folders moved or renamed on the tablet are moved or renamed in the backup too;
- changed tags are copied into the backup's own `.content` files (nothing else in them changes, so
  they still match the pages the backup holds);
- new folders are copied in; new documents are only counted (back up again to get their pages);
- documents now in the tablet's trash, or gone from it, are **put aside**: all their files are moved to
  `deleted/` beside the backup and listed in the Changes panel, until you press **Empty for good**.

Every backup file it changes is copied first to `replaced/<time>/` beside the backup. If the copy of
the tablet it compares against looks incomplete, it stops rather than putting things aside. Start the
tag browser with `--frozen-backup` to leave the backup alone.

Every edit is saved as you go (`catalogue/tags-final.json`, `moves-final.json`, `folder-map.json`,
`new-folders.json`, `deletes.json`) and can be undone.

## Cloud sync

Changed files are marked the way the notebook app marks its own edits (`lastModified`,
`metadatamodified`, `modified`, `synced: false`), so a tablet with cloud sync uploads them; the
reMarkable website shows them after a short delay. Start the tag browser with `--no-cloud-flags` to
leave those fields alone. Folders keep their IDs when they are renamed or moved, so anything that
refers to a folder by its ID keeps working.

## Files

| File | What it does |
|---|---|
| `inventory.py` | the catalogue of a backup |
| `rmlines.py` | reads and draws `.rm` pages (v5 and v6), for handwriting and thumbnails |
| `lookup.py` | Open Library lookup |
| `summarize.py` | AI summaries and tags, with the shared tag pool (`tags.json`) |
| `build.py` | applies `tag-rules.json` and writes the finished catalogue (CSV, JSON, Markdown) |
| `folders.py` | AI folder layout and placements |
| `load_structure.py` | loads a structure you wrote into the tag browser's plan |
| `tagui.py`, `tagui.html` | the tag browser and tablet sync |
| `tabletstate.py`, `watch.py` | the sync record and change watcher |
| `backup_mirror.py` | keeps the main backup following the tablet |
| `settings.py` | reads `settings.json` |

## Cautions

Editing the tablet's files directly is not supported by reMarkable. This tool backs up everything it
changes, writes only metadata (names, parents, tags), never touches your pages, and checks the result.
Still, keep a full backup, and try Apply on one document first.

## Licence

MIT
