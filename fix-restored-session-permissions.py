#!/usr/bin/env python3
"""
Fix restored OpenCode sessions that break session schema validation (HTTP 500).

Problem: restored rows may carry legacy `permission` JSON from the old `session` table,
but current session_v2 schema rejects that shape, causing 500 on session list/get.

Fix: set permission=NULL on restored rows (identified by comparing current DB to a pre-restore backup).
No other columns changed. No deletes.

SAFE BY DEFAULT: dry-run unless --apply is passed.
"""
from __future__ import annotations

import argparse
import glob
import os
import shutil
import sqlite3
from datetime import datetime

DEFAULT_DB = os.path.expanduser(r"~/.local/share/opencode/opencode.db")


def find_backup(db: str) -> str | None:
    d = os.path.dirname(db)
    patterns = [
        os.path.join(d, "manual-backup-before-session-restore-*", "opencode.db"),
        os.path.join(d, "backup-before-session-restore-*", "opencode.db"),
    ]
    candidates = []
    for p in patterns:
        candidates.extend(glob.glob(p))
    candidates.sort(reverse=True)
    return candidates[0] if candidates else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--backup", help="Pre-restore backup opencode.db (used to identify restored rows). Auto-detected if omitted.")
    ap.add_argument("--directory", help="Only fix sessions whose directory contains this text (case-insensitive). Default: all")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    db = os.path.abspath(args.db)
    bak = os.path.abspath(args.backup) if args.backup else find_backup(db)
    if not bak or not os.path.exists(bak):
        print("ERROR: Pre-restore backup not found. Pass --backup <path-to-pre-restore-opencode.db>")
        return 2
    if not os.path.exists(db):
        print(f"ERROR: DB not found: {db}")
        return 2

    con = sqlite3.connect(f"file:{bak.replace('?', '%3f')}?mode=ro", uri=True)
    cur = con.cursor()
    cur.execute("SELECT id FROM session_v2")
    old_ids = {r[0] for r in cur.fetchall()}
    con.close()

    con = sqlite3.connect(f"file:{db.replace('?', '%3f')}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    cur = con.cursor()

    where = "1=1"
    params = []
    if args.directory:
        where += " AND directory LIKE ?"
        params.append(f"%{args.directory}%")
    cur.execute(f"SELECT id,title,permission,parent_id,directory FROM session_v2 WHERE {where} ORDER BY time_updated DESC", params)
    rows = [dict(r) for r in cur.fetchall()]
    restored = [r for r in rows if r["id"] not in old_ids]
    needs_fix = [r for r in restored if r["permission"] is not None]

    print(f"DB: {db}")
    print(f"Backup (pre-restore): {bak}")
    print(f"Mode: {'APPLY' if args.apply else 'DRY-RUN (no changes)'}")
    print(f"Scope: {'all directories' if not args.directory else args.directory}")
    print(f"Restored rows (in DB but not in backup): {len(restored)}")
    print(f"Rows needing permission=NULL fix: {len(needs_fix)}")
    print()
    for r in needs_fix[:20]:
        print(f"  - {r['id']}  parent={r['parent_id'] is not None}  dir={str(r.get('directory',''))[:50]}  perm={str(r['permission'])[:70]}")
    if len(needs_fix) > 20:
        print(f"  ... and {len(needs_fix)-20} more")

    if not args.apply:
        print("\nDry-run only. No changes made.")
        print("To apply:")
        print(r"  python .\fix-restored-session-permissions.py --apply")
        if not args.directory:
            print("To limit to one project/directory: add --directory <name>")
        return 0

    if not needs_fix:
        print("\nNothing to fix.")
        return 0

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = os.path.join(os.path.dirname(db), f"backup-before-permission-fix-{stamp}")
    os.makedirs(backup_dir, exist_ok=True)
    for name in ["opencode.db", "opencode.db-wal", "opencode.db-shm"]:
        src = os.path.join(os.path.dirname(db), name)
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(backup_dir, name))
            print(f"Backed up: {src} -> {backup_dir}")

    con.close()
    con = sqlite3.connect(db)
    cur = con.cursor()
    try:
        cur.execute("BEGIN IMMEDIATE")
        fixed = 0
        for r in needs_fix:
            cur.execute("UPDATE session_v2 SET permission = NULL WHERE id = ? AND permission IS NOT NULL", (r["id"],))
            fixed += cur.rowcount
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    print(f"\nAPPLIED: set permission=NULL on {fixed} row(s).")
    print("Reopen/reload OpenCode and retry.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
