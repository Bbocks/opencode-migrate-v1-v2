# opencode-migrate-v1-v2

Best-effort helper scripts for recovering OpenCode chats lost/missing after the v1→v2 migration gap (sessions/messages left in legacy `session`/`message`/`part` tables and not imported into `session_v2`/`session_message`).

## Context

- OpenCode DB: `%USERPROFILE%\.local\share\opencode\opencode.db`
- Related issues: anomalyco/opencode #50130, #58840, #57000, #58041
- Related fix PR: anomalyco/opencode #54272 (`fix(core): import V1 sessions created after migration completes`)

These scripts were used to recover missing IT-Dashboard chats. They are **safe by default** (dry-run unless `--apply`) and make timestamped DB backups before writes.

## Scripts

### 1) `restore-opencode-it-dashboard-chats.py`
Copies missing session metadata rows from legacy `session` -> `session_v2` (no deletes/updates).

```powershell
python .\restore-opencode-it-dashboard-chats.py                 # dry-run (IT-Dashboard only)
python .\restore-opencode-it-dashboard-chats.py --apply         # apply
python .\restore-opencode-it-dashboard-chats.py --all-missing   # dry-run all missing sessions
python .\restore-opencode-it-dashboard-chats.py --all-missing --apply
```

### 2) `fix-restored-opencode-chat-permissions.py`
Fixes restored rows that cause `Schema validation failed` / HTTP 500 because legacy `permission` JSON is not accepted by current `session_v2` schema. Sets `permission=NULL` only on restored rows identified via the pre-restore backup.

```powershell
python .\fix-restored-opencode-chat-permissions.py         # dry-run
python .\fix-restored-opencode-chat-permissions.py --apply # apply
```

Note: the script defaults to the original pre-restore backup path used during recovery. Pass `--backup <path>` if needed.

### 3) `migrate-opencode-it-dashboard-messages.py`
Best-effort port of OpenCode's `transformSession` (v1-migration) to migrate legacy `message`/`part` rows into `session_message`.

```powershell
python .\migrate-opencode-it-dashboard-messages.py                 # dry-run (restored IT-Dashboard)
python .\migrate-opencode-it-dashboard-messages.py --apply         # apply
python .\migrate-opencode-it-dashboard-messages.py --all-restored  # dry-run all restored sessions
python .\migrate-opencode-it-dashboard-messages.py --all-restored --apply
```

## Recommended order

1. Close OpenCode (and ideally `opencode service stop`).
2. Back up `opencode.db`, `opencode.db-wal`, `opencode.db-shm`.
3. Run restore script (dry-run, then `--apply`).
4. Run permission-fix script if session list/open returns 500 schema validation errors.
5. Run message migration script (dry-run, then `--apply`).
6. Reopen OpenCode.

## Notes

- These scripts target the specific recovery case encountered on 2026-12-04 (OpenCode 2.4.4, Windows). Review before using elsewhere.
- The message migration is best-effort; it covers common user/assistant/text/reasoning/tool cases and may skip edge cases (with warnings).
- Always keep backups.
