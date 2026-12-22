# AI assistant access (MCP server)

Research builds include a small [Model Context Protocol](https://modelcontextprotocol.io)
(MCP) server. When it is on, an AI assistant on the same computer can read the
device status and the recorded scans. It is off by default, and clinical builds
don't contain it.

## Connect Claude Code

1. In the app, open **Settings → AI Assistant Access (MCP)** and turn on
   **MCP server**. The row shows the address, normally
   `http://127.0.0.1:8765/mcp`.
2. Click **Copy Claude Code command** and run it in a terminal.
3. In Claude Code, `/mcp` lists `open-motion`. Ask it something like "summarize
   my last scan".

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

It can't start or stop a scan, control the device, change a setting, or delete
anything.

## Privacy and access

- **What the assistant reads leaves this computer** if the assistant is a cloud
  service: scan labels, subject names, notes and values go to its provider.
  Leave the server off if that is not acceptable for your data.
- The server listens on this computer only (`127.0.0.1`), refuses web pages, and
  needs the access token that the copy buttons include. **Reset token**
  disconnects every assistant set up before.
- Each read of scan data is recorded in the audit log (`mcp_scan_data_read`).
