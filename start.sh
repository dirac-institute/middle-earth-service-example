#!/bin/bash
set -e

# Connections from the VM's reverse proxy come from this container's default
# gateway (podman's network gateway), so that's the one address whose
# X-Forwarded-For httpd.conf trusts. /proc/net/route has it in hex, bytes
# reversed.
gw=$(awk '$2 == "00000000" && $3 != "00000000" { print $3; exit }' /proc/net/route)
if [ -n "$gw" ]; then
    REMOTEIP_PROXY=$(printf '%d.%d.%d.%d' "0x${gw:6:2}" "0x${gw:4:2}" "0x${gw:2:2}" "0x${gw:0:2}")
else
    REMOTEIP_PROXY=127.0.0.1
fi
export REMOTEIP_PROXY

gunicorn --bind 127.0.0.1:8000 --workers 2 --chdir /srv/app server:app &

exec httpd-foreground
