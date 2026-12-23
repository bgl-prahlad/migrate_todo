# Windows Migration Runbook (Pilot → Verify → Full)

All commands run locally on Windows PowerShell from your cloned `migrate_todo` repository directory.
All personal backups, plans, SQLite state, and reports stay **outside** the repository in `%LOCALAPPDATA%\migrate_todo\`.

---

## Prerequisites (completed)
- Immutable Microsoft To Do backup verified under `%LOCALAPPDATA%\migrate_todo\backups\backup_<timestamp>` (keep this untouched as your permanent rollback archive).
- Active attachment files saved manually from Microsoft To Do.
- Google Cloud project with **both** **Google Tasks API** and **Tasks MCP API** enabled, Desktop OAuth client JSON saved at `%LOCALAPPDATA%\migrate_todo\google_client.json`.
- Milestone C synthetic probe verified on Google Tasks Web & Android.

---

## 1. Build the offline dry-run migration plan (hybrid MCP + REST)

Includes completed task history with **`[MS To Do metadata]`** in notes and **`[done YYYY-MM-DD]`** tags on completed task titles, native MCP recurrence rules, timed reminders, IANA `timeZone`, `starred` importance, and REST native subtasks on non-recurring tasks:

```powershell
.\.venv\Scripts\migrate.exe plan `
  --input "$env:LOCALAPPDATA\migrate_todo\backups\backup_<timestamp>" `
  --output "$env:LOCALAPPDATA\migrate_todo\plans\plan_hybrid_v1" `
  --backend hybrid `
  --include-completed `
  --append-metadata `
  --tag-completed-done-date `
  --fold-completed-checklists `
  --default-timezone "Asia/Kolkata"
```

*(Replace `Asia/Kolkata` with your local IANA timezone, e.g. `America/New_York`, `Europe/London`, or `UTC`.)*

Open `%LOCALAPPDATA%\migrate_todo\plans\plan_hybrid_v1\plan.md` and check:
- Lists to create vs excluded (`Flagged Emails` excluded by default).
- Counts for `REST`, `MCP`, `Active recurring (native MCP)`, `Subtasks (REST)`, `Subtasks folded into notes`, and `Tasks held manual`.
- Zero tasks silently dropped or truncated.

---

## 2. Pilot import (one small list first)

Pick one small list ID from `plan.md` or `list_directory_map.csv`:

```powershell
$pilotId = "<source-list-id>"
.\.venv\Scripts\migrate.exe import `
  --plan "$env:LOCALAPPDATA\migrate_todo\plans\plan_hybrid_v1\plan.json" `
  --state "$env:LOCALAPPDATA\migrate_todo\state.sqlite" `
  --lists $pilotId `
  --google-client-config "$env:LOCALAPPDATA\migrate_todo\google_client.json" `
  --confirm-write
```

Review the write summary and type `YES` to proceed.
*(The first time MCP writes run, your browser may ask to authorize Google Tasks once for the isolated `google_tasks_mcp_write` token cache.)*

---

## 3. Reconcile & verify the pilot

```powershell
.\.venv\Scripts\migrate.exe verify `
  --plan "$env:LOCALAPPDATA\migrate_todo\plans\plan_hybrid_v1\plan.json" `
  --state "$env:LOCALAPPDATA\migrate_todo\state.sqlite" `
  --lists $pilotId `
  --google-client-config "$env:LOCALAPPDATA\migrate_todo\google_client.json" `
  --output "$env:LOCALAPPDATA\migrate_todo\verify_pilot.md"
```

Check:
- `verify_pilot.md`: `Missing or unmapped: 0`, `Field mismatches: 0`, `Ambiguous items in SQLite state: 0`.
- Open Google Tasks **Web** and **Android** and spot-check a recurring task, a timed reminder, a non-recurring task with subtasks, and an expanded **Completed** task (`[done YYYY-MM-DD]` + metadata).

---

## 4. Full migration (all remaining lists)

Because SQLite tracks every confirmed `source_id -> dest_id`, re-running `import` without `--lists` **skips the already-imported pilot list automatically** (zero duplicates):

```powershell
.\.venv\Scripts\migrate.exe import `
  --plan "$env:LOCALAPPDATA\migrate_todo\plans\plan_hybrid_v1\plan.json" `
  --state "$env:LOCALAPPDATA\migrate_todo\state.sqlite" `
  --google-client-config "$env:LOCALAPPDATA\migrate_todo\google_client.json" `
  --confirm-write
```

If interrupted (network hiccup or Ctrl+C), resume safely:
```powershell
.\.venv\Scripts\migrate.exe resume `
  --plan "$env:LOCALAPPDATA\migrate_todo\plans\plan_hybrid_v1\plan.json" `
  --state "$env:LOCALAPPDATA\migrate_todo\state.sqlite" `
  --google-client-config "$env:LOCALAPPDATA\migrate_todo\google_client.json" `
  --confirm-write
```

*(Any ambiguous create timeout/5xx halts without blind retry so duplicates are never created.)*

---

## 5. Final full verification & manual-action checklist

```powershell
.\.venv\Scripts\migrate.exe verify `
  --plan "$env:LOCALAPPDATA\migrate_todo\plans\plan_hybrid_v1\plan.json" `
  --state "$env:LOCALAPPDATA\migrate_todo\state.sqlite" `
  --google-client-config "$env:LOCALAPPDATA\migrate_todo\google_client.json" `
  --output "$env:LOCALAPPDATA\migrate_todo\verify_full.md"
```

Review `plan.md` → **Held for Manual Action** for any `relativeYearly` rules, unknown future recurrence rules, or oversized titles/notes (`> 1,024` / `> 8,192` UTF-16 units).
Keep your original Microsoft To Do account and `backup_<timestamp>` intact until you're fully comfortable with Google Tasks on Android and Web.
