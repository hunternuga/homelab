# Drive-health monitoring

The 8 TB USB drive holds the photo library long-term, so it's watched
around the clock and reports to a phone instead of waiting to be checked.
This runs on the server itself, outside Kubernetes, because reading SMART
data needs raw access to the disks.

| Piece | What it does |
|---|---|
| `smartd` (smartmontools) with `smartd.conf` | Checks both drives every 30 minutes. Runs a short self-test every Sunday and a long surface scan on the 2nd of each month (about 16 h on the 8 TB drive). Warns on failing health, new bad or pending sectors, new error-log entries, failed self-tests and high temperature. |
| `homelab-smart alert` | smartd's hook (`-M exec`): sends each warning to the phone. Unresolved warnings repeat after 1, 2, 4… days. |
| `homelab-smart snapshot` (timer, every 30 min) | Writes a judged summary per drive to `/var/lib/homelab-smart/<device>.json`, which the [dashboard](../../services/dashboard/) shows under **Disks**. Also alerts if a drive gets worse (for example the CRC error count goes up) or recovers. Doesn't wake a sleeping disk. |
| `homelab-smart report` (timer, 1st of the month, 10:00) | A monthly "all healthy" (or not) summary on the phone, so silence never has to be taken to mean healthy. |

The USB enclosure (JMicron 152d:a578) needs `-d sat` for SMART commands to
pass through, which is why `smartd.conf` lists each drive instead of
using `DEVICESCAN`. To read the drive by hand: `sudo smartctl -d sat -a /dev/sda`.

## Install

On the server, from a checkout of this repo:

```bash
sudo sh host/smart/install.sh
```

Then set up phone notifications. They go through Home Assistant's
mobile-app notify service:

1. In Home Assistant, open your profile → **Security** → **Long-lived
   access tokens** → **Create token**.
2. Find your phone's notify service name in **Developer tools →
   Actions**, by searching for `notify.mobile_app_`.
3. Write both into a root-only file on the server (not in this repo):

   ```bash
   sudo install -m 600 /dev/null /etc/homelab/smart.env
   sudo tee /etc/homelab/smart.env >/dev/null <<'EOF'
   HA_URL=https://home.nuga.dev
   HA_TOKEN=<token>
   HA_NOTIFY=mobile_app_<device>
   EOF
   sudo homelab-smart test
   ```

Without that file everything still runs, and messages go only to the
journal: `journalctl -t homelab-smart`.

## Useful commands

```bash
sudo homelab-smart snapshot              # check now and print a summary
sudo homelab-smart report                # send the monthly report now
journalctl -u smartmontools -t homelab-smart --since today
sudo smartctl -d sat -l selftest /dev/sda   # self-test history
```
