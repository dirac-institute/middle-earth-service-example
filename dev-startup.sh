#!/bin/bash
# Start the service locally for development on macOS.
#
#   ./dev-startup.sh
#
# There is no /root/VM.set on a laptop, so this runs the containers as you
# (your own uid/gid) under a placeholder account name. The real service
# account only matters on the production VM, where NFS root_squash is in play;
# there, init.sh reads it from VM.set.

set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"

export SVC_USER=dev-svc
export SVC_UID="$(id -u)"
export SVC_GID="$(id -g)"
export SVC_FQDN=localhost
# Apache's logs and logship's state, kept between runs.
export LOG_DIR="$PWD/dev-data/logs"
export LOGSHIP_STATE_DIR="$PWD/dev-data/logship"
mkdir -p "$LOG_DIR" "$LOGSHIP_STATE_DIR"
# logship sends to a local VictoriaLogs (compose.dev.yaml), which takes any
# password.
[ -s dev-data/logship-ingest-password ] || echo dev > dev-data/logship-ingest-password

docker compose -f compose.yaml -f compose.dev.yaml up -d --build
echo
echo "Running at http://localhost:8080/"
echo "Logs, stored as the gadget would store them: http://localhost:9428/select/vmui/"
echo "Stop with: docker compose -f compose.yaml -f compose.dev.yaml down"
