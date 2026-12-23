# Router Usage Monitor

Per-device internet usage monitor for the TP-Link TL-WR841N router, with a local web dashboard.

The router's own Statistics page resets on every reboot and keeps no history. This script reads it every 20 seconds, accumulates usage per device by day and by hour, and keeps the totals across router reboots.

Uses only the Python standard library.

## Setup

1. Install Python 3.
2. Copy `config.example.json` to `config.json` and put in your router's address, username and password.
3. In the router's admin page, open **System Tools → Statistics** and set Traffic Statistics to **Enable**.

## Usage

| Command | What it does |
|---|---|
| `python router_usage.py run --open` | Start monitoring and open the dashboard (or double-click `run.bat`) |
| `python router_usage.py serve` | Dashboard only, without monitoring |
| `python router_usage.py report` | Today's usage in the console |
| `python router_usage.py report --days 7` | Last 7 days |
| `python router_usage.py report --month` | This month |

The dashboard is at <http://localhost:8080>. Other devices on the same network can open it at `http://<this-computer's-IP>:8080`.

## Speed limit

The dashboard has a **Speed limit** box (1 to 5 Mbps, or no limit). Choosing a value logs in to the router and sets the total upload and download bandwidth in Bandwidth Control to that value. Close the router's admin page in the browser first, since it allows one admin at a time.

## How it works

- Newer WR841N firmware serves data through the `/cgi` API used by its web UI (`STAT_ENTRY` for traffic, `LAN_HOST_ENTRY` for device names). Older firmware with `*Rpm.htm` pages is used as a fallback.
- Each reading adds the difference from the previous one. When a counter drops (router reboot or reset), the new value is counted from zero.
- The first reading is only a baseline and isn't counted.
- The router allows one admin session at a time, so the script logs out after each reading. If the admin page is open in a browser, that reading is skipped.

## Limits

- Usage is only counted while the script is running. If the router reboots while the script is stopped, the usage between the last reading and the reboot is lost.
- Usage while the script was stopped is added to the day it starts again.

## Files

- `config.json`: router login (not committed)
- `usage.json`: collected data (not committed)
- `debug/trace.txt`: raw router responses, written when something fails
