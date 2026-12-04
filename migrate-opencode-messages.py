#!/usr/bin/env python3
"""
Best-effort migration of legacy OpenCode message/part rows into session_message (v2).

Based on opencode v1-migration transformSession logic (packages/core/src/database/v1-migration.bun.ts).
Conservative port for common cases (user/assistant text, reasoning, tool, file).
Complex compaction/subtask edge cases handled minimally with warnings.

SAFE BY DEFAULT:
- Dry-run unless --apply is passed.
- Backs up opencode.db (+wal/shm) before any write.
- Inserts ONLY session_message rows that do not already exist (by id). No deletes, no updates.
- Targets ALL restored sessions by default (sessions present in session_v2 now but not in the pre-restore backup). Use --directory to filter.

Usage:
  python .\\migrate-opencode-messages.py                              # dry-run (all restored)
  python .\\migrate-opencode-messages.py --directory IT-Dashboard     # dry-run (filter)
  python .\\migrate-opencode-messages.py --apply                      # apply
"""
from __future__ import annotations

import argparse, glob, json, os, shutil, sqlite3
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


def jload(s):
    if not s:
        return None
    try:
        return json.loads(s)
    except Exception:
        return None


def as_obj(v):
    return v if isinstance(v, dict) else None


def as_list(v):
    return v if isinstance(v, list) else []


def as_str(v, default=""):
    return v if isinstance(v, str) else default


def unavailable_file(part: dict) -> str:
    label = part.get("filename") or ((part.get("source") or {}).get("uri") if isinstance(part.get("source"), dict) else None) or part.get("url") or "file"
    mime = part.get("mime") or "application/octet-stream"
    return f"[Attachment unavailable after migration: {label} ({mime})]"


def migrate_file(part: dict):
    url = as_str(part.get("url"))
    if not url.startswith("data:"):
        return []
    comma = url.find(",")
    if comma < 0:
        return []
    header = url[:comma]
    payload = url[comma + 1:]
    if header.endswith(";base64"):
        data = payload
    else:
        try:
            from urllib.parse import unquote_to_bytes
            import base64
            data = base64.b64encode(unquote_to_bytes(payload)).decode("ascii")
        except Exception:
            return []
    out = {
        "data": data,
        "mime": part.get("mime") or "application/octet-stream",
        "source": {"type": "uri", "uri": (part.get("source") or {}).get("uri")} if isinstance(part.get("source"), dict) and part.get("source", {}).get("type") == "resource" else {"type": "inline"},
    }
    if part.get("filename"):
        out["name"] = part["filename"]
    src = part.get("source")
    if isinstance(src, dict) and isinstance(src.get("text"), dict):
        t = src["text"]
        out["mention"] = {"text": t.get("value", ""), "start": t.get("start", 0), "end": t.get("end", 0)}
    return [out]


def migrate_tool(part: dict, fallback: int):
    state = as_obj(part.get("state")) or {}
    status = state.get("status")
    base = {
        "type": "tool",
        "id": part.get("callID") or part.get("id"),
        "name": part.get("tool"),
    }
    if part.get("metadata") is not None:
        base["native"] = part.get("metadata")
    if status == "completed":
        t = as_obj(state.get("time")) or {}
        compacted = t.get("compacted")
        if compacted is None:
            content = [{"type": "text", "text": as_str(state.get("output"))}]
            for f in as_list(state.get("attachments")):
                fo = as_obj(f)
                if not fo:
                    continue
                item = {"type": "file", "uri": fo.get("url"), "mime": fo.get("mime")}
                if fo.get("filename"):
                    item["name"] = fo.get("filename")
                content.append(item)
        else:
            content = [{"type": "text", "text": "[Old tool result content cleared]"}]
        return {
            **base,
            "state": {"status": "completed", "input": state.get("input"), "content": content, "metadata": state.get("metadata")},
            "time": {"created": t.get("start", fallback), "completed": t.get("end", fallback)},
        }
    if status == "error":
        t = as_obj(state.get("time")) or {}
        err = state.get("error")
        msg = err if isinstance(err, str) else json.dumps(err, ensure_ascii=False)
        st = {"status": "error", "input": state.get("input"), "error": {"type": "tool.execution", "message": msg}}
        meta = state.get("metadata")
        if isinstance(meta, dict) and isinstance(meta.get("output"), str):
            st["content"] = [{"type": "text", "text": meta["output"]}]
        if meta is not None:
            st["metadata"] = meta
        return {**base, "state": st, "time": {"created": t.get("start", fallback), "completed": t.get("end", fallback)}}
    t = as_obj(state.get("time")) or {}
    st = {
        "status": "error",
        "input": state.get("input"),
        "error": {"type": "tool.interrupted", "message": "Tool execution was interrupted before V2 migration"},
    }
    if status == "running" and state.get("metadata") is not None:
        st["metadata"] = state.get("metadata")
    return {**base, "state": st, "time": {"created": t.get("start", fallback)}}


def migrate_error(error: dict):
    data = as_obj(error.get("data")) or {}
    name = as_str(error.get("name"))
    message = data.get("message") if isinstance(data.get("message"), str) else ("The model exceeded its output limit" if name == "MessageOutputLengthError" else name)
    if name == "ProviderAuthError":
        typ = "provider.auth"
    elif name == "ContentFilterError":
        typ = "provider.content-filter"
    elif name == "ContextOverflowError":
        typ = "provider.invalid-request"
    elif name in ("StructuredOutputError", "MessageOutputLengthError"):
        typ = "provider.invalid-output"
    elif name == "MessageAbortedError":
        typ = "aborted"
    elif name == "APIError":
        typ = "provider.error"
    else:
        typ = "unknown"
    return {"type": typ, "message": message}


def normalize_finish(finish):
    if not finish:
        return None
    allowed = {"stop", "length", "tool-calls", "content-filter", "error", "unknown"}
    return finish if finish in allowed else "unknown"


def make_row(source_msg, msg_id, msg_type, data, seq):
    return {
        "id": msg_id,
        "session_id": source_msg["session_id"],
        "type": msg_type,
        "seq": seq,
        "time_created": source_msg["time_created"],
        "time_updated": source_msg["time_updated"],
        "data": data,
    }


def transform_session(session_row, messages, parts):
    warnings = []
    # decode messages
    decoded_msgs = []
    for row in messages:
        data = jload(row["data"])
        if not isinstance(data, dict):
            warnings.append({"reason": "invalid-message", "sessionID": session_row["id"], "messageID": row["id"]})
            continue
        decoded_msgs.append({"row": row, "data": data})
    decoded_msgs.sort(key=lambda x: (x["row"]["time_created"], x["row"]["id"]))

    # decode parts
    msg_ids = {r["id"] for r in messages}
    by_msg = {}
    for row in parts:
        data = jload(row["data"])
        if not isinstance(data, dict):
            warnings.append({"reason": "invalid-part", "sessionID": session_row["id"], "messageID": row.get("message_id"), "partID": row.get("id")})
            continue
        if row["message_id"] not in msg_ids:
            warnings.append({"reason": "orphan-part", "sessionID": session_row["id"], "messageID": row.get("message_id"), "partID": row.get("id"), "observedType": data.get("type")})
            continue
        by_msg.setdefault(row["message_id"], []).append({"row": row, "data": data})
    for k in by_msg:
        by_msg[k].sort(key=lambda x: (x["row"].get("time_created") or 0, x["row"].get("id") or ""))

    paired = set()
    projected = []

    def owned_parts(msg_id):
        return [p["data"] for p in by_msg.get(msg_id, [])]

    for item in decoded_msgs:
        mid = item["row"]["id"]
        if mid in paired:
            continue
        mdata = item["data"]
        role = mdata.get("role")
        owned = owned_parts(mid)

        if role == "user":
            compaction = next((p for p in owned if p.get("type") == "compaction"), None)
            if compaction:
                # find paired assistant summary
                paired_summary = None
                for cand in decoded_msgs:
                    cd = cand["data"]
                    if cd.get("role") == "assistant" and cd.get("parentID") == mid and cd.get("summary") is True:
                        paired_summary = cand
                        break
                if not paired_summary:
                    warnings.append({"reason": "unpaired-compaction", "sessionID": session_row["id"], "messageID": mid})
                    continue
                paired.add(paired_summary["row"]["id"])
                a = paired_summary["data"]
                if a.get("error") or (as_obj(a.get("time")) or {}).get("completed") is None:
                    continue
                summary_text = "\n\n".join(p.get("text", "") for p in owned_parts(paired_summary["row"]["id"]) if p.get("type") == "text" and p.get("text"))
                projected.append(make_row(item["row"], mid, "compaction", {
                    "status": "completed",
                    "reason": "auto" if compaction.get("auto") else "manual",
                    "summary": summary_text,
                    "time": {"created": item["row"]["time_created"]},
                }, 0))
                continue

            subtasks = [p for p in owned if p.get("type") == "subtask"]
            visible = [p for p in owned if p.get("type") == "text" and not p.get("ignored")]
            files = [p for p in owned if p.get("type") == "file"]
            agents = [p for p in owned if p.get("type") == "agent"]
            if subtasks and not visible and not files and not agents:
                continue
            ordinary = [p for p in visible if not p.get("synthetic")]
            synthetic = [p for p in visible if p.get("synthetic")]
            attachments = []
            unavailable = []
            for p in files:
                mf = migrate_file(p)
                if mf:
                    attachments.extend(mf)
                elif not as_str(p.get("url")).startswith("data:"):
                    unavailable.append(unavailable_file(p))
            text_parts = []
            for p in owned:
                if p.get("type") == "text" and not p.get("ignored") and not p.get("synthetic"):
                    text_parts.append(as_str(p.get("text")))
                elif p.get("type") == "file" and not as_str(p.get("url")).startswith("data:"):
                    text_parts.append(unavailable_file(p))
            text = "\n\n".join(text_parts)
            agent_attachments = []
            for p in agents:
                aobj = {"name": p.get("name")}
                src = p.get("source")
                if isinstance(src, dict):
                    aobj["mention"] = {"text": src.get("value", ""), "start": src.get("start", 0), "end": src.get("end", 0)}
                agent_attachments.append(aobj)

            if not ordinary and unavailable == [] and synthetic and not attachments and not agent_attachments:
                projected.append(make_row(item["row"], mid, "synthetic", {
                    "text": "\n\n".join(as_str(p.get("text")) for p in synthetic),
                    "time": {"created": item["row"]["time_created"]},
                }, 0))
                continue

            udata = {"text": text, "time": {"created": item["row"]["time_created"]}}
            if attachments:
                udata["files"] = attachments
            if agent_attachments:
                udata["agents"] = agent_attachments
            projected.append(make_row(item["row"], mid, "user", udata, 0))

            if synthetic:
                # deterministic synthetic id
                sid = mid[:-1] + ("a" if mid[-1] != "a" else "b")
                projected.append(make_row(item["row"], sid, "synthetic", {
                    "text": "\n\n".join(as_str(p.get("text")) for p in synthetic),
                    "time": {"created": item["row"]["time_created"]},
                }, 0))
            continue

        if role != "assistant":
            continue

        # skip subtask-linked assistant response (v1 pattern)
        parent_id = mdata.get("parentID")
        parent = next((c for c in decoded_msgs if c["row"]["id"] == parent_id), None)
        parent_owned = owned_parts(parent["row"]["id"]) if parent else []
        if any(p.get("type") == "subtask" for p in parent_owned) and any(p.get("type") == "tool" and p.get("tool") == "task" for p in owned):
            continue

        content = []
        for p in owned:
            ptype = p.get("type")
            if ptype == "text":
                c = {"type": "text", "text": as_str(p.get("text"))}
                if p.get("metadata") is not None:
                    c["native"] = p.get("metadata")
                content.append(c)
            elif ptype == "reasoning":
                c = {"type": "reasoning", "text": as_str(p.get("text"))}
                if p.get("metadata") is not None:
                    c["native"] = p.get("metadata")
                pt = as_obj(p.get("time")) or {}
                t = {"created": pt.get("start", item["row"]["time_created"])}
                if pt.get("end") is not None:
                    t["completed"] = pt.get("end")
                c["time"] = t
                content.append(c)
            elif ptype == "tool":
                content.append(migrate_tool(p, item["row"]["time_created"]))

        start = None
        for p in owned:
            if p.get("type") == "step-start" and p.get("snapshot"):
                start = p.get("snapshot")
                break
        if not start:
            for p in owned:
                if p.get("type") == "snapshot" and p.get("snapshot"):
                    start = p.get("snapshot")
                    break
        if not start:
            for p in owned:
                if p.get("type") == "patch" and p.get("hash"):
                    start = p.get("hash")
                    break
        end = None
        for p in owned:
            if p.get("type") == "step-finish" and p.get("snapshot"):
                end = p.get("snapshot")
        snapshot_files = []
        seenf = set()
        for p in owned:
            if p.get("type") == "patch":
                for f in as_list(p.get("files")):
                    if isinstance(f, str) and f not in seenf:
                        seenf.add(f); snapshot_files.append(f)

        finish = normalize_finish(mdata.get("finish"))
        model = {
            "providerID": mdata.get("providerID") or (as_obj(mdata.get("model")) or {}).get("providerID"),
            "id": mdata.get("modelID") or (as_obj(mdata.get("model")) or {}).get("id") or (as_obj(mdata.get("model")) or {}).get("modelID"),
            "variant": mdata.get("variant") or (as_obj(mdata.get("model")) or {}).get("variant") or "default",
        }
        tokens = as_obj(mdata.get("tokens")) or {}
        cache = as_obj(tokens.get("cache")) or {}
        adata = {
            "agent": mdata.get("agent"),
            "model": model,
            "content": content,
            "cost": mdata.get("cost", 0),
            "tokens": {
                "input": tokens.get("input", 0),
                "output": tokens.get("output", 0),
                "reasoning": tokens.get("reasoning", 0),
                "cache": {"read": cache.get("read", 0), "write": cache.get("write", 0)},
            },
            "time": {"created": item["row"]["time_created"]},
        }
        if start or end or snapshot_files:
            snap = {}
            if start: snap["start"] = start
            if end: snap["end"] = end
            if snapshot_files: snap["files"] = snapshot_files
            adata["snapshot"] = snap
        if finish:
            adata["finish"] = finish
        if mdata.get("error"):
            adata["error"] = migrate_error(as_obj(mdata.get("error")) or {})
        t = as_obj(mdata.get("time")) or {}
        if t.get("completed") is not None:
            adata["time"]["completed"] = item["row"]["time_updated"]
        projected.append(make_row(item["row"], mid, "assistant", adata, 0))

    # assign seq
    for i, m in enumerate(projected):
        m["seq"] = i
    return projected, warnings


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--backup", help="Pre-restore backup opencode.db used to identify restored sessions. Auto-detected if omitted.")
    ap.add_argument("--directory", help="Only migrate sessions whose directory contains this text (case-insensitive). Default: all restored sessions")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--all-restored", action="store_true", help="(Compatibility) Target all restored sessions (default behavior)")
    args = ap.parse_args()

    db = os.path.abspath(args.db)
    bak = os.path.abspath(args.backup) if args.backup else find_backup(db)
    if not bak or not os.path.exists(bak):
        print("ERROR: Pre-restore backup not found. Pass --backup <path-to-pre-restore-opencode.db>")
        return 2
    if not os.path.exists(db):
        print(f"ERROR: DB not found: {db}")
        return 2

    con = sqlite3.connect(f"file:{bak.replace('?','%3f')}?mode=ro", uri=True)
    cur = con.cursor()
    cur.execute("SELECT id FROM session_v2")
    old_v2 = {r[0] for r in cur.fetchall()}
    con.close()

    con = sqlite3.connect(f"file:{db.replace('?','%3f')}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    cur = con.cursor()

    where = "1=1"
    params = []
    if args.directory:
        where = "s.directory LIKE ?"
        params.append(f"%{args.directory}%")
    cur.execute(f"SELECT s.* FROM session s WHERE {where} ORDER BY s.time_updated DESC", params)
    sessions = [dict(r) for r in cur.fetchall()]
    # restored = in session table and in session_v2 now but not in backup session_v2
    cur.execute("SELECT id FROM session_v2")
    cur_v2 = {r[0] for r in cur.fetchall()}
    targets = [s for s in sessions if s["id"] in cur_v2 and s["id"] not in old_v2]

    print(f"DB: {db}")
    print(f"Backup (pre-restore): {bak}")
    print(f"Mode: {'APPLY' if args.apply else 'DRY-RUN (no changes)'}")
    scope = args.directory if args.directory else "all directories"
    print(f"Scope: {scope}")
    print(f"Target sessions (restored, missing from pre-restore backup): {len(targets)}")

    total_msgs = 0
    total_parts = 0
    total_out = 0
    total_warn = 0
    plan = []
    for s in targets:
        cur.execute("SELECT * FROM message WHERE session_id=? ORDER BY time_created, id", (s["id"],))
        msgs = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT * FROM part WHERE session_id=? ORDER BY time_created, id", (s["id"],))
        parts = [dict(r) for r in cur.fetchall()]
        projected, warnings = transform_session(s, msgs, parts)
        # skip ones that already exist in session_message
        cur.execute("SELECT id FROM session_message WHERE session_id=?", (s["id"],))
        existing = {r[0] for r in cur.fetchall()}
        to_insert = [m for m in projected if m["id"] not in existing]
        total_msgs += len(msgs)
        total_parts += len(parts)
        total_out += len(to_insert)
        total_warn += len(warnings)
        plan.append((s, len(msgs), len(parts), len(projected), len(to_insert), warnings))

    print(f"Legacy messages: {total_msgs} | legacy parts: {total_parts}")
    print(f"Projected session_message rows to insert: {total_out}")
    print(f"Warnings: {total_warn}")
    print()
    for s, mc, pc, proj, ins, warns in plan[:15]:
        flag = f" WARN={len(warns)}" if warns else ""
        print(f"- {str(s.get('title'))[:60]} | msgs={mc} parts={pc} projected={proj} insert={ins}{flag}")
    if len(plan) > 15:
        print(f"... and {len(plan)-15} more sessions")

    # show sample warnings
    all_warns = []
    for s, mc, pc, proj, ins, warns in plan:
        for w in warns[:5]:
            all_warns.append(w)
    if all_warns:
        print("\nSample warnings:")
        for w in all_warns[:15]:
            print(" ", w)

    if not args.apply:
        print("\nDry-run only. No changes made.")
        print("To apply:")
        print(r"  python .\migrate-opencode-messages.py --apply")
    if not args.directory:
        print("To limit to one project/directory: add --directory IT-Dashboard")
        con.close()
        return 0

    if total_out == 0:
        print("\nNothing to insert.")
        con.close()
        return 0

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = os.path.join(os.path.dirname(db), f"backup-before-message-migration-{stamp}")
    os.makedirs(backup_dir, exist_ok=True)
    for name in ["opencode.db", "opencode.db-wal", "opencode.db-shm"]:
        src = os.path.join(os.path.dirname(db), name)
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(backup_dir, name))
            print(f"Backed up: {src} -> {backup_dir}")
    con.close()

    con = sqlite3.connect(db)
    cur = con.cursor()
    inserted = 0
    try:
        cur.execute("BEGIN IMMEDIATE")
        for s, mc, pc, proj, ins, warns in plan:
            # recompute to insert (safe)
            cur2 = con.cursor()
            cur2.execute("SELECT * FROM message WHERE session_id=? ORDER BY time_created, id", (s["id"],))
            msgs = [dict(zip([d[0] for d in cur2.description], r)) for r in cur2.fetchall()]
            cur2.execute("SELECT * FROM part WHERE session_id=? ORDER BY time_created, id", (s["id"],))
            parts = [dict(zip([d[0] for d in cur2.description], r)) for r in cur2.fetchall()]
            projected, _warnings = transform_session(s, msgs, parts)
            for m in projected:
                cur.execute(
                    """INSERT OR IGNORE INTO session_message (id, session_id, type, seq, time_created, time_updated, data)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (m["id"], m["session_id"], m["type"], m["seq"], m["time_created"], m["time_updated"], json.dumps(m["data"], ensure_ascii=False, separators=(',',':')))
                )
                inserted += cur.rowcount
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

    print(f"\nAPPLIED: inserted {inserted} session_message row(s).")
    print("Reopen OpenCode and check the chats.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())