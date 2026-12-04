#!/usr/bin/env python3
"""
Restore missing OpenCode chats from legacy `session` table into `session_v2`.

SAFE BY DEFAULT:
- Dry-run unless --apply is passed.
- Makes a timestamped backup of opencode.db (+wal/shm if present) before any write.
- Inserts ONLY rows that are missing from session_v2. No deletes, no updates.
- Targets ALL missing sessions by default. Use --directory to filter.

Usage (PowerShell):
  python .\restore-opencode-sessions.py                              # dry-run (all missing)
  python .\restore-opencode-sessions.py --directory IT-Dashboard     # dry-run (filter)
  python .\restore-opencode-sessions.py --apply                      # real restore (after closing OpenCode)

Recommended before --apply:
  - Close OpenCode desktop/TUI and stop background service if possible.
  - Keep the backup folder printed by this script.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
from datetime import datetime

DEFAULT_DB = os.path.expanduser(r"~/.local/share/opencode/opencode.db")


def cols(con: sqlite3.Connection, table: str) -> list[str]:
    cur = con.cursor()
    cur.execute(f"PRAGMA table_info([{table}])")
    return [r[1] for r in cur.fetchall()]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB, help="Path to opencode.db")
    ap.add_argument("--apply", action="store_true", help="Actually write changes (default: dry-run)")
    ap.add_argument("--directory", help="Only restore sessions whose directory contains this text (case-insensitive). Default: all missing sessions")
    ap.add_argument("--all-missing", action="store_true", help="(Compatibility) Restore all missing sessions (default behavior)")
    args = ap.parse_args()

    db = os.path.abspath(args.db)
    if not os.path.exists(db):
        print(f"ERROR: DB not found: {db}")
        return 2

    mode = "ro" if not args.apply else "rw"
    uri = f"file:{db.replace('?', '%3f')}?mode={mode}"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    cur = con.cursor()

    s_cols = cols(con, "session")
    v_cols = cols(con, "session_v2")
    common = [c for c in s_cols if c in v_cols]
    extras = [c for c in v_cols if c not in s_cols]
    if not common:
        print("ERROR: no common columns between session and session_v2")
        return 2

    where = "NOT EXISTS (SELECT 1 FROM session_v2 v WHERE v.id = s.id)"
    params: list[object] = []
    scope = "ALL missing sessions"
    if args.directory:
        where += " AND s.directory LIKE ?"
        params.append(f"%{args.directory}%")
        scope = f"Missing sessions where directory contains '{args.directory}' (including subagent children)"

    q = f"""
    SELECT {', '.join('s.' + '[' + c + ']' for c in common)}
    FROM session s
    WHERE {where}
    ORDER BY s.time_updated DESC
    """
    cur.execute(q, params)
    rows = cur.fetchall()

    print(f"DB: {db}")
    print(f"Mode: {'APPLY' if args.apply else 'DRY-RUN (no changes)'}")
    print(f"Scope: {scope}")
    print(f"Common columns copied: {len(common)}")
    print(f"session_v2-only columns (left as DB defaults/null): {extras}")
    print(f"Missing rows to restore: {len(rows)}")
    print()

    top = [r for r in rows if not r["parent_id"]]
    children = [r for r in rows if r["parent_id"]]
    print(f"Top-level: {len(top)}  |  Child/subagent: {len(children)}")
    print()
    print("Top-level sessions:")
    for r in top[:30]:
        ts = r["time_updated"]
        when = datetime.fromtimestamp(ts / 1000).strftime("%Y-%m-%d %H:%M:%S") if ts else "?"
        print(f"  - {when}  {r['id']}  {r['title']}")
    if len(top) > 30:
        print(f"  ... and {len(top)-30} more")

    if args.apply:
        if not rows:
            print("\nNothing to restore.")
            return 0

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup_dir = os.path.join(os.path.dirname(db), f"backup-before-session-restore-{stamp}")
        os.makedirs(backup_dir, exist_ok=True)
        for name in ["opencode.db", "opencode.db-wal", "opencode.db-shm"]:
            src = os.path.join(os.path.dirname(db), name)
            if os.path.exists(src):
                shutil.copy2(src, os.path.join(backup_dir, name))
                print(f"Backed up: {src} -> {backup_dir}")
        print(f"Backup dir: {backup_dir}")

        con.close()
        con = sqlite3.connect(db)
        cur = con.cursor()
        cols_list = ", ".join("[" + c + "]" for c in common)
        placeholders = ", ".join("?" for _ in common)
        insert = f"INSERT INTO session_v2 ({cols_list}) SELECT {placeholders} WHERE NOT EXISTS (SELECT 1 FROM session_v2 WHERE id = ?)"

        inserted = 0
        try:
            cur.execute("BEGIN IMMEDIATE")
            for r in rows:
                values = [r[c] for c in common]
                values.append(r["id"])
                cur.execute(insert, values)
                inserted += cur.rowcount
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

        print(f"\nAPPLIED: inserted {inserted} row(s) into session_v2.")
        print("Reopen OpenCode and check the session list.")
        return 0

    print("\nDry-run only. No changes made.")
    print("To apply for real (after closing OpenCode):")
    print(r"  python .\restore-opencode-sessions.py --apply")
    if not args.directory:
        print("To limit to one project/directory: add --directory IT-Dashboard")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
