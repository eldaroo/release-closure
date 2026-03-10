#!/bin/bash
# Bootstrap a fresh VPS for running the Release Closure Agent.
# Installs: Docker, Nomad, configures host volume.
# Tested on Ubuntu 22.04 LTS.
#
# Run as root on the VPS:
#   curl -sSL https://your-host/vps_bootstrap.sh | bash

set -euo pipefail

echo "=== Installing Docker ==="
apt-get update -qq
apt-get install -y -qq ca-certificates curl gnupg lsb-release

curl -fsSL https://download.docker.com/linux/ubuntu/gpg \
    | gpg --dearmor -o /usr/share/keyrings/docker-archive-keyring.gpg

echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/docker-archive-keyring.gpg] \
  https://download.docker.com/linux/ubuntu $(lsb_release -cs) stable" \
    | tee /etc/apt/sources.list.d/docker.list > /dev/null

apt-get update -qq
apt-get install -y -qq docker-ce docker-ce-cli containerd.io

echo "=== Installing Nomad ==="
NOMAD_VERSION="1.8.3"
curl -fsSL "https://releases.hashicorp.com/nomad/${NOMAD_VERSION}/nomad_${NOMAD_VERSION}_linux_amd64.zip" \
    -o /tmp/nomad.zip
apt-get install -y -qq unzip
unzip -q /tmp/nomad.zip -d /usr/local/bin/
chmod +x /usr/local/bin/nomad
rm /tmp/nomad.zip

echo "=== Configuring Nomad ==="
mkdir -p /etc/nomad.d /opt/nomad/data

cat > /etc/nomad.d/nomad.hcl <<'EOF'
datacenter = "dc1"
data_dir   = "/opt/nomad/data"
log_level  = "INFO"

server {
  enabled          = true
  bootstrap_expect = 1
}

client {
  enabled = true

  host_volume "rca-data" {
    path      = "/opt/rca/data"
    read_only = false
  }
}

plugin "docker" {
  config {
    allow_privileged = false
  }
}
EOF

mkdir -p /opt/rca/data /opt/rca/config

# Systemd unit for Nomad
cat > /etc/systemd/system/nomad.service <<'EOF'
[Unit]
Description=Nomad
Documentation=https://www.nomadproject.io/docs
Wants=network-online.target
After=network-online.target

[Service]
ExecStart=/usr/local/bin/nomad agent -config=/etc/nomad.d/
ExecReload=/bin/kill -HUP $MAINPID
KillMode=process
Restart=on-failure
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable nomad
systemctl start nomad

echo "=== VPS bootstrap complete ==="
echo ""
echo "Next steps:"
echo "  1. Copy config/settings.yaml to /opt/rca/config/settings.yaml on the VPS"
echo "  2. Run: ./scripts/deploy.sh"
echo "  3. Register the GitHub webhook: ./scripts/setup_github_webhook.sh"
echo ""
echo "Nomad UI: http://$(curl -s ifconfig.me):4646"
