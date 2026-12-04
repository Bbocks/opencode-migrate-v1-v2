# opencode-migrate-v1-v2

Helper scripts for recovering OpenCode chats missing after the v1→v2 migration gap (sessions/messages left in legacy `session`/`message`/`part` tables and not imported into `session_v2`/`session_message`).

I built this to fix an issue for myself on Windows. Not planning on Mac or Linux support.

Works for **all chats/projects** (not limited to one directory). By default scripts target all missing/restored sessions; use `--directory <name>` to limit to a specific project.

## Context

- OpenCode DB: `%USERPROFILE%\.local\share\opencode\opencode.db`
- Related issues:
  - [anomalyco/opencode#50130](https://github.com/anomalyco/opencode/issues/50130)
  - [anomalyco/opencode#58840](https://github.com/anomalyco/opencode/issues/58840)
  - [anomalyco/opencode#57000](https://github.com/anomalyco/opencode/issues/57000)
  - [anomalyco/opencode#58041](https://github.com/anomalyco/opencode/issues/58041)
- Related fix PR: [anomalyco/opencode#54272](https://github.com/anomalyco/opencode/pull/54272) (`fix(core): import V1 sessions created after migration completes`)

These scripts are **safe by default** (dry-run unless `--apply`) and make timestamped DB backups before writes.

## Scripts

### 1) `restore-opencode-sessions.py`
Copies missing session metadata rows from legacy `session` -> `session_v2` (no deletes/updates).

```powershell
python .\restore-opencode-sessions.py                         # dry-run (all missing)
python .\restore-opencode-sessions.py --directory <name> # dry-run (one project)
python .\restore-opencode-sessions.py --apply                 # apply
```

### 2) `fix-restored-session-permissions.py`
Fixes restored rows that cause `Schema validation failed` / HTTP 500 because legacy `permission` JSON is not accepted by current `session_v2` schema. Sets `permission=NULL` only on restored rows (identified by comparing to a pre-restore backup).

```powershell
python .\fix-restored-session-permissions.py                         # dry-run
python .\fix-restored-session-permissions.py --directory <name> # dry-run (one project)
python .\fix-restored-session-permissions.py --apply                 # apply
```

If auto-detection fails, pass `--backup <path-to-pre-restore-opencode.db>`.

### 3) `migrate-opencode-messages.py`
Best-effort port of OpenCode's `transformSession` (v1-migration) to migrate legacy `message`/`part` rows into `session_message`.

```powershell
python .\migrate-opencode-messages.py                         # dry-run (all restored)
python .\migrate-opencode-messages.py --directory <name> # dry-run (one project)
python .\migrate-opencode-messages.py --apply                 # apply
```

If auto-detection fails, pass `--backup <path-to-pre-restore-opencode.db>`.

## Recommended order

1. Close OpenCode (and ideally `opencode service stop`).
2. Back up `opencode.db`, `opencode.db-wal`, `opencode.db-shm`.
3. Run `restore-opencode-sessions.py` (dry-run, then `--apply`).
4. If session list/open returns 500 schema validation errors, run `fix-restored-session-permissions.py` (dry-run, then `--apply`).
5. Run `migrate-opencode-messages.py` (dry-run, then `--apply`).
6. Reopen OpenCode.

## Notes

- Review before use. Tested on Windows with OpenCode 2.4.4.
- Message migration is best-effort; it covers common user/assistant/text/reasoning/tool cases and may skip edge cases (with warnings).
- Always keep backups.
