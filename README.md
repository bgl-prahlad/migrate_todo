# migrate-todo

A local, privacy-first Python CLI to back up **Microsoft To Do** tasks (read-only) and migrate them into **Google Tasks** — preserving lists, notes, due dates, timed reminders, time zones, importance flags, recurrence rules, subtasks, and completed task history.

## Key Features
- **Privacy-first & local-only:** Zero intermediary servers, telemetry, or analytics. Backups, SQLite state, plans, and reports stay outside the repository directory.
- **Read-only source access:** Requests only Microsoft Graph delegated `Tasks.Read` (never `Tasks.ReadWrite`, never `/delta`). Your Microsoft To Do data is never modified or deleted.
- **Lossless backup:** Exports immutable, read-only timestamped backups with raw API JSON (unknown fields preserved verbatim), a versioned normalized JSON model, and SHA-256 checksum manifests.
- **Graph `$batch` & throttling safety:** Batches up to 20 read-only `GET` sub-requests across 4 `dependsOn` lanes (aligned with Microsoft's published 4-concurrent / 10,000-per-10-min Outlook/To Do limits), honoring `Retry-After` up to 600s.
- **Hybrid Google Tasks migration (`MCP + REST`):**
  - **Active recurring tasks** → native Google Tasks **MCP** `recurrenceRule` (`daily`, `weekly`, `absoluteMonthly`, `relativeMonthly`, `absoluteYearly`, `interval`, `countLimit`, `endDate`), `scheduledDate`, `scheduledTime`, IANA `timeZone`, and `starred` (`importance: high`).
  - **Recurring tasks with checklist items** → native MCP recurrence with steps folded cleanly into notes as `[ ]` / `[x]` lines (since Google Tasks does not support subtasks on recurring tasks).
  - **Active non-recurring tasks with subtasks** → native **REST v1** parent/subtask hierarchy.
  - **Completed task history (opt-in)** → migrated into **Completed** with optional `[MS To Do metadata]` notes block, `[done YYYY-MM-DD]` title tags (`--tag-completed-done-date`), and optional `--fold-completed-checklists` (so completed subtasks stay in parent task context and `Completed` counts stay 1:1).
- **Idempotent & resumable:** Persistent local SQLite state maps every source ID to its destination ID. Ambiguous create failures (timeouts / `5xx`) halt without blind retries; `403 Quota Exceeded` on Google Tasks REST pauses and retries safely after a cooldown.
- **Offline dry-run & verification:** `plan` executes zero network calls; `verify` reads Google Tasks with `showCompleted=true&showHidden=true` to reconcile counts, note hashes, due dates, statuses, and subtask parent links.
- **OS-backed token storage:** Stores OAuth caches in the OS keyring (chunked for Windows Credential Manager's per-entry limit) with separate entries for Microsoft, Google REST, and Google MCP.

## Requirements
- Python **3.12+** (tested on Python 3.15)
- Windows (primary target; also works on macOS/Linux)
- Personal Microsoft Entra public-client app registration (`Tasks.Read` delegated)
- Google Cloud project with **Google Tasks API** and **Tasks MCP API** enabled + **Desktop app** OAuth client JSON stored outside this repo

## Installation (Windows, PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

Run the synthetic test suite (no live accounts or credentials required):
```powershell
pytest
ruff check src tests
mypy src
```

## Quick Start

1. **Verify Microsoft read-only auth (`Tasks.Read` only):**
   ```powershell
   $env:MS_TODO_CLIENT_ID = "<your-entra-app-client-id>"
   migrate auth-check --provider microsoft --use-device-code
   ```
2. **Export Microsoft To Do (read-only) to a private directory outside the repo:**
   ```powershell
   migrate export --output "$env:LOCALAPPDATA\migrate_todo\backups" --include-completed --use-device-code
   ```
3. **Verify SHA-256 checksums & inspect offline:**
   ```powershell
   migrate inspect --input "$env:LOCALAPPDATA\migrate_todo\backups\backup_<timestamp>" --format markdown --output "$env:LOCALAPPDATA\migrate_todo\inventory.md"
   ```
4. **Verify Google Tasks auth:**
   ```powershell
   migrate auth-check --provider google-rest --google-client-config "$env:LOCALAPPDATA\migrate_todo\google_client.json"
   ```
5. **Generate an offline dry-run migration plan (zero writes):**
   ```powershell
   migrate plan `
     --input "$env:LOCALAPPDATA\migrate_todo\backups\backup_<timestamp>" `
     --output "$env:LOCALAPPDATA\migrate_todo\plans\plan_hybrid" `
     --backend hybrid `
     --include-completed `
     --append-metadata `
     --tag-completed-done-date `
     --fold-completed-checklists `
     --default-timezone "UTC"
   ```
6. **Pilot import → verify → full import → final verify:**  
   See the step-by-step guide in [docs/RUNBOOK.md](docs/RUNBOOK.md).

## Known Limitations
- **Attachment file contents** (`/$value`) are out of scope for v1. On personal Microsoft accounts, Graph `/attachments` may return `401`; those items are recorded in `manifest.json` and the `inspect` exception log for manual backup.
- **Completion-based recurrence** (*"repeat N days after completion"*) and **`relativeYearly`** patterns are not supported by Google Tasks MCP and are held as `skip_manual_action` (never silently downgraded).
- **Historical `completed` timestamps** are output-only in Google Tasks; use `--append-metadata` and `--tag-completed-done-date` to preserve original dates visibly and searchably.
- **"My Day" smart view** and **shared-list permissions** are not exposed / out of scope for v1.
- **Non-BMP characters (most emojis)** count as 2 characters toward Google's `1,024` title and `8,192` description limits (enforced via UTF-16 counting; oversized items are held as `skip_manual_action`).

## Security Notes
- Never commit OAuth client JSON files, `.env`, backups, plans, SQLite state, or generated reports (`.gitignore` blocks them by default).
- All automated tests use synthetic fixtures under `tests/fixtures/` only.
- Writes to Google Tasks require explicit `--confirm-write` plus an interactive `YES` confirmation prompt.

## License
[MIT](LICENSE)
