#!/bin/sh
# Install drive-health monitoring on the homelab server. Run on the server:
#   sudo sh host/smart/install.sh
# Safe to re-run. Phone alerts also need /etc/homelab/smart.env (see README.md).
set -eu
cd "$(dirname "$0")"
apt-get install -y -q smartmontools >/dev/null
install -m 0755 homelab-smart /usr/local/sbin/homelab-smart
# smartd's -M exec runs a program with no arguments, so give it a wrapper.
printf '#!/bin/sh\nexec /usr/local/sbin/homelab-smart alert\n' > /usr/local/sbin/homelab-smart-alert
chmod 0755 /usr/local/sbin/homelab-smart-alert
[ -f /etc/smartd.conf.dist ] || cp /etc/smartd.conf /etc/smartd.conf.dist
install -m 0644 smartd.conf /etc/smartd.conf
install -d -m 0755 /var/lib/homelab-smart
install -d -m 0700 /etc/homelab
install -m 0644 homelab-smart-*.service homelab-smart-*.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now homelab-smart-snapshot.timer homelab-smart-report.timer
systemctl restart smartmontools
systemctl start homelab-smart-snapshot.service
echo "Installed. Status: journalctl -t homelab-smart -u smartmontools --since -5min"
