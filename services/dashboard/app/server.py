#!/usr/bin/env python3
"""Homelab dashboard: host metrics, disk usage by service, and quick logs.

Standard library only, so it runs on a stock python image with this file
mounted from a ConfigMap (no image build). It reads the host through
read-only hostPath mounts and the Kubernetes API through the pod's
service account, which is bound to a read-only ClusterRole.
"""

import json
import os
import re
import socket
import ssl
import stat
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ------------------------------------------------------------------
# Configuration (paths are where the host directories are mounted)
# ------------------------------------------------------------------

PROC = os.environ.get("HOST_PROC", "/host/proc")
SYS = os.environ.get("HOST_SYS", "/host/sys")
K3S_STORAGE = os.environ.get("K3S_STORAGE", "/host/k3s-storage")
MNT_STORAGE = os.environ.get("MNT_STORAGE", "/host/mnt-storage")
# Drive-health summaries written by host/smart/homelab-smart on the server.
SMART_DIR = os.environ.get("SMART_DIR", "/host/smart")
HOMELAB_DATA = os.environ.get("HOMELAB_DATA", "/host/homelab-data")
CONTAINERD_ROOT = os.environ.get("CONTAINERD_ROOT", "/host/containerd")
DOCKER_ROOT = os.environ.get("DOCKER_ROOT", "/host/docker")
KUBE_API = os.environ.get("KUBE_API", "https://kubernetes.default.svc")
SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
PORT = int(os.environ.get("PORT", "8080"))
BIND = os.environ.get("BIND", "0.0.0.0")
LINKS = json.loads(os.environ.get("LINKS", "[]"))
USAGE_INTERVAL = int(os.environ.get("USAGE_INTERVAL", "1800"))
SAMPLE_INTERVAL = 2
HISTORY_LEN = 180  # 6 minutes of samples

APP_DIR = os.path.dirname(os.path.abspath(__file__))

DISKS = [
    {"id": "system", "label": "System (NVMe)", "path": K3S_STORAGE, "device": "nvme0n1"},
    {"id": "storage", "label": "Storage (8 TB USB)", "path": MNT_STORAGE, "device": "sda"},
]

# PVC name prefix / folder name -> friendly service name.
SERVICE_PREFIXES = [
    ("immich", "Immich"),
    ("home-assistant", "Home Assistant"),
    ("collection", "Collection Tracker"),
    ("minepanel", "MinePanel"),
]
STORAGE_FOLDERS = {"photos": "Immich", "imports": "Imports"}

NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$")
DOCKER_ID_RE = re.compile(r"^[0-9a-f]{64}$")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def service_for(name):
    for prefix, label in SERVICE_PREFIXES:
        if name.startswith(prefix):
            return label
    return name


# ------------------------------------------------------------------
# Small file helpers
# ------------------------------------------------------------------


def read(path, default=None):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return default


def listdir(path):
    try:
        return sorted(os.listdir(path))
    except OSError:
        return []


# ------------------------------------------------------------------
# Host metrics
# ------------------------------------------------------------------


def cpu_times():
    line = read(f"{PROC}/stat", "").splitlines()[0].split()
    vals = [int(v) for v in line[1:]]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)  # idle + iowait
    return sum(vals), idle


def meminfo():
    info = {}
    for line in read(f"{PROC}/meminfo", "").splitlines():
        key, _, rest = line.partition(":")
        info[key] = int(rest.split()[0]) * 1024
    total = info.get("MemTotal", 0)
    avail = info.get("MemAvailable", 0)
    return {
        "total": total,
        "available": avail,
        "used": total - avail,
        "swap_total": info.get("SwapTotal", 0),
        "swap_used": info.get("SwapTotal", 0) - info.get("SwapFree", 0),
    }


def net_totals():
    rx = tx = 0
    skip = ("lo", "veth", "cni", "flannel", "docker", "br-", "virbr", "tun", "wg")
    for iface in listdir(f"{SYS}/class/net"):
        if iface.startswith(skip):
            continue
        base = f"{SYS}/class/net/{iface}"
        if not os.path.exists(f"{base}/device"):  # physical interfaces only
            continue
        rx += int(read(f"{base}/statistics/rx_bytes", "0"))
        tx += int(read(f"{base}/statistics/tx_bytes", "0"))
    return rx, tx


def disk_io():
    out = {}
    wanted = {d["device"] for d in DISKS}
    for line in read(f"{PROC}/diskstats", "").splitlines():
        parts = line.split()
        if len(parts) > 10 and parts[2] in wanted:
            out[parts[2]] = (int(parts[5]) * 512, int(parts[9]) * 512)
    return out


def temps():
    out = []
    for hw in listdir(f"{SYS}/class/hwmon"):
        base = f"{SYS}/class/hwmon/{hw}"
        chip = (read(f"{base}/name", "") or "").strip()
        if chip not in ("coretemp", "nvme", "drivetemp", "k10temp"):
            continue
        for f in listdir(base):
            m = re.match(r"temp(\d+)_input$", f)
            if not m:
                continue
            label = (read(f"{base}/temp{m.group(1)}_label", "") or "").strip()
            if chip == "coretemp" and label and not label.startswith("Package"):
                continue  # per-core temps are noise; keep the package sensor
            if chip == "nvme" and label and label != "Composite":
                continue
            try:
                c = int(read(f"{base}/{f}", "0")) / 1000
            except ValueError:
                continue
            name = {"coretemp": "CPU", "k10temp": "CPU", "nvme": "NVMe", "drivetemp": "Drive"}[chip]
            out.append({"label": name, "c": round(c, 1)})
    return out


def disk_space():
    out = []
    try:
        system_dev = os.stat(K3S_STORAGE).st_dev
    except OSError:
        system_dev = None
    for d in DISKS:
        try:
            st = os.statvfs(d["path"])
            dev = os.stat(d["path"]).st_dev
        except OSError:
            out.append({**d, "mounted": False, "total": 0, "used": 0, "free": 0})
            continue
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        used = (st.f_blocks - st.f_bfree) * st.f_frsize
        # If the USB drive isn't mounted, its folder is just a directory on
        # the system disk: same device id. Flag that instead of misreporting.
        mounted = d["id"] == "system" or dev != system_dev
        out.append({**d, "mounted": mounted, "total": total, "used": used, "free": free})
    for d in out:
        d.pop("path", None)
        d["smart"] = smart_summary(d["device"])
    return out


def smart_summary(device):
    try:
        with open(f"{SMART_DIR}/{device}.json") as f:
            s = json.load(f)
    except (OSError, ValueError):
        return None
    keep = ("health", "checked", "asleep", "passed", "temp", "hours", "wear_pct",
            "selftest", "issues", "notes", "changed")
    return {k: s.get(k) for k in keep}


# ------------------------------------------------------------------
# Docker containers (read from disk, no Docker socket)
# ------------------------------------------------------------------


def docker_containers():
    out = []
    base = f"{DOCKER_ROOT}/containers"
    for cid in listdir(base):
        if not DOCKER_ID_RE.match(cid):
            continue
        raw = read(f"{base}/{cid}/config.v2.json")
        if not raw:
            continue
        try:
            cfg = json.loads(raw)
        except ValueError:
            continue
        state = cfg.get("State", {})
        # Only non-secret fields leave this function (Config.Env is ignored).
        out.append({
            "id": cid,
            "name": cfg.get("Name", "").lstrip("/"),
            "image": cfg.get("Config", {}).get("Image", ""),
            "running": bool(state.get("Running")),
            "started": state.get("StartedAt"),
        })
    return out


def docker_cgroup(cid):
    return f"{SYS}/fs/cgroup/system.slice/docker-{cid}.scope"


def docker_cpu_usec(cid):
    for line in (read(f"{docker_cgroup(cid)}/cpu.stat", "") or "").splitlines():
        if line.startswith("usage_usec"):
            return int(line.split()[1])
    return None


# ------------------------------------------------------------------
# Kubernetes API (read-only service account)
# ------------------------------------------------------------------

_ssl_ctx = None


def kube(path, raw=False, timeout=15):
    global _ssl_ctx
    headers = {}
    ctx = None
    if KUBE_API.startswith("https://"):
        token = read(f"{SA_DIR}/token", "").strip()
        headers["Authorization"] = f"Bearer {token}"
        if _ssl_ctx is None:
            _ssl_ctx = ssl.create_default_context(cafile=f"{SA_DIR}/ca.crt")
        ctx = _ssl_ctx
    req = urllib.request.Request(KUBE_API + path, headers=headers)
    with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
        data = resp.read()
    return data if raw else json.loads(data)


def parse_cpu(q):
    if q.endswith("n"):
        return int(q[:-1]) / 1e6
    if q.endswith("u"):
        return int(q[:-1]) / 1e3
    if q.endswith("m"):
        return float(q[:-1])
    return float(q) * 1000


def parse_mem(q):
    units = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "K": 1e3, "M": 1e6, "G": 1e9}
    for suffix, mult in units.items():
        if q.endswith(suffix):
            return int(float(q[: -len(suffix)]) * mult)
    return int(q)


def app_name(meta):
    labels = meta.get("labels", {})
    for key in ("app", "app.kubernetes.io/name", "k8s-app", "app.kubernetes.io/instance"):
        if labels.get(key):
            return labels[key]
    name = meta["name"]
    # Deployment pods are <name>-<replicaset hash>-<suffix>; DaemonSet pods <name>-<suffix>.
    if labels.get("pod-template-hash"):
        return re.sub(r"-[a-z0-9]+-[a-z0-9]{5}$", "", name)
    return re.sub(r"-[a-z0-9]{5}$", "", name)


def pods():
    data = kube("/api/v1/pods")
    usage = {}
    try:
        for m in kube("/apis/metrics.k8s.io/v1beta1/pods").get("items", []):
            key = (m["metadata"]["namespace"], m["metadata"]["name"])
            cpu = sum(parse_cpu(c["usage"]["cpu"]) for c in m.get("containers", []))
            mem = sum(parse_mem(c["usage"]["memory"]) for c in m.get("containers", []))
            usage[key] = (cpu, mem)
    except Exception:
        pass  # metrics-server briefly unavailable: show pods without usage
    out = []
    for p in data.get("items", []):
        meta, spec, status = p["metadata"], p["spec"], p.get("status", {})
        phase = status.get("phase", "Unknown")
        if phase == "Succeeded":
            continue  # finished one-off jobs (helm installs etc.)
        cstatus = status.get("containerStatuses", [])
        ready = sum(1 for c in cstatus if c.get("ready"))
        restarts = sum(c.get("restartCount", 0) for c in cstatus)
        waiting = next((c["state"]["waiting"].get("reason") for c in cstatus
                        if "waiting" in c.get("state", {})), None)
        cpu, mem = usage.get((meta["namespace"], meta["name"]), (None, None))
        out.append({
            "namespace": meta["namespace"],
            "name": meta["name"],
            "app": app_name(meta),
            "phase": waiting or phase,
            "ready": f"{ready}/{len(spec.get('containers', []))}",
            "healthy": phase == "Running" and ready == len(spec.get("containers", [])),
            "restarts": restarts,
            "started": status.get("startTime"),
            "containers": [c["name"] for c in spec.get("containers", [])],
            "cpu_m": cpu,
            "mem": mem,
        })
    out.sort(key=lambda p: (p["namespace"] != "homelab", p["namespace"], p["name"]))
    return out


# ------------------------------------------------------------------
# Background sampler: CPU, memory, network and disk throughput history
# ------------------------------------------------------------------

state_lock = threading.Lock()
history = deque(maxlen=HISTORY_LEN)
latest = {}
docker_cpu = {}


def sampler():
    prev = None
    prev_docker = {}
    while True:
        try:
            now = time.time()
            total, idle = cpu_times()
            rx, tx = net_totals()
            io = disk_io()
            mem = meminfo()
            dcpu = {}
            for c in docker_containers():
                u = docker_cpu_usec(c["id"])
                if u is not None:
                    dcpu[c["id"]] = (now, u)
            if prev:
                dt = now - prev["t"]
                dtotal = total - prev["total"]
                cpu = 100 * (1 - (idle - prev["idle"]) / dtotal) if dtotal > 0 else 0
                sample = {
                    "t": int(now * 1000),
                    "cpu": round(max(0, min(100, cpu)), 1),
                    "mem": round(100 * mem["used"] / mem["total"], 1) if mem["total"] else 0,
                    "rx": max(0, (rx - prev["rx"]) / dt),
                    "tx": max(0, (tx - prev["tx"]) / dt),
                    "io": {
                        dev: {
                            "read": max(0, (r - prev["io"].get(dev, (r, w))[0]) / dt),
                            "write": max(0, (w - prev["io"].get(dev, (r, w))[1]) / dt),
                        }
                        for dev, (r, w) in io.items()
                    },
                }
                pct = {}
                for cid, (t, u) in dcpu.items():
                    if cid in prev_docker:
                        pt, pu = prev_docker[cid]
                        pct[cid] = max(0.0, (u - pu) / ((t - pt) * 1e6) * 100)
                with state_lock:
                    history.append(sample)
                    latest.clear()
                    latest.update(sample)
                    docker_cpu.clear()
                    docker_cpu.update(pct)
            prev = {"t": now, "total": total, "idle": idle, "rx": rx, "tx": tx, "io": io}
            prev_docker = dcpu
        except Exception as e:  # keep sampling through transient read errors
            print(f"sampler: {e!r}", flush=True)
        time.sleep(SAMPLE_INTERVAL)


# ------------------------------------------------------------------
# Disk usage by service (slow: walks directory trees, so it's cached)
# ------------------------------------------------------------------

usage_lock = threading.Lock()
usage_cache = {"generated": None, "running": False, "disks": [], "duration": None}
usage_wakeup = threading.Event()


def du(path):
    """Bytes actually allocated under path, like `du -s`. Stays on one
    filesystem (skips overlay/bind mounts inside it) and counts hard
    links once."""
    try:
        root_dev = os.lstat(path).st_dev
    except OSError:
        return None
    total = 0
    seen = set()
    stack = [path]
    while stack:
        p = stack.pop()
        try:
            it = os.scandir(p)
        except OSError:
            continue
        with it:
            for e in it:
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if st.st_dev != root_dev:
                    continue
                if stat.S_ISDIR(st.st_mode):
                    stack.append(e.path)
                elif st.st_nlink > 1:
                    key = (st.st_dev, st.st_ino)
                    if key in seen:
                        continue
                    seen.add(key)
                total += st.st_blocks * 512
    return total


def usage_sources():
    """(disk id, service, description, path) for everything we size."""
    out = []
    for name in listdir(K3S_STORAGE):
        m = re.match(r"pvc-[0-9a-f-]+_([^_]+)_(.+)$", name)
        if m:
            out.append(("system", service_for(m.group(2)), f"volume {m.group(2)}",
                        f"{K3S_STORAGE}/{name}"))
    for name in listdir(HOMELAB_DATA):
        out.append(("system", service_for(name), f"~/homelab-data/{name}",
                    f"{HOMELAB_DATA}/{name}"))
    out.append(("system", "Container images", "k3s images", CONTAINERD_ROOT))
    out.append(("system", "Container images", "Docker images & containers", DOCKER_ROOT))
    for name in listdir(MNT_STORAGE):
        if name == "lost+found":
            continue
        out.append(("storage", STORAGE_FOLDERS.get(name, name), f"/mnt/storage/{name}",
                    f"{MNT_STORAGE}/{name}"))
    return out


def compute_usage():
    started = time.time()
    space = {d["id"]: d for d in disk_space()}
    disks = []
    by_disk = {}
    for disk_id, service, desc, path in usage_sources():
        if disk_id == "storage" and not space.get("storage", {}).get("mounted"):
            continue
        size = du(path)
        if size is None:
            continue
        svc = by_disk.setdefault(disk_id, {}).setdefault(service, {"service": service, "bytes": 0, "items": []})
        svc["bytes"] += size
        svc["items"].append({"desc": desc, "bytes": size})
    for d in DISKS:
        info = space.get(d["id"], {})
        services = sorted(by_disk.get(d["id"], {}).values(), key=lambda s: -s["bytes"])
        accounted = sum(s["bytes"] for s in services)
        other = max(0, info.get("used", 0) - accounted)
        if info.get("mounted"):
            label = "OS & everything else" if d["id"] == "system" else "Other"
            services.append({"service": label, "bytes": other, "items": [], "other": True})
        disks.append({
            "id": d["id"],
            "label": d["label"],
            "mounted": info.get("mounted", False),
            "total": info.get("total", 0),
            "used": info.get("used", 0),
            "services": services,
        })
    return disks, round(time.time() - started, 1)


def usage_worker():
    while True:
        with usage_lock:
            usage_cache["running"] = True
        try:
            disks, duration = compute_usage()
            with usage_lock:
                usage_cache.update(disks=disks, generated=int(time.time() * 1000), duration=duration)
        except Exception as e:
            print(f"usage: {e!r}", flush=True)
        finally:
            with usage_lock:
                usage_cache["running"] = False
        usage_wakeup.wait(USAGE_INTERVAL)
        usage_wakeup.clear()


# ------------------------------------------------------------------
# Logs
# ------------------------------------------------------------------


def tail_file(path, lines, max_bytes=16 * 2**20):
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        end = f.tell()
        pos, chunk, data = end, 65536, b""
        while pos > 0 and data.count(b"\n") <= lines and end - pos < max_bytes:
            step = min(chunk, pos)
            pos -= step
            f.seek(pos)
            data = f.read(step) + data
    return data.splitlines()[-lines:]


def docker_logs(cid, lines):
    out = []
    for raw in tail_file(f"{DOCKER_ROOT}/containers/{cid}/{cid}-json.log", lines):
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        msg = ANSI_RE.sub("", entry.get("log", "").rstrip())
        out.append(f"{entry.get('time', '')}  {msg}")
    return "\n".join(out)


def k8s_logs(ns, pod, container, lines, previous):
    q = {"container": container, "tailLines": str(lines), "timestamps": "true"}
    if previous:
        q["previous"] = "true"
    path = f"/api/v1/namespaces/{ns}/pods/{pod}/log?{urllib.parse.urlencode(q)}"
    text = kube(path, raw=True, timeout=30).decode("utf-8", "replace")
    out = []
    for line in text.splitlines():
        ts, _, msg = line.partition(" ")
        if re.match(r"\d{4}-\d\d-\d\dT", ts):
            line = f"{ts}  {msg}"
        out.append(ANSI_RE.sub("", line))
    return "\n".join(out)


def log_sources():
    out = []
    try:
        for p in pods():
            for c in p["containers"]:
                label = p["app"] if len(p["containers"]) == 1 else f"{p['app']} / {c}"
                out.append({
                    "id": f"k8s:{p['namespace']}/{p['name']}/{c}",
                    "label": label,
                    "group": f"Kubernetes · {p['namespace']}",
                    "kind": "k8s",
                })
    except Exception as e:
        print(f"log sources: {e!r}", flush=True)
    for c in docker_containers():
        out.append({"id": f"docker:{c['id']}", "label": c["name"], "group": "Docker", "kind": "docker"})
    return out


# ------------------------------------------------------------------
# HTTP
# ------------------------------------------------------------------

_pods_cache = {"t": 0, "data": None, "error": None}


def overview():
    mem = meminfo()
    load = (read(f"{PROC}/loadavg", "0 0 0") or "0 0 0").split()[:3]
    uptime = float((read(f"{PROC}/uptime", "0") or "0").split()[0])
    now = time.time()
    if now - _pods_cache["t"] > 5:
        try:
            _pods_cache.update(data=pods(), error=None, t=now)
        except Exception as e:
            _pods_cache.update(error=str(e), t=now)
    with state_lock:
        hist = list(history)
        cur = dict(latest)
        dcpu = dict(docker_cpu)
    containers = []
    for c in docker_containers():
        mem_cur = read(f"{docker_cgroup(c['id'])}/memory.current")
        containers.append({
            **c,
            "cpu_pct": round(dcpu[c["id"]], 1) if c["id"] in dcpu else None,
            "mem": int(mem_cur) if mem_cur else None,
        })
    disks = disk_space()
    for d in disks:
        io = cur.get("io", {}).get(d["device"], {})
        d["read_bps"], d["write_bps"] = io.get("read"), io.get("write")
    return {
        "hostname": os.environ.get("NODE_NAME") or socket.gethostname(),
        "kernel": (read(f"{PROC}/sys/kernel/osrelease", "") or "").strip(),
        "uptime": uptime,
        "cpus": os.cpu_count(),
        "load": [float(x) for x in load],
        "cpu": cur.get("cpu"),
        "memory": mem,
        "net": {"rx": cur.get("rx"), "tx": cur.get("tx")},
        "temps": temps(),
        "disks": disks,
        "history": hist,
        "pods": _pods_cache["data"] or [],
        "pods_error": _pods_cache["error"],
        "containers": containers,
        "links": LINKS,
        "generated": int(now * 1000),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "homelab-dashboard"

    def log_message(self, fmt, *args):
        if not self.path.startswith(("/api/overview", "/healthz")):
            print(f"{self.address_string()} {fmt % args}", flush=True)

    def send(self, code, body, ctype="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode() if ctype == "application/json" else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith("text") else ""))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        q = dict(urllib.parse.parse_qsl(url.query))
        try:
            if url.path == "/":
                with open(os.path.join(APP_DIR, "index.html"), "rb") as f:
                    return self.send(200, f.read(), "text/html")
            if url.path == "/healthz":
                return self.send(200, {"ok": True})
            if url.path == "/api/overview":
                return self.send(200, overview())
            if url.path == "/api/usage":
                with usage_lock:
                    return self.send(200, dict(usage_cache))
            if url.path == "/api/logs/sources":
                return self.send(200, log_sources())
            if url.path == "/api/logs":
                return self.logs(q)
            return self.send(404, {"error": "not found"})
        except Exception as e:
            return self.send(500, {"error": str(e)})

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path == "/api/usage/refresh":
            usage_wakeup.set()
            return self.send(202, {"ok": True})
        return self.send(404, {"error": "not found"})

    def logs(self, q):
        source = q.get("source", "")
        try:
            lines = max(10, min(5000, int(q.get("lines", "300"))))
        except ValueError:
            lines = 300
        kind, _, ref = source.partition(":")
        if kind == "docker" and DOCKER_ID_RE.match(ref):
            return self.send(200, docker_logs(ref, lines), "text/plain")
        if kind == "k8s":
            parts = ref.split("/")
            if len(parts) == 3 and all(NAME_RE.match(p) for p in parts):
                try:
                    text = k8s_logs(*parts, lines, q.get("previous") == "1")
                except urllib.error.HTTPError as e:
                    msg = e.read().decode("utf-8", "replace")
                    try:
                        msg = json.loads(msg).get("message", msg)
                    except ValueError:
                        pass
                    return self.send(e.code, msg, "text/plain")
                return self.send(200, text, "text/plain")
        return self.send(400, "unknown log source", "text/plain")


def main():
    threading.Thread(target=sampler, daemon=True).start()
    threading.Thread(target=usage_worker, daemon=True).start()
    server = ThreadingHTTPServer((BIND, PORT), Handler)
    server.daemon_threads = True
    print(f"listening on :{PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
