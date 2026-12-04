#!/usr/bin/env python3
"""
Fix restored IT-Dashboard sessions that break OpenCode session schema validation.

Problem: restored rows copied `permission` from legacy `session` table as a JSON array,
but current session_v2 schema rejects that shape, causing 500 on session list/get.

Fix: set permission=NULL on the 56 restored IT-Dashboard rows (identified by comparing
current DB to the pre-restore backup). No other columns changed. No deletes.

SAFE BY DEFAULT: dry-run unless --apply is passed.
"""
from __future__ import annotations
import argparse, os, shutil, sqlite3
from datetime import datetime

DEFAULT_DB = os.path.expanduser(r"~/.local/share/opencode/opencode.db")
DEFAULT_BACKUP = r"C:\Users\brett.bockstein\.local\share\opencode\manual-backup-before-session-restore-20261204-145940\opencode.db"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--backup", default=DEFAULT_BACKUP, help="Pre-restore backup DB (used to identify inserted rows)")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    db = os.path.abspath(args.db)
    bak = os.path.abspath(args.backup)
    for p,label in [(db,'DB'),(bak,'Backup')]:
        if not os.path.exists(p):
            print(f"ERROR: {label} not found: {p}")
            return 2

    con = sqlite3.connect(f"file:{bak.replace('?','%3f')}?mode=ro", uri=True)
    cur = con.cursor()
    cur.execute("SELECT id FROM session_v2 WHERE directory LIKE '%IT-Dashboard%'")
    old_ids = {r[0] for r in cur.fetchall()}
    con.close()

    con = sqlite3.connect(f"file:{db.replace('?','%3f')}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    cur = con.cursor()
    cur.execute("SELECT id,title,permission,parent_id FROM session_v2 WHERE directory LIKE '%IT-Dashboard%' ORDER BY time_updated DESC")
    rows = [dict(r) for r in cur.fetchall()]
    restored = [r for r in rows if r['id'] not in old_ids]
    needs_fix = [r for r in restored if r['permission'] is not None]

    print(f"DB: {db}")
    print(f"Backup (pre-restore): {bak}")
    print(f"Mode: {'APPLY' if args.apply else 'DRY-RUN (no changes)'}")
    print(f"Restored IT-Dashboard rows (in DB but not in backup): {len(restored)}")
    print(f"Rows needing permission=NULL fix: {len(needs_fix)}")
    print()
    for r in needs_fix[:15]:
        print(f"  - {r['id']}  parent={r['parent_id'] is not None}  perm={str(r['permission'])[:80]}")
    if len(needs_fix) > 15:
        print(f"  ... and {len(needs_fix)-15} more")

    if not args.apply:
        print("\nDry-run only. No changes made.")
        print("To apply:")
        print(r"  python .\fix-restored-opencode-chat-permissions.py --apply")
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
            cur.execute("UPDATE session_v2 SET permission = NULL WHERE id = ? AND permission IS NOT NULL", (r['id'],))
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

if __name__ == '__main__':
    raise SystemExit(main())
