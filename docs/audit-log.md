# Audit Log — User & Auditor Guide

The Open-Motion app keeps an **audit log**: a machine-readable,
append-only record of significant system events. It exists primarily for
**auditors** who need to reconstruct what the system and its operators did,
and when. This guide explains how to open it, what it records, and how to
read or export it.

---

## Opening the audit log

1. Open **Settings** (gear icon).
2. Scroll to the **Audit Log** section and click **View Logs**.

> No password is needed, in any build. Opening the log is itself recorded
> (`audit_log_viewed`). The audit log is read-only from the UI — there is
> no way to edit or delete individual entries through the app.

The viewer lists entries **newest first**, with three columns:

| Column | Meaning |
|---|---|
| **Time** | Local timestamp the event was recorded (ISO-8601 with UTC offset, e.g. `2026-06-15T09:14:02-07:00`). |
| **Event** | The event type (see the table below). |
| **Details** | A compact JSON object with event-specific fields. |

Use **Refresh** to reload, and **Export CSV** to save the full log to a file
(see [Exporting](#exporting-to-csv)).

### Filtering the view

A filter bar above the table narrows what is shown (the underlying log is
never modified):

| Filter | Behavior |
|---|---|
| **Event type** | Dropdown of the event types actually present in the log; pick one, or "All events". |
| **Date range** | `From` / `To` fields, `YYYY-MM-DD` (local time). Both days are inclusive; either side may be left empty. A malformed date shows a red border and is ignored. |
| **Search** | Case-insensitive substring match across the event type and the `details` JSON (e.g. a scan label). |

Filters combine (AND) and apply to the on-screen view only — **Export CSV
always writes the complete log**, so the exported file remains the full
audit record regardless of active filters. **Clear** resets all filters.

---

## What gets recorded

Each entry is intentionally **minimal and structured** — a short event type
plus a small JSON `details` payload. The app records the following events:

| Event type | When it happens | Key details |
|---|---|---|
| `system_startup` | The app launches. | `app_version`, `sdk_version`, `data_dir` |
| `system_info` | At launch, right after startup. | `hostname`, `platform`, `system`, `arch`, `processor`, `python`, `ram_gb` |
| `system_shutdown` | The app closes cleanly. | `clean` |
| `device_connected` | The console or a sensor connects. | `device` (`console`/`left`/`right`), `reason` |
| `device_disconnected` | The console or a sensor disconnects. | `device`, `reason` |
| `device_stats` | When a device connects, once its IDs are readable. | `device`, `hardware_id`, `firmware_version` |
| `scan_started` | A scan begins. | `label`, `left_mask`, `right_mask` |
| `scan_ended` | A scan runs to its end, is stopped by the operator, or is aborted by a fault. | `label`, `session_label`, `duration_s`, `outcome` (`ok`/`stopped`/`aborted`), `data` (`ok`/`partial`/`empty`/`skipped`), `error_code` (e.g. `E-303`; null unless aborted), `reason` |
| `calibration_started` | A calibration begins. | `target` (`both`/`left`/`right`) |
| `calibration_ended` | A calibration finishes. | `target`, `outcome` (`passed`/`failed`/`canceled`/`timed_out`/`error`), `reason` |
| `calibration_override_accepted` | At the pre-write gate, the operator authorised overwriting the console calibration despite below-threshold scan means/contrast. | `target`, `cameras_below_threshold` |
| `calibration_override_declined` | The operator declined at the pre-write gate; the console kept its existing calibration and nothing was written. | `target`, `cameras_below_threshold` |
| `settings_changed` | A setting is changed and saved. | `changes` — only the keys that actually changed, each as `{ "old": …, "new": … }` |
| `engineering_mode_unlocked` | Engineering mode is unlocked with the engineering password (Research builds and the clinical service tool only). | — |
| `engineering_unlock_failed` | An engineering unlock is attempted with a wrong password. | — |
| `engineering_unlock_refused` | An engineering unlock is attempted in a build that has none (a clinical build). | `reason` |
| `engineering_action_refused` | Calibrate or Test is called without engineering mode. | `action` (`calibrate`/`test_scan`) |
| `scan_viewed` | A past scan is opened in the viewer. | `label` |
| `mcp_scan_data_read` | An AI assistant reads scan data through the MCP server (Research builds only). | `tool` (`list_scans`/`get_scan`/`get_scan_data`), `session_id` (not for `list_scans`) |
| `mcp_action` | An AI assistant uses a control tool of the MCP server (start or stop a scan, contact check, subject, notes, setting, export, show a scan). Written whether or not the app carried it out, in addition to the action's own events. | `tool`, `arguments` (scan notes as a character count only), `refused` (the reason, when the app refused), `failed` (when it failed unexpectedly) |
| `mcp_token_reset` | The MCP server's access token is replaced. | — |
| `scan_deleted` | One or more scans are deleted. | `session_ids`, `count` |
| `audit_log_viewed` | The audit log itself is opened. | `entry_count`, `source` (`mcp` when an AI assistant read it through the MCP server) |
| `audit_log_exported` | The audit log is exported to CSV. | `dest`, `row_count` |
| `debug_bundle_created` | The "Send Debug Logs" button is used. | `dest`, `file_count`, `log_count`, `bytes`, `window_hours` |

Notes for auditors:

- **The audit log audits itself.** Opening the viewer and exporting it are
  both recorded (`audit_log_viewed`, `audit_log_exported`), so access to the
  audit data leaves its own trail.
- **Scan terminations name their cause.** `scan_ended.outcome` is `ok` when the
  scan ran to its configured end, `stopped` when the operator ended it, and
  `aborted` when a fault ended it — then `error_code` carries the on-screen
  error code (`E-303` camera data lost, `E-304` device disconnected, `E-202`
  laser safety trip, `E-301` scan worker failed) and `reason` the same detail
  the app log records. `data` is the separate data verdict: `ok` (all saved),
  `partial` (final segment discarded), `empty` (nothing saved), `skipped`
  (nothing expected — laser off, or ended before the first interval closed).
  So an operator stop before any data is `stopped`/`skipped`, while a device
  unplugged at the same point is `aborted`/`skipped` with `E-304`.
- **System statistics** are split across two events: host/OS facts at launch
  (`system_info`) and per-device hardware/firmware IDs on connect
  (`device_stats`).
- **Settings changes record a diff**, not the full configuration — only the
  keys whose values changed, with their old and new values. A save that
  changes nothing produces no entry.
- Some payloads use a stable scan **label** (e.g. `ow3SW4HD`) and/or a
  **session label** (e.g. `20260610_163915_ow3SW4HD`) as the identifier,
  consistent with how scans are named elsewhere in the app and in the scan
  database.

---

## Where the data lives

Audit entries are stored in a table named **`logs`** inside the app's scan
database, `scans.db`, which lives in your configured **data directory** (the
same folder as your scan CSVs and the scan history). The table is
append-only; the app never updates or removes rows.

Schema:

| Column | Type | Description |
|---|---|---|
| `id` | INTEGER | Auto-incrementing primary key (also the insertion order). |
| `ts_epoch` | REAL | Event time as a Unix timestamp (seconds since 1970-01-01 UTC). |
| `ts_iso` | TEXT | Event time as a local ISO-8601 string with UTC offset (unambiguous across DST), e.g. `2026-06-15T09:14:02-07:00`. |
| `event_type` | TEXT | One of the event types in the table above. |
| `details` | TEXT | Compact JSON object, or `NULL` when the event has no payload. |

Because it's plain SQLite, auditors can also query the table directly with
any SQLite tool, for example:

```sql
SELECT ts_iso, event_type, details
FROM logs
ORDER BY id DESC
LIMIT 50;
```

---

## Sending debug logs to Openwater

Debug logs are **not part of the audit log** — the audit log is the
clinical record, while the debug bundle is engineering diagnostics for
support. The **Send Debug Logs** button sits in the top-right corner of
the **Settings → About** section (with the firmware information). It
packages the app's diagnostic logs for support, writing a zip to
`<dataDirectory>/data/debug-bundles/debug-bundle-<timestamp>.zip`
containing the app log files from the last 48 hours, `app_config.json`,
and a `system_info.txt` (app/SDK version + host details). The file
explorer opens with the zip selected, and a message shows the path —
**email that zip to support@openwater.health**. No data is sent
automatically, and the bundle contains no scan data or patient
information. The only trace in the audit log is the
`debug_bundle_created` event recording that a bundle was made.

## Exporting to CSV

In the audit-log viewer, click **Export CSV** and choose a destination. The
exported file is UTF-8 and ordered **oldest first** (stable for diffing and
archiving), with one header row and one row per event:

```
ts_iso,ts_epoch,event_type,details
2026-06-15T09:14:02-07:00,1750000442.12,system_startup,"{""app_version"":""1.2.3"",""data_dir"":""C:\\…"",""sdk_version"":""…""}"
2026-06-15T09:14:02-07:00,1750000442.13,system_info,"{""arch"":""AMD64"",""hostname"":""LAB-PC-01"",…}"
```

The `details` column holds the raw JSON for each event, quoted per standard
CSV rules. Every common spreadsheet and data tool can read this directly;
the JSON keys within `details` are sorted alphabetically so the format is
deterministic.

---

## Frequently asked

**Can entries be edited or removed?**
Not through the app. The log is append-only and the viewer is read-only.

**Does deleting a scan remove its audit entries?**
No. Deleting scans removes the scan data, but the `scan_deleted` event (and
all earlier `scan_started` / `scan_viewed` entries for that scan) remain in
the audit log.

**What if the data directory is unavailable at startup?**
Audit logging fails safe: if the database can't be opened, the app keeps
running normally and simply records nothing — a failed audit write never
interrupts a scan or crashes the app.

**Is patient/subject data stored in the log?**
The log records scan **labels** and masks, not histogram data or computed
BFI/BVI values. Treat labels according to your site's data-handling policy.
