#!/bin/bash
set -e

# Which address may tell Apache who the real client is (apache/httpd.conf,
# RemoteIPInternalProxy). Requests come from the VM's reverse proxy, and the
# container sees them arrive from its network's gateway, so that one address
# is trusted and no other. Podman picks the network's addresses, so look the
# gateway up here.
#
# /proc/net/route lists this container's routes. The default route is the
# line whose destination (column 2) is 00000000; its gateway is column 3, as
# hex with the four bytes in reverse order: 0100590A is 10.89.0.1.
gateway=$(awk '$2 == "00000000" && $3 != "00000000" { print $3; exit }' /proc/net/route)
if [ -n "$gateway" ]; then
    REMOTEIP_PROXY=$(printf '%d.%d.%d.%d' "0x${gateway:6:2}" "0x${gateway:4:2}" \
                                          "0x${gateway:2:2}" "0x${gateway:0:2}")
else
    # No default route (host networking, say): requests come from the VM itself.
    REMOTEIP_PROXY=127.0.0.1
fi
export REMOTEIP_PROXY
echo "start.sh: trusting X-Forwarded-For from $REMOTEIP_PROXY"

gunicorn --bind 127.0.0.1:8000 --workers 2 --chdir /srv/app server:app &

exec httpd-foreground
