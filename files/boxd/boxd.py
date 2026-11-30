#!/usr/bin/env python3
"""boxd: tiny local service behind the EmergencyBox landing page.

GET  /api/stats     live system stats (5-second averages), JSON
POST /api/shutdown  safe poweroff   (both need the X-Box-Action: 1 header the landing page sends)
POST /api/reboot    reboot
GET  /api/clients   devices on the hotspot (name, type, IP, MAC, signal, data)
GET  /api/parts     which parts of the box are installed, and how much content each has
GET  /api/doctor    the latest box-doctor result (self-check, every 15 minutes)
GET  /api/power     power source (wall or PiSugar battery), battery shutdown countdown, Pi power flags
GET  /api/network   connections (Ethernet, Wi-Fi, VPN) and their traffic: ?range=30s|5m|24h|1w
GET  /api/guard     the guard dog: restarts it made or found, and its log

Python standard library only. Listens on 127.0.0.1; nginx proxies /api/ to it.
"""
import ctypes, fcntl, glob, hashlib, json, os, re, shlex, shutil, signal, subprocess, sys, threading, time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

HOST, PORT = "127.0.0.1", int(os.environ.get("BOXD_PORT", "8181"))
WINDOW = 5                      # seconds averaged
DISKS = [p for p in os.environ.get("BOXD_DISKS", "/").split(":") if p]
HOTSPOT_IF = os.environ.get("BOXD_HOTSPOT_IF", "wlan0")
CONTENT = os.environ.get("BOXD_CONTENT", "/srv/box/content")
MAPS = os.environ.get("BOXD_MAPS", "/opt/fieldmap-server/data")   # fieldmap-server keeps its own data
PARTS_DIR = "/etc/emergencybox/parts"          # each module drops a file named after its part
DOCTOR_FILE = "/run/emergencybox/doctor.json"  # written by box-doctor
STATE_DIR = os.environ.get("BOXD_STATE", "/var/lib/boxd")
NET_HISTORY = os.path.join(STATE_DIR, "net-history.json")
TEMP_WARN, TEMP_HOT = 65.0, 80.0  # Pi 4 firmware starts throttling at 80 C

samples = deque(maxlen=WINDOW + 1)   # one per second
lock = threading.Lock()
slow = {"clients": None, "throttled": None, "t": 0}


def read(path, default=""):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return default


def cpu_times():
    f = read("/proc/stat").split("\n", 1)[0].split()[1:]
    v = [int(x) for x in f]
    idle = v[3] + (v[4] if len(v) > 4 else 0)
    return sum(v), idle


def net_counters():
    """interface -> (rx bytes, tx bytes)"""
    ifs = {}
    for r in read("/proc/net/dev").splitlines()[2:]:
        name, data = r.split(":", 1)
        d = data.split()
        ifs[name.strip()] = (int(d[0]), int(d[8]))
    return ifs


def net_bytes(ifs):
    rx = tx = 0
    if HOTSPOT_IF in ifs:
        return ifs[HOTSPOT_IF]
    for name, (r, t) in ifs.items():
        if name != "lo" and not name.startswith(("veth", "docker")):
            rx += r; tx += t
    return rx, tx


def mem():
    m = {}
    for line in read("/proc/meminfo").splitlines():
        k, v = line.split(":", 1)
        m[k] = int(v.split()[0]) * 1024
    total = m.get("MemTotal", 0)
    return total, total - m.get("MemAvailable", 0)


def temp_c():
    t = read("/sys/class/thermal/thermal_zone0/temp").strip()
    return int(t) / 1000 if t else None


def sample():
    total, idle = cpu_times()
    ifs = net_counters()
    mt, mu = mem()
    return {"t": time.monotonic(), "cpu": (total, idle), "net": net_bytes(ifs), "ifs": ifs, "mem": mu, "memt": mt, "temp": temp_c()}


def ap_interfaces():
    try:
        out = subprocess.run(["iw", "dev"], capture_output=True, text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    ifs, cur = [], None
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("Interface "):
            cur = line.split()[1]
        elif line == "type AP" and cur:
            ifs.append(cur)
    return ifs


def count_clients():
    ifs = ap_interfaces()
    if ifs:
        n = 0
        for i in ifs:
            try:
                out = subprocess.run(["iw", "dev", i, "station", "dump"], capture_output=True, text=True, timeout=3).stdout
                n += out.count("Station ")
            except (OSError, subprocess.SubprocessError):
                pass
        return n
    # fallback: reachable neighbours on the hotspot bridge
    n = 0
    for line in read("/proc/net/arp").splitlines()[1:]:
        p = line.split()
        if len(p) >= 6 and p[5] == HOTSPOT_IF and p[2] != "0x0":
            n += 1
    return n


def uplink():
    """(interface, its kind label) of the default route: the way out to the internet. None = offline."""
    for line in run(["ip", "-4", "route", "show", "default"]).splitlines():
        m = re.search(r"\bdev (\S+)", line)
        if m:
            kind, label = iface_kind(m.group(1))
            return {"if": m.group(1), "label": label or m.group(1)}
    return None


def throttled():
    """Pi firmware flags: under-voltage / throttling now, or since boot."""
    try:
        out = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=3).stdout
        v = int(out.strip().split("=")[1], 16)
    except (OSError, subprocess.SubprocessError, IndexError, ValueError):
        return None
    return {"undervolt_now": bool(v & 0x1), "throttled_now": bool(v & 0x4),
            "undervolt_since_boot": bool(v & 0x10000), "throttled_since_boot": bool(v & 0x40000)}


def sampler():
    saved = time.monotonic()
    n = 0
    while True:
        n += 1
        if n % 2 == 0:
            power.tick()
        s = sample()
        with lock:
            prev = samples[-1] if samples else None
            samples.append(s)
        if prev:
            net_record(prev, s)
        now = time.monotonic()
        if now - slow["t"] >= 5:
            slow.update(clients=count_clients(), throttled=throttled(), uplink=uplink(), t=now)
        if now - saved >= 300:          # the 24-hour and week history survive a restart
            net_save(); saved = now
        time.sleep(1)


def stats():
    with lock:
        ss = list(samples)
    if len(ss) < 2:
        return {"ready": False}
    a, b = ss[0], ss[-1]
    dt = max(b["t"] - a["t"], 0.001)
    dtot = b["cpu"][0] - a["cpu"][0]
    didle = b["cpu"][1] - a["cpu"][1]
    cpu = 100 * (1 - didle / dtot) if dtot > 0 else 0
    rx = (b["net"][0] - a["net"][0]) * 8 / dt / 1e6
    tx = (b["net"][1] - a["net"][1]) * 8 / dt / 1e6
    # Wi-Fi and Ethernet each: down = toward the people using the box (what the hotspot sends,
    # what any other connection receives)
    links = {}
    for name, (r1, t1) in b["ifs"].items():
        if name.startswith(SKIP_IF) or name not in a["ifs"]:
            continue
        kind = "wifi" if os.path.isdir(f"/sys/class/net/{name}/wireless") else \
            "ethernet" if iface_kind(name)[0] == "ethernet" else None
        if not kind:
            continue
        r0, t0 = a["ifs"][name]
        down, up = (t1 - t0, r1 - r0) if name == HOTSPOT_IF else (r1 - r0, t1 - t0)
        l = links.setdefault(kind, {"down_mbps": 0.0, "up_mbps": 0.0})
        l["down_mbps"] += max(down, 0) * 8 / dt / 1e6
        l["up_mbps"] += max(up, 0) * 8 / dt / 1e6
    for l in links.values():
        l["down_mbps"], l["up_mbps"] = round(l["down_mbps"], 2), round(l["up_mbps"], 2)
    mem_used = sum(s["mem"] for s in ss[1:]) / (len(ss) - 1)
    temps = [s["temp"] for s in ss[1:] if s["temp"] is not None]
    t = sum(temps) / len(temps) if temps else None
    disks = []
    for p in DISKS:
        try:
            u = shutil.disk_usage(p)
            disks.append({"path": p, "used": u.used, "total": u.total})
        except OSError:
            pass
    up = float(read("/proc/uptime", "0").split()[0])
    load = os.getloadavg()
    return {
        "ready": True, "window_s": round(dt, 1),
        "cpu_pct": round(cpu, 1),
        "temp_c": round(t, 1) if t is not None else None,
        "temp_level": None if t is None else ("hot" if t >= TEMP_HOT else "warm" if t >= TEMP_WARN else "ok"),
        "mem_used": int(mem_used), "mem_total": b["memt"],
        "net_rx_mbps": round(rx, 2), "net_tx_mbps": round(tx, 2), "net_if": HOTSPOT_IF,
        "net": links, "uplink": slow.get("uplink"),
        "clients": slow["clients"],
        "disks": disks,
        "uptime_s": int(up),
        "load1": round(load[0], 2),
        "power": power_status(),
        "guard": guard.status(),
    }


# ---------- connected devices ----------
LEASE_FILES = ["/var/lib/NetworkManager/dnsmasq-%s.leases" % HOTSPOT_IF, "/var/lib/misc/dnsmasq.leases", "/var/lib/dnsmasq/dnsmasq.leases", "/var/lib/dhcp/dhcpd.leases"]
OUI_FILES = ["/usr/share/ieee-data/oui.txt", "/usr/share/misc/oui.txt"]
_oui = None


def oui_vendor(mac):
    global _oui
    if _oui is None:
        _oui = {}
        for f in OUI_FILES:
            for line in read(f).splitlines():
                m = re.match(r"^([0-9A-F]{2})-([0-9A-F]{2})-([0-9A-F]{2})\s+\(hex\)\s+(.+)$", line.strip())
                if m:
                    _oui["".join(m.groups()[:3])] = m.group(4).strip()
            if _oui:
                break
    return _oui.get(mac.upper().replace(":", "")[:6])


def leases():
    """mac -> {ip, name} from dnsmasq or ISC dhcpd lease files."""
    out = {}
    for f in LEASE_FILES:
        txt = read(f)
        if not txt:
            continue
        if "lease " in txt and "{" in txt:          # ISC dhcpd format
            for blk in re.finditer(r"lease ([\d.]+) \{(.*?)\}", txt, re.S):
                ip, body = blk.group(1), blk.group(2)
                m = re.search(r"hardware ethernet ([0-9a-f:]+);", body)
                h = re.search(r'client-hostname "([^"]*)";', body)
                if m:
                    out[m.group(1).lower()] = {"ip": ip, "name": h.group(1) if h else None}
        else:                                        # dnsmasq: expiry mac ip name clientid
            for line in txt.splitlines():
                p = line.split()
                if len(p) >= 4:
                    out[p[1].lower()] = {"ip": p[2], "name": None if p[3] == "*" else p[3]}
    return out


def arp():
    out = {}
    for line in read("/proc/net/arp").splitlines()[1:]:
        p = line.split()
        if len(p) >= 6 and p[2] != "0x0":
            out[p[3].lower()] = {"ip": p[0], "dev": p[5]}
    return out


def guess_type(name, vendor):
    t = f"{name or ''} {vendor or ''}".lower()
    if re.search(r"iphone|android|pixel|galaxy|sm-|moto|oneplus|phone|xiaomi|redmi", t): return "phone"
    if re.search(r"ipad|tablet|tab-|kindle", t): return "tablet"
    if re.search(r"macbook|laptop|desktop-|thinkpad|notebook|pc|imac|mac", t): return "computer"
    if re.search(r"tv|roku|chromecast|firetv|shield", t): return "tv"
    if re.search(r"epson|canon|brother|hp|printer|lexmark", t): return "printer"
    return "unknown"


def stations():
    res = []
    for i in ap_interfaces():
        try:
            out = subprocess.run(["iw", "dev", i, "station", "dump"], capture_output=True, text=True, timeout=3).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        cur = None
        for line in out.splitlines():
            m = re.match(r"Station ([0-9a-f:]{17})", line)
            if m:
                cur = {"mac": m.group(1).lower(), "iface": i}; res.append(cur); continue
            if not cur or ":" not in line:
                continue
            k, v = [x.strip() for x in line.split(":", 1)]
            num = re.match(r"-?\d+(\.\d+)?", v)
            if k == "signal" and num: cur["signal_dbm"] = int(float(num.group()))
            elif k == "connected time" and num: cur["connected_s"] = int(num.group())
            elif k == "inactive time" and num: cur["idle_ms"] = int(num.group())
            elif k == "rx bytes" and num: cur["from_device_bytes"] = int(num.group())
            elif k == "tx bytes" and num: cur["to_device_bytes"] = int(num.group())
            elif k == "tx bitrate" and num: cur["link_mbps"] = float(num.group())
    return res


def clients(requester_ip=None):
    lz, ar = leases(), arp()
    ip_by_mac = {m: v["ip"] for m, v in ar.items()}
    out, seen = [], set()
    for st in stations():
        mac = st["mac"]; seen.add(mac)
        l = lz.get(mac, {})
        ip = l.get("ip") or ip_by_mac.get(mac)
        out.append({**st, "link": "Wi-Fi", "ip": ip, "name": l.get("name")})
    # wired or otherwise reachable devices on the hotspot bridge that are not Wi-Fi stations
    for mac, a in ar.items():
        if mac in seen or a["dev"] != HOTSPOT_IF:
            continue
        l = lz.get(mac, {})
        out.append({"mac": mac, "link": "Wired / other", "ip": a["ip"], "name": l.get("name")})
    for c in out:
        mac = c["mac"]
        c["random_mac"] = bool(int(mac[:2], 16) & 0x02)   # locally administered = private address
        c["vendor"] = None if c["random_mac"] else oui_vendor(mac)
        c["type"] = guess_type(c["name"], c["vendor"])
        c["you"] = bool(requester_ip and c.get("ip") == requester_ip)
    out.sort(key=lambda c: (not c["you"], (c["name"] or "~").lower()))
    return out


# ---------- parts and content (blank-slate boxes show what's empty) ----------
# part -> (folder under CONTENT, file endings that count as content; None = any file[, smallest size])
CONTENT_OF = {
    "library": ("zims", (".zim",)),
    "books": ("books", (".epub", ".pdf", ".mobi", ".azw3", ".txt", ".cbz")),
    # absolute: os.path.join keeps it. fieldmap-server's empty placeholders (a few KB) don't count.
    "maps": (MAPS, (".mbtiles", ".pmtiles"), 1 << 20),
    "movies": ("media", (".mp4", ".mkv", ".m4v", ".webm", ".avi", ".mov")),
    "games": ("games/roms", None),          # any file but a picture: those are box art
    "apps": ("apps", None),
}
PICTURES = (".png", ".jpg", ".jpeg", ".webp")
_parts = {"t": 0, "v": None}


def _big_enough(path, min_bytes):
    try:
        return os.path.getsize(path) >= min_bytes
    except OSError:
        return False


def _count(sub, ends, min_bytes=0, limit=5000):
    n = 0
    for root, dirs, files in os.walk(os.path.join(CONTENT, sub)):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "lost+found"]
        for f in files:
            if not f.startswith(".") and (ends is None or f.lower().endswith(ends)) \
                    and not (ends is None and f.lower().endswith(PICTURES)) \
                    and (not min_bytes or _big_enough(os.path.join(root, f), min_bytes)):
                n += 1
                if n >= limit:
                    return n
    return n


def parts():
    now = time.time()
    if _parts["v"] is not None and now - _parts["t"] < 60:
        return _parts["v"]
    try:
        installed = set(os.listdir(PARTS_DIR))
    except OSError:
        installed = set()
    out = {}
    for name in sorted(installed | set(CONTENT_OF)):
        d = {"installed": name in installed}
        if name in CONTENT_OF:
            d["items"] = _count(*CONTENT_OF[name]) if d["installed"] else 0
        out[name] = d
    _parts.update(t=now, v=out)
    return out


# ---------- apps: installers to download, with their SHA-256 ----------
# section (folder under CONTENT/apps) -> name shown, file endings offered
APP_SECTIONS = (
    ("android", "Android", (".apk",)),
    ("windows", "Windows", (".exe", ".msi", ".msix", ".appx", ".zip")),
    ("linux", "Linux", (".deb", ".rpm", ".appimage", ".flatpak", ".whl", ".tar.gz", ".tar.xz", ".zip")),
)
# One line about each app, by its name as the App store shows it (lower case). A name that starts
# with a key followed by a space matches too ("meshtastic desktop"). The owner's own lines
# (admin page, kept in apps/.about.json) win over these.
APP_ABOUT = {
    "7-zip": "Opens and makes .zip, .7z and other compressed files.",
    "audacity": "Records and edits sound.",
    "brave": "Web browser that blocks ads and trackers.",
    "chirp": "Sets up the channels of handheld and mobile radios from a computer.",
    "chrome": "Google's web browser.",
    "firefox": "Web browser from Mozilla.",
    "fieldmap": "Offline maps for this box: see where everyone is, share points and send messages.",
    "freecad": "3D design (CAD): draw parts and models to build or 3D print.",
    "gimp": "Edits photos and pictures.",
    "inkscape": "Draws diagrams, logos and other vector pictures.",
    "jellyfin": "Watches the box's movies and shows in an app instead of the browser.",
    "keepassxc": "Keeps your passwords in one locked file.",
    "kiwix": "Reads offline libraries like Wikipedia without the internet.",
    "libreoffice": "Office suite: documents, spreadsheets and slides; opens Word and Excel files.",
    "meshtastic": "Text messages and locations over Meshtastic radios, with no phone network or internet.",
    "notepad++": "Text and code editor for Windows.",
    "obs studio": "Records or streams your screen and camera.",
    "organic maps": "Offline maps and directions on the phone.",
    "osmand": "Offline maps and directions on the phone.",
    "qgis": "Makes and reads maps and geographic data (GIS).",
    "signal": "Private messages and calls (needs the internet).",
    "thunderbird": "Email program for the computer.",
    "ultimaker cura": "Turns 3D models into print files for a 3D printer.",
    "cura": "Turns 3D models into print files for a 3D printer.",
    "vlc": "Plays almost any video or music file.",
}
APP_ABOUT_FILE = ".about.json"     # in CONTENT/apps; written by boxadmin
APP_SUMS = os.path.join(STATE_DIR, "app-sums.json")
_sums = {"v": None}          # "section/file" -> [size, mtime_ns, sha256]
_sum_lock = threading.Lock()
_sum_queue = deque()
_sum_wake = threading.Event()


def _sums_load():
    if _sums["v"] is None:
        try:
            with open(APP_SUMS) as f:
                _sums["v"] = json.load(f)
        except (OSError, ValueError):
            _sums["v"] = {}
    return _sums["v"]


def sum_worker():
    """One file at a time, so a big upload never makes boxd read several at once."""
    while True:
        _sum_wake.wait()
        with _sum_lock:
            if not _sum_queue:
                _sum_wake.clear()
                continue
            key, path, size, mt = _sum_queue.popleft()
        h = hashlib.sha256()
        try:
            with open(path, "rb") as f:
                for b in iter(lambda: f.read(1 << 20), b""):
                    h.update(b)
        except OSError:
            continue
        with _sum_lock:
            sums = _sums_load()
            sums[key] = [size, mt, h.hexdigest()]
            try:
                tmp = APP_SUMS + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(sums, f)
                os.replace(tmp, APP_SUMS)
            except OSError:
                pass


def app_name(file):
    """'Meshtastic-Desktop-2.8.5-x86_64.AppImage' -> 'Meshtastic Desktop', the same as the page's parse()."""
    base = re.sub(r"\.(tar\.gz|tar\.xz|[^.]+)$", "", file, flags=re.I)
    m = re.match(r"^(.*?)[\s._-]+v?(\d+(?:\.\d+)+[a-z0-9]*)(?:[\s._-]+(.*))?$", base, re.I)
    name = m.group(1) if m and m.group(1) else base
    return re.sub(r"\s*-\s*", " ", name.replace("_", " ")).strip()


def app_about(name, own):
    """(line, where it came from): the owner's own, else the box's built-in one, else ("", None)."""
    k = name.lower()
    if own.get(k):
        return own[k], "owner"
    for key in sorted(APP_ABOUT, key=len, reverse=True):
        if k == key or k.startswith(key + " "):
            return APP_ABOUT[key], "box"
    return "", None


def apps():
    out, seen = [], set()
    try:
        with open(os.path.join(CONTENT, "apps", APP_ABOUT_FILE)) as f:
            own = {str(k).lower(): str(v) for k, v in json.load(f).items()}
    except (OSError, ValueError, AttributeError):
        own = {}
    with _sum_lock:
        sums = _sums_load()
        for sid, label, ends in APP_SECTIONS:
            d, files = os.path.join(CONTENT, "apps", sid), []
            try:
                names = sorted(os.listdir(d), key=str.lower)
            except OSError:
                names = []
            for n in names:
                p = os.path.join(d, n)
                if n.startswith(".") or not n.lower().endswith(ends) or not os.path.isfile(p):
                    continue
                st = os.stat(p)
                key = f"{sid}/{n}"
                seen.add(key)
                c = sums.get(key)
                sha = c[2] if c and c[0] == st.st_size and c[1] == st.st_mtime_ns else None
                if sha is None and not any(q[0] == key for q in _sum_queue):
                    _sum_queue.append((key, p, st.st_size, st.st_mtime_ns))
                    _sum_wake.set()
                app = app_name(n)
                about, src = app_about(app, own)
                files.append({"name": n, "app": app, "about": about, "about_from": src,
                              "size": st.st_size, "mtime": int(st.st_mtime), "sha256": sha})
            out.append({"id": sid, "name": label, "files": files})
        for k in [k for k in sums if k not in seen]:
            del sums[k]
    return {"sections": out}


def doctor():
    try:
        with open(DOCTOR_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"ok": None, "checks": [], "note": "box-doctor hasn't run yet"}


# ---------- network: each connection and its traffic over time ----------
# range -> (seconds per point, points kept). Every second's traffic is added to all four.
RANGES = {"30s": (1, 30), "5m": (5, 60), "15m": (15, 60), "60m": (60, 60),
          "12h": (300, 144), "24h": (300, 288), "1w": (3600, 168)}
KEEP = ("5m", "15m", "60m", "12h", "24h", "1w")   # written to NET_HISTORY
SKIP_IF = ("lo", "docker", "veth", "br-", "virbr", "p2p-")
VPN_NAMES = (("tailscale", "Tailscale"), ("wt", "NetBird"), ("wg", "WireGuard"), ("zt", "ZeroTier"),
             ("tun", "VPN"), ("tap", "VPN"), ("ppp", "VPN"))
hist = {r: {} for r in RANGES}          # range -> interface -> {point number: [rx bytes, tx bytes, seconds]}
ORDER = {"hotspot": 0, "ethernet": 1, "wifi": 2, "vpn": 3}


def net_record(a, b):
    """Add the traffic between two samples to every range. Point numbers count from 1970,
    so the saved history lines up again after a restart."""
    secs = min(b["t"] - a["t"], 5.0)    # a stalled sampler doesn't count as hours of silence
    now = time.time()
    with lock:
        for name, (rx, tx) in b["ifs"].items():
            if name.startswith(SKIP_IF) or name not in a["ifs"]:
                continue
            drx, dtx = rx - a["ifs"][name][0], tx - a["ifs"][name][1]
            if drx < 0 or dtx < 0:          # the interface was re-created: its counters restarted
                continue
            for r, (step, n) in RANGES.items():
                pts = hist[r].setdefault(name, {})
                cur = int(now // step)
                p = pts.get(cur)
                if p is None:               # a new point: drop the ones that fell out of the range
                    for k in [k for k in pts if k <= cur - n or k > cur]:
                        del pts[k]
                    p = pts[cur] = [0, 0, 0.0]
                p[0] += drx; p[1] += dtx; p[2] += secs


def net_load():
    try:
        with open(NET_HISTORY) as f:
            d = json.load(f)
        for r in KEEP:
            for name, pts in d.get(r, {}).items():
                hist[r][name] = {int(k): v for k, v in pts.items()}
        for name, pts in hist["24h"].items():     # same 5-minute points: 12 h fills its gaps from the 24 h history
            mine = hist["12h"].setdefault(name, {})
            for k, v in pts.items():
                mine.setdefault(k, list(v))
    except (OSError, ValueError, AttributeError, TypeError):
        pass


def net_save():
    with lock:
        d = {r: {name: {str(k): v for k, v in pts.items()} for name, pts in hist[r].items()} for r in KEEP}
    try:
        os.makedirs(os.path.dirname(NET_HISTORY), exist_ok=True)
        with open(NET_HISTORY + ".tmp", "w") as f:
            json.dump(d, f)
        os.replace(NET_HISTORY + ".tmp", NET_HISTORY)
    except OSError:
        pass


def run(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def iface_kind(name):
    """(kind, label) or (None, None) for interfaces the page doesn't show (bridges, dummies)."""
    s = "/sys/class/net/" + name
    if os.path.isdir(s + "/wireless") or os.path.exists(s + "/phy80211"):
        return "wifi", "Wi-Fi"
    for pre, label in VPN_NAMES:
        if name.startswith(pre):
            return "vpn", label
    if read(s + "/type").strip() == "65534":    # no hardware address: a tunnel
        return "vpn", "VPN"
    if os.path.exists(s + "/device"):
        return "ethernet", "Ethernet"
    return None, None


def iw_info(name, cmd):
    out = {}
    for line in run(["iw", "dev", name] + cmd).splitlines():
        line = line.strip()
        for key, pat in (("type", r"^type (\S+)"), ("ssid", r"^ssid (.+)"), ("ssid", r"^SSID: (.+)"),
                         ("channel", r"^channel (\d+)"), ("signal_dbm", r"^signal: (-?\d+)"),
                         ("link_mbps", r"^tx bitrate: ([\d.]+)")):
            m = re.match(pat, line)
            if m:
                out[key] = m.group(1)
    return out


def series(name, rng, ap):
    """Points for one interface, oldest first: [down, up] bits per second, or None where the box was off.
    down = toward the people using the box: what the hotspot sends, what every other connection receives."""
    step, n = RANGES[rng]
    cur = int(time.time() // step)
    with lock:
        pts = dict(hist[rng].get(name, {}))
    d, u, tot_d, tot_u, secs = [], [], 0, 0, 0.0
    for k in range(cur - n + 1, cur + 1):
        p = pts.get(k)
        if not p or p[2] <= 0:
            d.append(None); u.append(None); continue
        down, up = (p[1], p[0]) if ap else (p[0], p[1])
        d.append(round(down * 8 / p[2])); u.append(round(up * 8 / p[2]))
        tot_d += down; tot_u += up; secs += p[2]
    peak = lambda xs: max((x for x in xs if x is not None), default=None)
    return {"step_s": step, "down": d, "up": u, "total_down": tot_d, "total_up": tot_u, "recorded_s": round(secs),
            "avg_down": round(tot_d * 8 / secs) if secs else None, "avg_up": round(tot_u * 8 / secs) if secs else None,
            "peak_down": peak(d), "peak_up": peak(u)}


def network(rng):
    if rng not in RANGES:
        rng = "30s"
    addrs = {}
    try:
        for i in json.loads(run(["ip", "-j", "addr", "show"]) or "[]"):
            addrs[i.get("ifname")] = (i.get("operstate", "").lower(),
                                      [a["local"] for a in i.get("addr_info", []) if a.get("family") == "inet"])
    except ValueError:
        pass
    try:
        routes = json.loads(run(["ip", "-j", "route", "show", "default"]) or "[]")
    except ValueError:
        routes = []
    internet = {r.get("dev") for r in routes}
    with lock:
        known = set(hist["1w"]) | set(hist["30s"])
    present = {n for n in os.listdir("/sys/class/net") if not n.startswith(SKIP_IF)}
    out = []
    for name in sorted(present | known):
        gone = name not in present
        if gone:                            # a VPN or USB adapter that is gone now: show its history
            kind, label = next((("vpn", l) for p, l in VPN_NAMES if name.startswith(p)), ("ethernet", "Ethernet"))
            if name.startswith("wl"):
                kind, label = "wifi", "Wi-Fi"
        else:
            kind, label = iface_kind(name)
            if not kind:
                continue
        state, ips = addrs.get(name, ("down", []))
        c = {"name": name, "kind": kind, "label": label, "addresses": ips, "internet": name in internet}
        up = not gone and state in ("up", "unknown")
        if kind == "wifi" and not gone:
            info = iw_info(name, ["info"])
            if info.get("type") == "AP":
                c.update(kind="hotspot", label="Wi-Fi hotspot", ssid=info.get("ssid"), devices=slow["clients"],
                         channel=int(info["channel"]) if "channel" in info else None)
            else:
                link = iw_info(name, ["link"])
                up = up and "ssid" in link
                c.update(ssid=link.get("ssid"), signal_dbm=int(link["signal_dbm"]) if "signal_dbm" in link else None,
                         link_mbps=float(link["link_mbps"]) if "link_mbps" in link else None)
        elif kind == "ethernet" and not gone:
            up = up and read("/sys/class/net/%s/carrier" % name).strip() == "1"
            speed = read("/sys/class/net/%s/speed" % name).strip()
            c["link_mbps"] = int(speed) if speed.lstrip("-").isdigit() and int(speed) > 0 else None
        c["connected"] = up
        c["gone"] = gone
        c.update(series(name, rng, c["kind"] == "hotspot"))
        now = series(name, "30s", c["kind"] == "hotspot")      # the last 5 seconds, like the card
        last = [(x, y) for x, y in zip(now["down"][-6:-1], now["up"][-6:-1]) if x is not None]
        c["now_down"] = round(sum(x for x, _ in last) / len(last)) if last else None
        c["now_up"] = round(sum(y for _, y in last) / len(last)) if last else None
        if gone and not c["total_down"] and not c["total_up"] and c["recorded_s"] == 0:
            continue                        # nothing to show for this range
        out.append(c)
    out.sort(key=lambda c: (c["gone"], ORDER.get(c["kind"], 9), c["name"]))
    return {"range": rng, "connections": out}


# ---------- power source: a PiSugar battery board tells wall power from battery ----------
# PiSugar S Plus: GPIO 3 reads "3: ip pu | lo" on wall power and "| hi" on battery. It has no fuel
#   gauge, so the box shuts down after a time on battery. I2C must stay off: it would take the pin.
# PiSugar 3 / 3 Plus: a microcontroller on I2C bus 1 at 0x57 (docs.pisugar.com, "PiSugar 3 I2C"),
#   I2C on. It knows the charge, so the box shuts down at a charge level instead.
# Neither can be told apart from software (no model register), so the owner picks the board.
# Settings in POWER_CONF, read every check (a change needs no reinstall):
#   PISUGAR=splus|3|no        which board ("yes" = splus, from before the PiSugar 3); no = don't watch
#   BATTERY_SHUTDOWN_MIN=120  S Plus: clean shutdown after this long on battery; 0 = never (Admin > Battery)
#   BATTERY_SHUTDOWN_PCT=15   PiSugar 3: clean shutdown at this charge; 0 = never (Admin > Battery)
PINCTRL = shlex.split(os.environ.get("BOXD_PINCTRL", "pinctrl get 3"))
POWEROFF = shlex.split(os.environ.get("BOXD_POWEROFF", "systemctl poweroff"))
POWER_CONF = os.environ.get("BOXD_POWER_CONF", "/etc/emergencybox/power.conf")
POWER_STATE = os.path.join(STATE_DIR, "power-source.json")
SHUTDOWN_MIN_DEFAULT = 120          # a full 5000 mAh S Plus runs a busy Pi 4 + SSD about 2-3 h
SHUTDOWN_PCT_DEFAULT = 15           # the charge estimate falls fast near empty: keep a margin
DEBOUNCE = 3                     # identical reads (2 s apart) before a change counts
I2C_BUS = os.environ.get("BOXD_I2C", "/dev/i2c-1")
PS3_ADDR = 0x57
# PiSugar 3 registers (the docs, and PiSugar's own pisugar-power-manager-rs): 0x02 bit 7 = wall power,
# bit 5 = 5 V output on (clearing it cuts the output once the 0x09 countdown, in seconds, runs out;
# 0x09 is 0 after every start, so it is set first), bit 4 = start again when wall power returns;
# 0x0B = write protect (0x29 unlocks, 0 locks, firmware 1.2.4+); 0x22/0x23 = battery mV, high byte
# first; 0x2A = charge in %.
PS3_CUT_DELAY = 180                 # s from the clean shutdown to the cut: the Pi has halted by then


class I2C:
    """SMBus byte reads and writes through the kernel's i2c-dev, as i2cget/i2cset do. Stdlib only:
    i2c-tools may not be on an offline box. Raises OSError when the bus or the board isn't there."""

    class _Data(ctypes.Union):
        _fields_ = [("byte", ctypes.c_uint8), ("word", ctypes.c_uint16), ("block", ctypes.c_uint8 * 34)]

    class _Args(ctypes.Structure):          # struct i2c_smbus_ioctl_data
        _fields_ = [("read_write", ctypes.c_uint8), ("command", ctypes.c_uint8),
                    ("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]

    I2C_SLAVE, I2C_SMBUS, READ, WRITE, BYTE_DATA = 0x0703, 0x0720, 1, 0, 2

    def __init__(self, bus=I2C_BUS, addr=PS3_ADDR):
        self.bus, self.addr = bus, addr

    def _xfer(self, rw, reg, val=0):
        data = self._Data(); data.byte = val
        args = self._Args(rw, reg, self.BYTE_DATA, ctypes.addressof(data))
        fd = os.open(self.bus, os.O_RDWR)
        try:
            fcntl.ioctl(fd, self.I2C_SLAVE, self.addr)
            fcntl.ioctl(fd, self.I2C_SMBUS, args)
        finally:
            os.close(fd)
        return data.byte

    def read(self, reg):
        return self._xfer(self.READ, reg)

    def write(self, reg, val):
        self._xfer(self.WRITE, reg, val)


def ps3_read(i2c):
    """(source, charge %, battery mV) from a PiSugar 3. OSError if it doesn't answer like one."""
    ctl, pct = i2c.read(0x02), i2c.read(0x2A)
    mv = i2c.read(0x22) << 8 | i2c.read(0x23)
    if pct > 100 or not 2500 <= mv <= 4500:
        raise OSError(f"0x{PS3_ADDR:02x} doesn't look like a PiSugar 3 ({pct} %, {mv} mV)")
    return ("external" if ctl & 0x80 else "battery"), pct, mv


def pin_source(out):
    """pinctrl output -> "external", "battery" or None (missing, unreadable, or not an input)."""
    m = re.match(r"\s*3:\s*(\w+)[^|\n]*\|\s*(lo|hi)\b", out or "")
    if not m or m.group(1) != "ip":
        return None
    return "external" if m.group(2) == "lo" else "battery"


def power_conf(text):
    """(board: "splus", "pisugar3" or None, minutes on battery before shutdown, charge % to shut
    down at). Bad values fall back to the defaults."""
    conf = {}
    for line in text.splitlines():
        k, _, v = line.partition("=")
        conf[k.strip()] = v.split("#")[0].strip().strip('"\'')
    m, p = conf.get("BATTERY_SHUTDOWN_MIN", ""), conf.get("BATTERY_SHUTDOWN_PCT", "")
    minutes = int(m) if m.isdigit() and int(m) <= 1440 else SHUTDOWN_MIN_DEFAULT
    pct = int(p) if p.isdigit() and int(p) <= 90 else SHUTDOWN_PCT_DEFAULT
    board = {"yes": "splus", "splus": "splus", "3": "pisugar3"}.get(conf.get("PISUGAR"))
    return board, minutes, pct


class PowerWatch:
    """Debounced power source, the charge (PiSugar 3) and the battery shutdown. Clock, commands,
    I2C and files can be swapped for tests."""

    def __init__(self, run_cmd=None, now=time.time, poweroff=None, conf=POWER_CONF, state=POWER_STATE,
                 boot_time=None, i2c=None):
        self.run = run_cmd or run
        self.i2c = i2c or I2C()
        self.now, self.conf, self.state = now, conf, state
        self.poweroff = poweroff or (lambda: later(POWEROFF))
        self.source, self.since, self.fired = "unknown", None, False
        self.cand, self.cand_t, self.count = None, None, 0
        self.board, self.minutes, self.pct_limit = None, SHUTDOWN_MIN_DEFAULT, SHUTDOWN_PCT_DEFAULT
        self.pct = self.mv = None
        self.low = 0                    # PiSugar 3 reads in a row at or under the shutdown charge
        self.i2c_err = None             # logged once per kind of error, not every 2 s
        self.i2c_next = 0               # after an error, try again only every 30 s: a stuck bus takes ~1 s a read
        self.resume = None              # battery start time from before a boxd restart (not a reboot)
        try:
            with open(state) as f:
                d = json.load(f)
            boot = boot_time if boot_time is not None else now() - float(read("/proc/uptime", "0").split()[0])
            if d.get("source") == "battery" and float(d["since"]) > boot:
                self.resume = float(d["since"])
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def log(self, msg):
        print("power: " + msg, flush=True)      # the journal keeps it across the reboot

    def save(self):
        try:
            os.makedirs(os.path.dirname(self.state), exist_ok=True)
            with open(self.state + ".tmp", "w") as f:
                json.dump({"source": self.source, "since": self.since}, f)
            os.replace(self.state + ".tmp", self.state)
        except OSError:
            pass

    def read_board(self):
        """"external", "battery" or None (no board set, or it can't be read)."""
        self.pct = self.mv = None
        if self.board == "splus":
            return pin_source(self.run(PINCTRL))
        if self.board == "pisugar3" and self.now() >= self.i2c_next:
            try:
                got, self.pct, self.mv = ps3_read(self.i2c)
                self.i2c_err = None
                return got
            except OSError as e:
                self.i2c_next = self.now() + 30
                if str(e) != self.i2c_err:
                    self.i2c_err = str(e)
                    self.log(f"can't read the PiSugar 3 on {I2C_BUS} ({e}): is I2C on? Restart the box after choosing the board")
        return None

    def tick(self):
        self.board, self.minutes, self.pct_limit = power_conf(read(self.conf))
        now = self.now()
        got = self.read_board() or "unknown"
        if got != self.cand:
            self.cand, self.cand_t, self.count = got, now, 0
        self.count += 1
        if self.count >= DEBOUNCE and got != self.source:
            old, was = self.source, self.since
            self.source, self.since, self.fired, self.low = got, self.cand_t, False, 0
            if got == "battery" and self.resume:
                self.since = self.resume
            self.resume = None
            if got == "battery" and self.board == "pisugar3":
                self.log(f"on battery ({self.pct} %, {self.mv} mV)" + (f"; clean shutdown at {self.pct_limit} % unless wall power returns"
                                                                      if self.pct_limit else "; battery shutdown is off"))
            elif got == "battery":
                self.log("on battery (GPIO 3 high)" + (f"; clean shutdown after {self.minutes} min unless wall power returns"
                                                       if self.minutes else "; battery shutdown is off"))
            elif old == "battery":
                self.log(f"wall power back after {round((now - was) / 60, 1)} min on battery; shutdown countdown cancelled")
            elif got == "unknown" and self.board == "splus":
                self.log("can't read GPIO 3 (pinctrl missing, or the pin isn't an input): source unknown")
            self.save()
        if self.source != "battery" or self.fired:
            return
        if self.board == "pisugar3":
            self.low = self.low + 1 if self.pct_limit and self.pct is not None and self.pct <= self.pct_limit else 0
            if self.low >= DEBOUNCE:
                self.fired = True
                self.log(f"battery at {self.pct} % ({self.mv} mV, limit {self.pct_limit} %): shutting down cleanly")
                self.ps3_cut()
                self.poweroff()
        elif self.minutes and now - self.since >= self.minutes * 60:
            self.fired = True
            self.log(f"on battery for {round((now - self.since) / 60, 1)} min (limit {self.minutes} min): shutting down cleanly")
            self.poweroff()

    def ps3_cut(self):
        """Have the PiSugar 3 cut its 5 V PS3_CUT_DELAY s after the shutdown starts, so the box is
        really off and starts again by itself when wall power returns. If the delay doesn't take,
        no cut: a plain shutdown, never a cut while the Pi still writes."""
        try:
            self.i2c.write(0x0B, 0x29)                  # unlock (older firmware has no lock)
            self.i2c.write(0x09, PS3_CUT_DELAY)
            if self.i2c.read(0x09) != PS3_CUT_DELAY:
                raise OSError("the delay didn't take")
            ctl = self.i2c.read(0x02)
            self.i2c.write(0x02, (ctl | 0x10) & ~0x20 & 0xFF)  # start again on wall power; cut after the delay
            self.i2c.write(0x0B, 0)
            self.log(f"PiSugar 3 cuts the power in {PS3_CUT_DELAY} s and starts the box again when wall power returns")
        except OSError as e:
            self.log(f"PiSugar 3: power cut not set ({e}); plain shutdown")

    def status(self):
        now = self.now()
        bat = self.source == "battery"
        timed = self.board != "pisugar3" and self.minutes
        left = max(0, round(self.since + self.minutes * 60 - now)) if bat and timed else None
        return {"source": self.source, "board": self.board, "on_battery_seconds": round(now - self.since) if bat else None,
                "shutdown_in_seconds": left, "shutdown_after_min": (self.minutes or None) if self.board != "pisugar3" else None,
                "battery_pct": self.pct, "battery_v": round(self.mv / 1000, 2) if self.mv else None,
                "shutdown_at_pct": (self.pct_limit or None) if self.board == "pisugar3" else None}


power = PowerWatch()


def power_status():
    """Pi firmware flags (when vcgencmd works) plus the power source."""
    return {**(slow["throttled"] or {}), **power.status()}


# ---------- guard dog: restart the box when its drive stops answering ----------
# When the USB drive drops out, everything already in memory (this service, nginx) keeps running
# but nothing can read or write the drive: no pages, no Wi-Fi addresses, no SSH, until someone pulls
# the plug. The guard writes a small file every 15 s; when that fails or hangs for 2 minutes, it
# restarts the box through the kernel (sysrq), which needs nothing from the drive. A cool-down stops
# a restart loop: the box must have been up a while first, longer after each restart in the last
# 12 hours. The Pi's hardware watchdog (systemd, set by the landing part) covers a hung kernel.
GUARD_LOG = os.environ.get("BOXD_GUARD_LOG", "/var/log/emergencybox-guard/guard.log")
GUARD_ALIVE = os.path.join(STATE_DIR, "guard-alive.json")       # the check itself: boot id + time; "clean" on a normal stop
GUARD_TRIGGER = os.path.join(STATE_DIR, "guard-trigger.json")   # written just before a restart, if the drive still lets it
GUARD_HISTORY = os.path.join(STATE_DIR, "guard-history.json")
GUARD_EVERY = int(os.environ.get("BOXD_GUARD_EVERY", "15"))     # seconds between checks
GUARD_GRACE = int(os.environ.get("BOXD_GUARD_GRACE", "120"))    # failing this long (and 4 checks) = restart
GUARD_FAILS = 4
GUARD_HANG = 20                 # a check that takes longer counts as failed
GUARD_WINDOW = 12 * 3600
GUARD_WARN = 3                  # restarts in the window that put a warning on the home page ("more than 2")
GUARD_WAIT = tuple(int(m) for m in os.environ.get("BOXD_GUARD_WAIT", "5 10 30 60 120").split())
                                # minutes up before a restart is allowed, by restarts already in the window
RSTS = "/proc/device-tree/chosen/bootloader/rsts"   # Pi reset status: bit 0x20 = reset by the watchdog, not power-on


def in_thread(fn, timeout):
    """fn() in its own thread, waiting at most timeout s: a dead drive can hang a write for good."""
    out = []
    t = threading.Thread(target=lambda: out.append(fn()), daemon=True)
    t.start()
    t.join(timeout)
    return out[0] if out else None


def sysrq_restart():
    """Restart through the kernel: sync what it can, drives read-only, restart. systemctl would
    have to load from the drive that is gone."""
    for key, pause in (("s", 3), ("u", 2), ("b", 0)):
        try:
            with open("/proc/sysrq-trigger", "w") as f:
                f.write(key)
        except OSError:
            pass
        time.sleep(pause)


def rsts():
    try:
        with open(RSTS, "rb") as f:
            return int.from_bytes(f.read(4), "big")
    except (OSError, ValueError):
        return None


class Guard:
    """Clock, uptime, restart and files can be swapped for tests."""

    def __init__(self, now=time.time, uptime=None, boot_id=None, restart=None, reset_status=rsts,
                 alive=GUARD_ALIVE, trigger=GUARD_TRIGGER, history=GUARD_HISTORY, log_file=GUARD_LOG):
        self.now, self.restart, self.reset_status = now, restart or sysrq_restart, reset_status
        self.uptime = uptime or (lambda: float(read("/proc/uptime", "0").split()[0]))
        self.boot = boot_id or read("/proc/sys/kernel/random/boot_id").strip()
        self.alive, self.trigger, self.history_f, self.log_f = alive, trigger, history, log_file
        self.history, self.fails, self.fail_since, self.why = [], 0, None, ""
        self.hung, self.waiting, self.fired = None, False, False

    def log(self, msg):
        line = time.strftime("%Y-%m-%d %H:%M:%S %Z ", time.localtime(self.now())) + msg

        def write():
            print("guard: " + msg, flush=True)
            os.makedirs(os.path.dirname(self.log_f), exist_ok=True)
            if os.path.exists(self.log_f) and os.path.getsize(self.log_f) > 256 << 10:   # keep the newest half
                with open(self.log_f, errors="replace") as f:
                    keep = f.readlines()[-1000:]
                with open(self.log_f, "w") as f:
                    f.writelines(keep)
            with open(self.log_f, "a") as f:
                f.write(line + "\n")
            return True
        try:
            in_thread(write, 3)
        except Exception:
            pass

    def save(self, path, obj, sync=False):
        def write():
            os.makedirs(os.path.dirname(path), exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o644)
            try:
                b = json.dumps(obj).encode()
                os.write(fd, b)
                os.ftruncate(fd, len(b))
                if sync:
                    os.fsync(fd)
            finally:
                os.close(fd)
            return True
        return write

    def start(self):
        """At boxd's start: load the history, and find out how the last run ended."""
        try:
            with open(self.history_f) as f:
                self.history = [e for e in json.load(f) if isinstance(e, dict) and "t" in e][-50:]
        except (OSError, ValueError, TypeError):
            self.history = []
        try:
            with open(self.alive) as f:
                last = json.load(f)
        except FileNotFoundError:
            last = None                         # the guard's first start on this box
        except (OSError, ValueError):
            last = {}
        if last and last.get("boot") == self.boot:
            return                              # only boxd restarted, not the box
        r = self.reset_status()
        self.log("box started" + (f" (Pi reset status 0x{r:x})" if r is not None else ""))
        if last is None or last.get("clean"):
            return
        try:
            with open(self.trigger) as f:
                trig = json.load(f)
        except (OSError, ValueError):
            trig = None
        t = float(last.get("t") or self.now())
        if trig and trig.get("boot") == last.get("boot"):
            kind, t = "guard", float(trig.get("t") or t)
            text = f"The guard dog restarted the box: the drive stopped answering ({trig.get('why', '')})."
        elif r is not None and not r & 0x20:
            kind, text = "power", "The power was cut without a clean shutdown (unplugged, or the power failed)."
        else:
            kind, text = "self", ("The box restarted itself without a clean shutdown: the guard dog "
                                  "(the drive stopped answering) or the Pi's own watchdog (the system stopped).")
        try:
            os.remove(self.trigger)
        except OSError:
            pass
        self.event(kind, text, t)

    def event(self, kind, text, t):
        self.history = (self.history + [{"t": round(t), "kind": kind, "text": text}])[-50:]
        in_thread(self.save(self.history_f, self.history), 3)
        self.log(text)

    def recent(self):
        return sum(1 for e in self.history if e["kind"] in ("guard", "self") and e["t"] > self.now() - GUARD_WINDOW)

    def check(self):
        """(ok, why): write and sync the small file. A full drive is not a broken one."""
        try:
            self.save(self.alive, {"boot": self.boot, "t": round(self.now())}, sync=True)()
            return True, ""
        except OSError as e:
            if e.errno in (28, 122):            # ENOSPC, EDQUOT
                return True, ""
            return False, e.strerror or str(e)

    def tick(self):
        if self.fired:
            return
        if self.hung and self.hung.is_alive():
            ok, why = False, "a check is still waiting for the drive"
        else:
            out = []
            self.hung = threading.Thread(target=lambda: out.append(self.check()), daemon=True)
            self.hung.start()
            self.hung.join(GUARD_HANG)
            ok, why = out[0] if out else (False, f"the drive gave no answer in {GUARD_HANG} s")
        now = self.now()
        if ok:
            if self.fails:
                self.log(f"the drive answers again after {self.fails} failed check(s), {round(now - self.fail_since)} s")
            self.fails, self.fail_since, self.waiting = 0, None, False
            return
        self.fails += 1
        if self.fails == 1:
            self.fail_since, self.why = now, why
            self.log(f"drive check failed: {why}")
        if self.fails < GUARD_FAILS or now - self.fail_since < GUARD_GRACE:
            return
        n = self.recent()
        wait = GUARD_WAIT[min(n, len(GUARD_WAIT) - 1)] * 60
        if self.uptime() < wait:
            if not self.waiting:
                self.waiting = True
                self.log(f"the drive still isn't answering; cool-down: restart once the box has been up "
                         f"{wait // 60} min ({n} restart(s) in the last 12 hours)")
            return
        self.fired = True
        self.log(f"restarting the box: the drive has failed every check for {round(now - self.fail_since)} s ({self.why})")
        in_thread(self.save(self.trigger, {"boot": self.boot, "t": round(now), "why": self.why}, sync=True), 5)
        self.restart()

    def stop(self):
        """A normal stop (shutdown, restart, reinstall): mark it clean."""
        in_thread(self.save(self.alive, {"boot": self.boot, "t": round(self.now()), "clean": True}, sync=True), 3)

    def loop(self):
        while True:
            try:
                self.tick()
            except Exception as e:              # never let the guard die
                self.log(f"guard error: {e!r}")
            time.sleep(GUARD_EVERY)

    def status(self):
        n = self.recent()
        last = next((e for e in reversed(self.history) if e["kind"] in ("guard", "self")), None)
        return {"restarts_12h": n, "warn": n >= GUARD_WARN, "last": last, "failing_s": round(self.now() - self.fail_since) if self.fail_since else None}

    def report(self):
        try:
            with open(self.log_f, errors="replace") as f:
                lines = f.read()[-20000:].splitlines()[-60:]
        except OSError:
            lines = []
        return {**self.status(), "events": self.history[-20:][::-1], "log": lines, "log_file": self.log_f}


guard = Guard()


def later(cmd):
    # reply first, then act, so the browser gets its answer
    threading.Timer(1.5, lambda: subprocess.run(cmd)).start()


class H(BaseHTTPRequestHandler):
    server_version = "boxd"

    def send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/api/stats":
            return self.send(200, stats())
        if p == "/api/parts":
            return self.send(200, {"parts": parts()})
        if p == "/api/apps":
            return self.send(200, apps())
        if p == "/api/doctor":
            return self.send(200, doctor())
        if p == "/api/power":
            return self.send(200, power_status())
        if p == "/api/guard":
            return self.send(200, guard.report())
        if p == "/api/network":
            return self.send(200, network(parse_qs(urlsplit(self.path).query).get("range", ["30s"])[0]))
        if p == "/api/clients":
            ip = self.headers.get("X-Real-IP") or self.client_address[0]
            return self.send(200, {"clients": clients(ip), "you_ip": ip})
        self.send(404, {"error": "not found"})

    def do_POST(self):
        p = self.path.split("?")[0]
        # Only the box's own page: it sends this header. A form or a script on another site
        # can't (a custom header needs CORS, which boxd never allows).
        if self.headers.get("X-Box-Action") != "1" or self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
            return self.send(403, {"error": "not from the box's page"})
        if p == "/api/shutdown":
            later(["systemctl", "poweroff"]); return self.send(200, {"ok": True, "action": "poweroff"})
        if p == "/api/reboot":
            later(["systemctl", "reboot"]); return self.send(200, {"ok": True, "action": "reboot"})
        self.send(404, {"error": "not found"})

    def log_message(self, fmt, *args):
        if self.command == "POST":
            super().log_message(fmt, *args)


def stop(*_):
    net_save()
    guard.stop()
    os._exit(0)


if __name__ == "__main__":
    if sys.argv[1:] == ["--probe-pisugar3"]:          # the installer: is a PiSugar 3 answering?
        try:
            src, pct, mv = ps3_read(I2C())
            print(f"{src}, {pct} %, {mv} mV"); sys.exit(0)
        except OSError as e:
            print(e); sys.exit(1)
    net_load()
    signal.signal(signal.SIGTERM, stop)
    threading.Thread(target=sampler, daemon=True).start()
    threading.Thread(target=sum_worker, daemon=True).start()
    guard.start()
    threading.Thread(target=guard.loop, daemon=True).start()
    ThreadingHTTPServer((HOST, PORT), H).serve_forever()
