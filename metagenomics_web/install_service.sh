#!/bin/bash
set -e
SERVICE=metagenomics
SERVICE_FILE="$(dirname "$0")/${SERVICE}.service"

echo "Installing ${SERVICE} as a system service..."
sudo cp "$SERVICE_FILE" /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable "$SERVICE"
sudo systemctl restart "$SERVICE"

echo ""
echo "Done. The pipeline web server will now start automatically on boot."
echo ""
systemctl status "$SERVICE" --no-pager
