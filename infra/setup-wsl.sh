#!/usr/bin/env bash
set -euo pipefail

echo "[1/4] Updating apt and installing prerequisites..."
sudo apt-get update -y
sudo apt-get install -y ca-certificates curl gnupg

echo "[2/4] Installing Docker Engine (lightweight, no Docker Desktop required)..."
curl -fsSL https://get.docker.com | sh

echo "[3/4] Adding $USER to docker group and enabling service..."
sudo usermod -aG docker "$USER"
sudo systemctl enable --now docker || sudo service docker start

echo "[4/4] Creating default OpenSandbox config at ~/.sandbox.toml..."
if [ ! -f "$HOME/.sandbox.toml" ]; then
  cat > "$HOME/.sandbox.toml" <<'EOF'
[server]
host = "0.0.0.0"
port = 8090

[runtime]
type = "docker"
EOF
fi

echo ""
echo "Done! Close and reopen Ubuntu (or run 'newgrp docker'), then run:"
echo "  cd '/mnt/c/Coding Platfrom/infra' && docker compose up -d"
