# Dashboard

A one-page view of the server at [dash.nuga.dev](https://dash.nuga.dev),
behind Cloudflare Access.

- **Server metrics:** CPU, memory, network throughput (with a 6-minute
  history), load average, temperatures, uptime.
- **Disks:** used and free space plus live read/write rates for the NVMe
  system disk and the 8 TB USB storage drive. If the USB drive isn't
  mounted, it says so instead of quietly showing the system disk's
  numbers. Each disk also has a health line (temperature, age, last
  self-test, and any problems) from [host/smart](../../host/smart/).
- **Disk usage by service:** what each service takes on each disk:
  Kubernetes volumes (grouped by service), folders on `/mnt/storage`,
  `~/homelab-data`, container images, and "everything else". This scan
  walks directory trees, so it runs in the background every 30 minutes
  (or on demand with **Rescan**) and the page shows the cached result.
- **Services:** every homelab pod and Docker container with CPU and
  memory, sized to match the Disks panel (it scrolls inside). Hover a
  name for its status and restart count. k3s's own system pods are
  hidden unless unhealthy; tick **system** to show them.
- **Logs:** the recent log lines of any pod or Docker container, with
  a filter, live tail, and "previous" (logs from the last crashed
  container). Click **logs** next to a service to jump straight to it.

## How it works

`app/server.py` is a single standard-library Python file, and
`app/index.html` is the page. Terraform puts both in a ConfigMap and
runs them on the stock `python:3.13-alpine` image. There is no image to
build, and a code change restarts the pod automatically (the pod template
carries a hash of both files).

Everything it reads is read-only:

| Data | Source |
|---|---|
| CPU, memory, load, uptime, disk I/O | host `/proc` (read-only hostPath) |
| Network, temperatures, Docker container CPU/memory | host `/sys` (read-only hostPath) |
| Disk space and per-service usage | read-only hostPaths of `/var/lib/rancher/k3s/storage`, `/mnt/storage`, `~/homelab-data`, k3s's containerd dir, `/var/lib/docker` |
| Pods, pod logs, pod CPU/memory | Kubernetes API through the `dashboard` service account, bound to a ClusterRole that can only `get`/`list` pods, pod logs and metrics |
| Drive health | `/var/lib/homelab-smart/*.json`, written by `homelab-smart snapshot` on the host (read-only hostPath) |
| Docker container names and logs | Docker's own files in `/var/lib/docker/containers`. No Docker socket, which would mean full control of the host. Only the container name, image and state are read from each container's config, never its environment variables. |

The container runs as root only so it can read root-owned files (Docker
logs, volume folders owned by other users). It drops every Linux
capability except `DAC_READ_SEARCH` (read and list any file), runs with
a read-only root filesystem, and can't escalate privileges.

## Access

Cloudflare Access with the same email allowlist as Collection Tracker
(see `services/cloudflared/main.tf`). Note that, like every service here,
it's also reachable on the home LAN through Traefik on the node's port 80
with a `Host: dash.nuga.dev` header, which skips Access.

## Changing it

- **Quick links** in the header: `var.links` in `variables.tf`.
- **Folder → service names** for disk usage: `SERVICE_PREFIXES` and
  `STORAGE_FOLDERS` at the top of `app/server.py`.
- **Run it locally against the server**, to work on the page: on the node,
  start `kubectl proxy --port=18001`, then run the server with its paths
  pointed at the real directories:

  ```bash
  sudo env HOST_PROC=/proc HOST_SYS=/sys \
    K3S_STORAGE=/var/lib/rancher/k3s/storage MNT_STORAGE=/mnt/storage \
    HOMELAB_DATA=$HOME/homelab-data \
    CONTAINERD_ROOT=/var/lib/rancher/k3s/agent/containerd DOCKER_ROOT=/var/lib/docker \
    KUBE_API=http://127.0.0.1:18001 BIND=127.0.0.1 PORT=18080 \
    python3 -I app/server.py
  ```

  and open it through an SSH tunnel: `ssh -L 18080:127.0.0.1:18080 homelab-minipc`.
