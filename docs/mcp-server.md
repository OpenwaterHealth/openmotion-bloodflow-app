# AI assistant access (MCP server)

Research builds include a small [Model Context Protocol](https://modelcontextprotocol.io)
(MCP) server. When it is on, an AI assistant on the same computer can operate
the app in conversation: check the devices, start and stop scans, and look at
the data. It is off by default, and clinical builds don't contain it.

## Connect Claude Code

1. In the app, open **Settings → AI Assistant Access (MCP)** and turn on
   **MCP server**. The row shows the address, normally
   `http://127.0.0.1:8765/mcp`.
2. Click **Copy Claude Code command** and run it in a terminal.
3. In Claude Code, `/mcp` lists `open-motion`. Ask it something like "run a
   contact check, then record 60 seconds and tell me how the left side looks".

**Copy JSON** copies the same connection for other clients that read an
`mcpServers` configuration and support HTTP servers with headers. The app has
to be running. The switch and the token are remembered between launches.

## What it can read

| Tool | Answers |
|---|---|
| `get_status` | App version, connected devices with firmware and serial numbers, whether a scan is running |
| `get_live_readings` | Latest and recent-average values per camera of the running scan |
| `list_scans` | Recorded scans: label, subject, start time, duration, cameras, notes |
| `get_scan` | One scan's details and per-camera statistics and quality counts |
| `get_scan_data` | One scan's values over time, averaged down to a number of points per camera |
| `read_app_log` | The end of this launch's app log (engineering mode only) |
| `read_audit_log` | The newest audit log entries, with search |
| `get_settings` | The settings `change_setting` can write, with their values |

`get_status` also shows the subject, the cameras and duration of the next scan,
and the warnings and errors the app showed recently.

## What it can do

| Tool | Does |
|---|---|
| `start_scan` | Presses Start, optionally with a duration, cameras and subject. **The laser switches on.** |
| `stop_scan` | Presses Stop. The recording is kept. |
| `run_contact_check` | Presses Check and returns which cameras have a problem. The laser is on for about a second. |
| `set_subject` | Sets the subject label for the next scan |
| `set_scan_notes` | Adds to or replaces the scan notes |
| `change_setting` | Changes one saved setting: plot display, movement shading, data output |
| `export_scan` | Writes a scan's CSV and notes into the data folder |
| `show_scan` | Opens a recorded scan in the plot viewer, or returns to the live view |

Start, Stop and Check go through the same buttons as a click, so the same
checks apply (devices connected, free disk space, the warm-up, laser safety),
and the app shows a notice when an assistant starts a scan. Turn **Allow
control** off in the same Settings card to leave only the reading tools.

**The assistant can start the laser while nobody is at the screen.** Only
connect one when the person at the headset expects that.

It can't:

- delete a scan, or change or delete anything in the audit log;
- update firmware or the app, calibrate, or reset a device;
- turn on engineering mode, or change a setting that needs it while it is off;
- turn this server or its control switch on or off, or reset its token.

## Privacy and access

- **What the assistant reads leaves this computer** if the assistant is a cloud
  service: scan labels, subject names, notes and values go to its provider.
  Leave the server off if that is not acceptable for your data.
- The server listens on this computer only (`127.0.0.1`), refuses web pages, and
  needs the access token that the copy buttons include. **Reset token**
  disconnects every assistant set up before.
- Everything it does is in the audit log. Each control tool call is recorded
  as `mcp_action`, with what was asked and whether the app refused it, next to
  the entries the action itself always writes (`scan_started`,
  `settings_changed`, ...). Each read of scan data is recorded as
  `mcp_scan_data_read`.
