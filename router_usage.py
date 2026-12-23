"""
Per-device internet usage monitor for TP-Link WR841N.

Reads the router's Statistics page every 20 seconds, accumulates usage per device
and saves it to usage.json, so totals survive router reboots.

Usage:
    python router_usage.py run              # start monitoring (keep it running)
    python router_usage.py report           # today's usage
    python router_usage.py report --days 7  # last 7 days
    python router_usage.py report --month   # this month

    python router_usage.py serve            # dashboard only, without monitoring

While "run" is going, the dashboard is at http://localhost:8080

Router login goes in config.json (copy config.example.json), or ROUTER_USER / ROUTER_PASS env vars.
Double-click run.bat to monitor, report.bat to see usage in the console.
"""

import argparse
import base64
import datetime as dt
import http.server
import json
import os
import re
import socket
import sys
import threading
import time
import webbrowser
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(HERE, "config.json")


def _load_config():
    # Router login lives in config.json (not committed); env vars override it
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            cfg = json.load(f)
    except FileNotFoundError:
        cfg = {}
    return (
        os.environ.get("ROUTER_IP") or cfg.get("router", "192.168.0.1"),
        os.environ.get("ROUTER_USER") or cfg.get("user", "admin"),
        os.environ.get("ROUTER_PASS") or cfg.get("password"),
    )


ROUTER, USER, PASSWORD = _load_config()
DATA_FILE = os.path.join(HERE, "usage.json")
DEBUG_DIR = os.path.join(HERE, "debug")

IP_RE = r'"(\d{1,3}(?:\.\d{1,3}){3})"'
MAC_RE = r'"([0-9A-Fa-f]{2}(?:[-:][0-9A-Fa-f]{2}){5})"'


class RouterBusy(Exception):
    """The router allows one admin at a time; someone has it open in a browser."""


class BadPassword(Exception):
    pass


class RouterHTTPError(Exception):
    pass


# /cgi action codes, from the router's js/lib.js
ACT_GET = 1  # get one object
ACT_SET = 2  # set one object
ACT_GL = 5   # get list
ACT_CGI = 8  # run a cgi command


# ---------------------------------------------------------------- router access

class Router:
    def __init__(self, host, user, password):
        self.base = f"http://{host}"
        auth = base64.b64encode(f"{user}:{password}".encode()).decode()
        self.cookie = f"Authorization=Basic {auth}"
        self.prefix = ""  # some firmware versions add a session token to the URL after login
        self.page_dir = "/"
        self.mode = "cgi"  # "cgi" for newer firmware, "pages" for older *Rpm.htm firmware
        self.trace = []   # (path, status, body) of recent requests, dumped to debug/ on failure

    def _get(self, path, referer=None, data=None):
        req = urllib.request.Request(
            self.base + path,
            data=data.encode() if data is not None else None,
            headers={
                "Cookie": self.cookie,
                "Referer": referer or (self.base + self.prefix + "/userRpm/Index.htm"),
                "User-Agent": "Mozilla/5.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                body = r.read().decode("utf-8", "replace")
                self.trace.append((path, r.status, body))
                return body
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            self.trace.append((path, e.code, body))
            raise RouterHTTPError(f"HTTP {e.code} on {path}") from None

    @staticmethod
    def _check_login_page(html):
        if "forbidAdminLogin=1" in html:
            raise RouterBusy()
        m = re.search(r"authTimes\s*=\s*(\d+)", html)
        if m and int(m.group(1)) > 0:
            raise BadPassword()

    def login(self):
        self.prefix = ""
        self.trace = []
        token_re = r"/([A-Z]{16})/userRpm/Index\.htm"
        # Firmware with session tokens: LoginRpm returns a redirect to /<TOKEN>/userRpm/Index.htm
        try:
            html = self._get("/userRpm/LoginRpm.htm?Save=Save", referer=self.base + "/")
            self._check_login_page(html)
            token = re.search(token_re, html)
            if token:
                self.prefix = "/" + token.group(1)
                return
        except RouterHTTPError:
            pass
        # Firmware without tokens: the cookie alone is enough
        html = self._get("/", referer=self.base + "/")
        self._check_login_page(html)
        token = re.search(token_re, html)
        if token:
            self.prefix = "/" + token.group(1)

    def dump_trace(self):
        os.makedirs(DEBUG_DIR, exist_ok=True)
        with open(os.path.join(DEBUG_DIR, "trace.txt"), "w", encoding="utf-8") as f:
            f.write(f"mode = {self.mode!r}, prefix = {self.prefix!r}, page_dir = {self.page_dir!r}\n\n")
            for path, status, body in self.trace:
                f.write(f"===== {status} {path} =====\n{body[:4000]}\n\n")

    def cgi(self, action, oid, attrs=None):
        """Call the /cgi API used by newer firmware (same request the web UI's $.act/$.exe sends).

        `attrs` are the values to write for ACT_SET.
        Returns a list of {attr: value} dicts, one per returned instance.
        """
        attrs = attrs or {}
        body = f"[{oid}#0,0,0,0,0,0#0,0,0,0,0,0]0,{len(attrs)}\r\n"
        body += "".join(f"{k}={v}\r\n" for k, v in attrs.items())
        text = self._get(f"/cgi?{action}", referer=self.base + "/", data=body)
        if "pcPassword" in text and "forbidAdminLogin" in text:
            self._check_login_page(text)
            raise BadPassword()
        items, cur = [], None
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("["):
                stack = line[1:line.index("]")]
                if stack == "error":
                    code = int(line[line.index("]") + 1:] or 0)
                    if code:
                        raise RouterHTTPError(f"router cgi error {code} for {oid}")
                    break
                cur = {}
                items.append(cur)
            elif cur is not None and "=" in line:
                k, v = line.split("=", 1)
                cur[k] = v
        return items

    def logout(self):
        # Log out after every read so the browser can still log in between reads
        try:
            if self.mode == "cgi":
                self.cgi(ACT_CGI, "/cgi/logout")
            else:
                self.page("LogoutRpm.htm")
        except Exception:
            pass

    def page(self, name):
        # Older firmware serves pages under /userRpm/, newer firmware at the root
        # (its main page loads "./MenuRpm.htm"). Try the last one that worked first.
        dirs = [self.page_dir] + [d for d in ("/", "/userRpm/") if d != self.page_dir]
        for d in dirs:
            try:
                html = self._get(self.prefix + d + name, referer=self.base + self.prefix + d)
            except RouterHTTPError as e:
                if "HTTP 404" in str(e):
                    continue
                raise
            self.page_dir = d
            if "pcPassword" in html and "forbidAdminLogin" in html:
                if "forbidAdminLogin=1" in html:
                    raise RouterBusy()
                raise BadPassword()
            return html
        if name != "MenuRpm.htm":
            # Save the menu in the trace so the real page names can be seen
            try:
                self.page("MenuRpm.htm")
            except Exception:
                pass
        raise RouterHTTPError(f"HTTP 404 on {name}")


# ---------------------------------------------------------------- page parsing

def _array_body(html, name):
    m = re.search(r"var\s+" + name + r"\s*=\s*new\s+Array\s*\((.*?)\)\s*;", html, re.S)
    return m.group(1) if m else ""


def parse_stats(html):
    """Return {MAC: {"ip": ..., "bytes": ...}} from SystemStatisticRpm.htm.

    Field order varies between firmware versions, so instead of fixed indexes we
    find each IP followed by a MAC; the next two numbers are Total Packets and
    Total Bytes.
    """
    body = _array_body(html, "statList") or html
    tokens = re.findall(r'"[^"]*"|-?\d+', body)
    out = {}
    for i in range(len(tokens) - 1):
        ip = re.fullmatch(IP_RE, tokens[i])
        mac = re.fullmatch(MAC_RE, tokens[i + 1])
        if not (ip and mac):
            continue
        nums = []
        for t in tokens[i + 2:]:
            if t.startswith('"'):
                break
            nums.append(int(t))
            if len(nums) == 2:
                break
        if len(nums) < 2:
            continue
        key = mac.group(1).upper().replace("-", ":")
        out[key] = {"ip": ip.group(1), "bytes": nums[1]}
    return out


def parse_dhcp_names(html):
    """Return {MAC: device name} from AssignedIpAddrListRpm.htm."""
    body = _array_body(html, "DHCPDynList") or html
    names = {}
    for m in re.finditer(r'"([^"]*)"\s*,\s*' + MAC_RE + r"\s*,\s*" + IP_RE, body):
        names[m.group(2).upper().replace("-", ":")] = m.group(1)
    return names


def _find_key(entry, *words):
    """First attribute whose lower-cased name contains all of `words`."""
    for k in entry:
        if all(w in k.lower() for w in words):
            return k
    return None


def _to_ip(value):
    # The cgi API returns IPs either dotted or as a 32-bit number (3232235625 = 192.168.0.105)
    if value.isdigit():
        n = int(value)
        return ".".join(str((n >> s) & 255) for s in (24, 16, 8, 0))
    return value


def _norm_mac(value):
    return value.upper().replace("-", ":")


def stats_from_cgi(entries):
    """Return {MAC: {"ip": ..., "bytes": ...}} from STAT_ENTRY instances."""
    out = {}
    for e in entries:
        mac_k = _find_key(e, "mac")
        ip_k = _find_key(e, "ip")
        bytes_k = _find_key(e, "total", "byte")
        if not (mac_k and ip_k and bytes_k):
            continue
        try:
            out[_norm_mac(e[mac_k])] = {"ip": _to_ip(e[ip_k]), "bytes": int(e[bytes_k])}
        except ValueError:
            continue
    return out


def names_from_cgi(entries):
    """Return {MAC: host name} from LAN_HOST_ENTRY instances."""
    names = {}
    for e in entries:
        mac_k = _find_key(e, "mac")
        name_k = _find_key(e, "name")
        if mac_k and name_k and e[name_k]:
            names[_norm_mac(e[mac_k])] = e[name_k]
    return names


def read_router(router):
    router.login()
    try:
        if router.mode == "cgi":
            try:
                stats = stats_from_cgi(router.cgi(ACT_GL, "STAT_ENTRY"))
                try:
                    names = names_from_cgi(router.cgi(ACT_GL, "LAN_HOST_ENTRY"))
                except Exception:
                    names = {}
                return stats, names
            except RouterHTTPError as e:
                if "HTTP 404" not in str(e):
                    raise
                router.mode = "pages"  # older firmware without /cgi
        stats = {}
        for page_no in range(1, 11):
            try:
                html = router.page(
                    f"SystemStatisticRpm.htm?Num_per_page=100&Goto_page={page_no}"
                )
            except RouterHTTPError:
                if page_no > 1:
                    break
                # Firmware that rejects the paging parameters
                html = router.page("SystemStatisticRpm.htm")
            if page_no == 1 and os.environ.get("ROUTER_DEBUG"):
                _dump("stats.html", html)
            got = parse_stats(html)
            new = {k: v for k, v in got.items() if k not in stats}
            if not new:
                break
            stats.update(new)
        try:
            names = parse_dhcp_names(router.page("AssignedIpAddrListRpm.htm"))
        except Exception:
            names = {}
        return stats, names
    finally:
        router.logout()


# ---------------------------------------------------------------- bandwidth limit

ROUTER_LOCK = threading.Lock()  # the router allows one admin session at a time
BW_OIDS = ["TC", "QOS_CFG", "QOS", "QOS_GLOBAL_CFG", "QOS_BW_CFG", "BW_CTRL_CFG", "BANDWIDTH_CTRL_CFG"]


def _bw_keys(entry):
    """Return the (upload, download, enable) attribute names of a bandwidth settings object."""
    up = down = enable = None
    for k in entry:
        low = k.lower()
        if "min" in low or "max" in low:
            continue  # per-rule limits, not the total bandwidth
        if enable is None and "enable" in low:
            enable = k
        elif any(w in low for w in ("band", "bw", "rate", "width")):
            if up is None and ("up" in low or "egress" in low):
                up = k
            elif down is None and ("down" in low or "dn" in low or "ingress" in low):
                down = k
    return up, down, enable


def _bw_oids(router):
    # The router lists its object names in /js/oid_str.js; try the bandwidth ones from it too
    names = list(BW_OIDS)
    try:
        js = router._get("/js/oid_str.js", referer=router.base + "/")
        for n in re.findall(r"\b[A-Z0-9_]*(?:QOS|BW_|BANDWIDTH)[A-Z0-9_]*\b", js):
            if n not in names:
                names.append(n)
    except Exception:
        pass
    return names


def _set_bw_cgi(router, kbps):
    for oid in _bw_oids(router):
        try:
            items = router.cgi(ACT_GET, oid)
        except RouterHTTPError as e:
            if "HTTP 404" in str(e):
                raise
            continue  # the router doesn't have this object
        if not items:
            continue
        up, down, enable = _bw_keys(items[0])
        if not (up and down):
            continue
        attrs = {}
        if enable:
            attrs[enable] = "0" if kbps is None else "1"
        if kbps is not None:
            attrs[up] = attrs[down] = str(kbps)
        router.cgi(ACT_SET, oid, attrs)
        after = router.cgi(ACT_GET, oid)
        if kbps is not None and (not after or after[0].get(up) != str(kbps) or after[0].get(down) != str(kbps)):
            raise RouterHTTPError(f"router did not keep the new bandwidth in {oid}")
        return
    raise RouterHTTPError("bandwidth settings not found on this firmware")


def _set_bw_pages(router, kbps):
    # Older firmware: the Bandwidth Control page saves through its URL
    value = kbps or 102400
    router.page(f"QoSCfgRpm.htm?QoSCtrl={0 if kbps is None else 1}&userWanType=1"
                f"&up_bandWidth={value}&down_bandWidth={value}&Save=Save")


def set_bandwidth(kbps):
    """Set the router's total upload and download bandwidth to `kbps`, or turn the limit off with None."""
    router = Router(ROUTER, USER, PASSWORD)
    with ROUTER_LOCK:
        router.login()
        try:
            try:
                if router.mode == "cgi":
                    try:
                        return _set_bw_cgi(router, kbps)
                    except RouterHTTPError as e:
                        if "HTTP 404" not in str(e):
                            raise
                        router.mode = "pages"
                return _set_bw_pages(router, kbps)
            except RouterHTTPError:
                router.dump_trace()
                raise
        finally:
            router.logout()


def _dump(name, html):
    os.makedirs(DEBUG_DIR, exist_ok=True)
    with open(os.path.join(DEBUG_DIR, name), "w", encoding="utf-8") as f:
        f.write(html)


# ---------------------------------------------------------------- storage and accounting

def load():
    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"last": {}, "days": {}, "devices": {}}


def save(state):
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, DATA_FILE)


HOURS_KEPT = 8 * 24  # hourly buckets are kept for 8 days; daily totals are kept forever


def record(state, stats, names, now):
    """Add the usage since the previous reading to today's and this hour's totals."""
    first_run = not state["last"]
    day = state["days"].setdefault(str(now.date()), {})
    hours = state.setdefault("hours", {})
    hour = hours.setdefault(now.strftime("%Y-%m-%dT%H"), {})
    prev_ts = state.get("live", {}).get("ts")
    live = {}
    for mac, s in stats.items():
        cur = s["bytes"]
        prev = state["last"].get(mac)
        if prev is None:
            # First run: current counters are the baseline, not counted.
            # A device that shows up later just started counting, so count it all.
            delta = 0 if first_run else cur
        elif cur >= prev:
            delta = cur - prev
        else:
            # Counter went back down (router reboot or "reset" clicked)
            delta = cur
        state["last"][mac] = cur
        if delta:
            day[mac] = day.get(mac, 0) + delta
            hour[mac] = hour.get(mac, 0) + delta
            live[mac] = delta
        dev = state["devices"].setdefault(mac, {})
        dev["ip"] = s["ip"]
        if names.get(mac):
            dev["name"] = names[mac]
        if delta:
            dev["seen"] = now.isoformat(timespec="seconds")

    # Current speed = bytes since the previous reading / seconds between readings.
    # Skipped after a long gap (laptop was off), where it would be meaningless.
    ts = now.timestamp()
    gap = ts - prev_ts if prev_ts else 0
    state["live"] = {
        "ts": ts,
        "bps": {m: round(b / gap) for m, b in live.items()} if 0 < gap < 600 else {},
    }
    for k in sorted(hours)[:-HOURS_KEPT]:
        del hours[k]


# ---------------------------------------------------------------- merging

# Devices that get a new random MAC on every restart. All MACs the router reports
# under one of these names are shown as a single device. Case doesn't matter.
# Only the displayed totals are merged; usage.json keeps every MAC separately.
MERGE_NAMES = {"KolakTek"}


def merge_group(devices, mac):
    """Return every MAC shown together with this one (itself included)."""
    wanted = {n.strip().casefold() for n in MERGE_NAMES}
    name = (devices.get(mac, {}).get("name") or "").strip().casefold()
    if name not in wanted:
        return [mac]
    return [m for m, d in devices.items() if (d.get("name") or "").strip().casefold() == name]


def merged(state):
    """Return a copy of the state for display, with MERGE_NAMES devices combined."""
    devices = state.get("devices", {})
    target, out_devices = {}, {}
    for mac in devices:
        if mac in target:
            continue
        group = merge_group(devices, mac)
        # The most recently active MAC stands for the whole group
        main = max(group, key=lambda m: devices[m].get("seen", ""))
        dev = dict(devices[main])
        label = dev.get("label") or next((devices[m]["label"] for m in group if devices[m].get("label")), None)
        if label:
            dev["label"] = label
        out_devices[main] = dev
        for m in group:
            target[m] = main

    def combine(values):
        out = {}
        for m, v in values.items():
            key = target.get(m, m)
            out[key] = out.get(key, 0) + v
        return out

    live = dict(state.get("live", {}))
    live["bps"] = combine(live.get("bps", {}))
    return {
        **state,
        "devices": out_devices,
        "days": {k: combine(v) for k, v in state.get("days", {}).items()},
        "hours": {k: combine(v) for k, v in state.get("hours", {}).items()},
        "live": live,
    }


# ---------------------------------------------------------------- output

def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.2f} TB"


def report(days=1, month=False):
    state = merged(load())
    today = dt.date.today()
    if month:
        keys = [d for d in state["days"] if d.startswith(today.strftime("%Y-%m"))]
        title = f"Usage for {today:%Y-%m}"
    else:
        keys = [str(today - dt.timedelta(days=i)) for i in range(days)]
        title = "Usage today" if days == 1 else f"Usage in the last {days} days"

    totals = {}
    for d in keys:
        for mac, b in state["days"].get(d, {}).items():
            totals[mac] = totals.get(mac, 0) + b

    print(f"\n{title}\n")
    if not totals:
        print("No data yet. Start monitoring with: python router_usage.py run")
        return
    print(f"{'Device':<24}{'IP':<17}{'MAC':<19}{'Usage':>12}")
    print("-" * 72)
    for mac, b in sorted(totals.items(), key=lambda x: -x[1]):
        dev = state["devices"].get(mac, {})
        print(f"{(dev.get('label') or dev.get('name') or '?')[:23]:<24}{dev.get('ip', ''):<17}{mac:<19}{human(b):>12}")
    print("-" * 72)
    print(f"{'Total':<60}{human(sum(totals.values())):>12}\n")


# ---------------------------------------------------------------- web dashboard

DASHBOARD_FILE = os.path.join(HERE, "dashboard.html")
STATE_LOCK = threading.Lock()


class DashboardHandler(http.server.BaseHTTPRequestHandler):
    interval = 60

    def _send(self, code, body, ctype):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            with open(DASHBOARD_FILE, encoding="utf-8") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif path == "/api/data":
            with STATE_LOCK:
                state = merged(load())
            payload = {
                "devices": state.get("devices", {}),
                "days": state.get("days", {}),
                "hours": state.get("hours", {}),
                "live": state.get("live", {}),
                "bandwidth": state.get("bandwidth"),
                "interval": self.interval,
                "now": dt.datetime.now().isoformat(timespec="seconds"),
            }
            self._send(200, json.dumps(payload, ensure_ascii=False), "application/json")
        else:
            self._send(404, "not found", "text/plain")

    def do_POST(self):
        if self.path == "/api/bandwidth":
            return self._bandwidth()
        # Rename a device: {"mac": "...", "label": "..."}; an empty label restores the router's name
        if self.path != "/api/label":
            return self._send(404, "not found", "text/plain")
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(min(length, 10_000)))
            mac, label = _norm_mac(str(body["mac"])), str(body.get("label", "")).strip()[:40]
        except (ValueError, KeyError, TypeError):
            return self._send(400, "bad request", "text/plain")
        with STATE_LOCK:
            state = load()
            if mac not in state["devices"]:
                return self._send(404, "unknown device", "text/plain")
            for m in merge_group(state["devices"], mac):
                if label:
                    state["devices"][m]["label"] = label
                else:
                    state["devices"][m].pop("label", None)
            save(state)
        self._send(200, "{}", "application/json")

    def _bandwidth(self):
        # Set the total speed: {"mbps": 1..5}, or 0 to turn the limit off
        try:
            length = int(self.headers.get("Content-Length", 0))
            mbps = int(json.loads(self.rfile.read(min(length, 1000)))["mbps"])
            if not 0 <= mbps <= 100:
                raise ValueError
        except (ValueError, KeyError, TypeError):
            return self._send(400, json.dumps({"error": "قيمة غير صحيحة"}), "application/json")
        if not PASSWORD:
            return self._send(500, json.dumps({"error": "لا توجد كلمة سر للراوتر في config.json"}, ensure_ascii=False), "application/json")
        try:
            set_bandwidth(mbps * 1024 if mbps else None)
        except RouterBusy:
            msg = "صفحة الراوتر مفتوحة في متصفح. اعمل Logout منها وجرّب مرة ثانية."
            return self._send(409, json.dumps({"error": msg}, ensure_ascii=False), "application/json")
        except BadPassword:
            msg = "كلمة سر الراوتر في config.json غلط."
            return self._send(401, json.dumps({"error": msg}, ensure_ascii=False), "application/json")
        except (RouterHTTPError, urllib.error.URLError, OSError) as e:
            print(f"Bandwidth change failed: {e}. Saved details to debug/trace.txt")
            msg = "ما زبط تغيير السرعة. التفاصيل في debug/trace.txt"
            return self._send(502, json.dumps({"error": msg}, ensure_ascii=False), "application/json")
        with STATE_LOCK:
            state = load()
            state["bandwidth"] = mbps
            save(state)
        print(f"Bandwidth limit set to {f'{mbps} Mbps' if mbps else 'off'}")
        self._send(200, "{}", "application/json")

    def log_message(self, *args):
        pass  # keep the console for monitoring messages


def _lan_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((ROUTER, 80))
            return s.getsockname()[0]
    except OSError:
        return None


def start_dashboard(port, interval):
    DashboardHandler.interval = interval
    try:
        server = http.server.ThreadingHTTPServer(("0.0.0.0", port), DashboardHandler)
    except OSError as e:
        print(f"Dashboard not started (port {port}: {e}). Try --port 8081")
        return None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Dashboard: http://localhost:{port}")
    ip = _lan_ip()
    if ip:
        print(f"From a phone on the same Wi-Fi: http://{ip}:{port}")
    return server


def serve(port):
    """Dashboard only, without reading the router."""
    if start_dashboard(port, 60):
        print("Press Ctrl+C to stop.")
        while True:
            time.sleep(3600)


# ---------------------------------------------------------------- main loop

def run(interval, port, open_browser=False):
    if not PASSWORD:
        print("No router password. Copy config.example.json to config.json and fill it in.")
        sys.exit(1)
    router = Router(ROUTER, USER, PASSWORD)
    if start_dashboard(port, interval) and open_browser:
        webbrowser.open(f"http://localhost:{port}")
    print(f"Monitoring every {interval} seconds. Press Ctrl+C to stop.\n")
    while True:
        now = dt.datetime.now()
        try:
            with ROUTER_LOCK:
                stats, names = read_router(router)
            if not stats:
                router.dump_trace()
                print(f"[{now:%H:%M}] No devices found on the Statistics page. "
                      f"Make sure Traffic Statistics is enabled. Saved details to debug/trace.txt")
            else:
                with STATE_LOCK:
                    state = load()
                    record(state, stats, names, now)
                    save(state)
                today_total = sum(state["days"].get(str(now.date()), {}).values())
                print(f"[{now:%H:%M}] {len(stats)} devices | used today: {human(today_total)}")
        except BadPassword:
            print("Wrong username or password. Note: the router locks login after 10 failed attempts.")
            sys.exit(1)
        except RouterBusy:
            print(f"[{now:%H:%M}] Router page is open in a browser (one admin at a time). "
                  f"Click Logout there; retrying next cycle.")
        except RouterHTTPError as e:
            router.dump_trace()
            print(f"[{now:%H:%M}] {e}. Saved details to debug/trace.txt")
            # A /cgi 404 while the router is booting must not lock us into the old-firmware pages
            router.mode = "cgi"
        except (urllib.error.URLError, OSError) as e:
            print(f"[{now:%H:%M}] Cannot reach the router: {e}")
        time.sleep(interval)


def main():
    p = argparse.ArgumentParser(description="Per-device internet usage monitor")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="start monitoring")
    r.add_argument("--interval", type=int, default=20, help="seconds between reads")
    r.add_argument("--port", type=int, default=8080, help="dashboard port")
    r.add_argument("--open", action="store_true", help="open the dashboard in the browser")
    srv = sub.add_parser("serve", help="dashboard only, without reading the router")
    srv.add_argument("--port", type=int, default=8080)
    rep = sub.add_parser("report", help="show usage")
    rep.add_argument("--days", type=int, default=1)
    rep.add_argument("--month", action="store_true")
    a = p.parse_args()
    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        if a.cmd == "run":
            run(a.interval, a.port, a.open)
        elif a.cmd == "serve":
            serve(a.port)
        else:
            report(a.days, a.month)
    except KeyboardInterrupt:
        print("\nMonitoring stopped.")


if __name__ == "__main__":
    main()
