#!/usr/bin/env python3
"""Look at the tablet and report what changed since the last sync / last "mark as seen".

usage: python3 watch.py            fetch from the tablet, print changes, add new ones to records/changes-log.jsonl
       python3 watch.py --accept   ...then remember the tablet as it is now (marks the changes as seen)

Safe to run on a timer: it only reads from the tablet. If the tablet is off or away, it says so and exits 1.
"""
import sys

import tabletstate as ts


def main():
    try:
        ts.fetch()
    except Exception as e:
        print(f"tablet not reachable: {e}")
        sys.exit(1)
    res = ts.check()
    if res["baseline"]:
        print("first look: remembered the tablet as it is now; future runs report changes from here")
        return
    ch = res["changes"]
    print(f"{len(ch)} changes since {res['since']} ({res.get('why', '')})")
    for c in ch:
        if c["change"] in ("moved", "retagged"):
            print(f"  {c['change']:9} {c['name']}: {c['from']} -> {c['to']}")
        elif c["change"] == "renamed":
            print(f"  renamed   {c['from']} -> {c['name']}")
        else:
            print(f"  {c['change']:9} {c['name']}  ({c.get('folder') or 'top level'})")
    if "--accept" in sys.argv:
        ts.save_expected(ts.read_state(ts.MIRROR), "marked as seen (watch.py --accept)")
        print("marked as seen")


if __name__ == "__main__":
    main()
