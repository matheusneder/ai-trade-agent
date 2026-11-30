#!/usr/bin/env bash
# Daily encrypted backup of the agent's database to OCI Object Storage (runbook, §4).
# pg_dump runs inside the postgres container and scripts.backup encrypts the archive in
# memory: only the encrypted file reaches the disk, and it is deleted after the upload.
# The VM signs in as an instance principal, so no OCI credential is stored on it.
set -euo pipefail

: "${TA_BACKUP_KEY:?missing: set it in ~/.config/trade-agent-backup.env}"
bucket=${TA_BACKUP_BUCKET:-trade-agent-backups}
export PATH="$HOME/.local/bin:$PATH" OCI_CLI_AUTH=instance_principal

cd "$(dirname "$0")/../.."
container=$(docker compose -f deploy/docker-compose.yml ps -q postgres)
: "${container:?the postgres container is not running}"
name="trade_agent-$(date -u +%Y%m%dT%H%M%SZ).dump.enc"
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT

python3 -m scripts.backup backup --container "$container" --database trade_agent \
  --user trade_agent --archive "$dir/$name"
oci os object put --bucket-name "$bucket" --name "$name" --file "$dir/$name" \
  --no-overwrite --no-multipart >/dev/null
echo "uploaded $name ($(stat -c %s "$dir/$name") bytes) to $bucket"

if [ -n "${TA_BACKUP_HEALTHCHECK_URL:-}" ]; then
  curl -fsS -m 10 --retry 3 -o /dev/null "$TA_BACKUP_HEALTHCHECK_URL"
fi
