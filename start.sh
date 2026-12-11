#!/bin/bash
set -e

# Apache's rotatelogs writes the per-minute log files here, for logship;
# /srv/logs is the host's LOG_DIR (compose.yaml).
mkdir -p /srv/logs/spool

gunicorn --bind 127.0.0.1:8000 --workers 2 --chdir /srv/app server:app &

exec httpd-foreground
