"""Send this service's Apache logs to the gadget monitor.

Apache writes one file per minute into LOG_DIR/spool (logship-apache.conf).
Every 30 seconds this posts each finished minute file to the gadget monitor,
oldest first, and on success appends it to a daily archive in LOG_DIR and
deletes it. A failed post leaves the file where it is, to be tried again next
time, so nothing is lost while the gadget is away and the spool directory is
the only state.

    python3 logship.py          run for ever (the container's command)
    python3 logship.py check    send one test record, say whether it arrived

See README.md in this folder.
"""

import base64
import glob
import gzip
import json
import os
import sys
import time
import urllib.error
import urllib.request

URL = os.environ.get("LOGSHIP_URL", "https://gadget.astro.washington.edu/insert/jsonline")
SERVICE = os.environ["LOGSHIP_SERVICE"]
VM = os.environ["LOGSHIP_VM"]
PASSWORD_FILE = os.environ.get("LOGSHIP_PASSWORD_FILE", "/secrets/logship-ingest-password")
LOG_DIR = os.environ.get("LOG_DIR", "/srv/logs")
KEEP_DAYS = int(os.environ.get("LOGSHIP_KEEP_DAYS", "30"))
SPOOL = os.path.join(LOG_DIR, "spool")

# The tab-separated fields Apache writes, in order (logship-apache.conf).
# The names are the gadget monitor's record fields (its LOGS.md, contract C5).
ACCESS_FIELDS = ["timestamp", "client_ip", "user", "request", "status", "bytes",
                 "referrer", "user_agent", "message"]
ERROR_FIELDS = ["timestamp", "level", "module", "client_ip", "message"]


def log(msg):
    print(msg, flush=True)


def to_record(line, logtype, file_name):
    """One log line as the record the gadget stores."""
    fields = ACCESS_FIELDS if logtype == "access" else ERROR_FIELDS
    # maxsplit: should a message ever hold a real tab, it stays in the message
    values = line.split("\t", len(fields) - 1)
    if len(values) == len(fields):
        # Apache writes "-" for "no value"; the gadget wants those left out.
        record = {k: v for k, v in zip(fields, values) if v != "-"}
        if logtype == "access":
            record["status"] = int(record["status"])
            record["bytes"] = int(record["bytes"])
            # "GET /path HTTP/1.1". Junk (a TLS hello sent to port 80, say)
            # isn't three words; it then has no method, path or protocol.
            words = record.pop("request", "").split(" ")
            if len(words) == 3:
                record.update(method=words[0], path=words[1], protocol=words[2])
        else:
            # "2026-12-11 09:46:37.014400" (UTC) to RFC 3339
            record["timestamp"] = record["timestamp"].replace(" ", "T") + "Z"
            # The error log's %a is "address:port"; keep the address.
            if "client_ip" in record:
                record["client_ip"] = record["client_ip"].rsplit(":", 1)[0]
    else:
        # Not written by our LogFormat (a line from before a format change,
        # say). Send it anyway, as the gadget's contract asks (C6).
        record = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                  "message": line, "parse_error": f"{len(values)} fields, expected {len(fields)}"}
    record.update(service=SERVICE, logtype=logtype, source="live", vm=VM, log_file=file_name)
    return record


def post(records):
    """POST records to the gadget; True if it accepted them."""
    body = gzip.compress("".join(json.dumps(r) + "\n" for r in records).encode())
    try:
        with open(PASSWORD_FILE) as f:
            password = f.read().strip()
    except OSError as e:
        log(f"can't read the ingest password: {e}")
        return False
    auth = base64.b64encode(f"{SERVICE}:{password}".encode()).decode()
    request = urllib.request.Request(URL, data=body, method="POST", headers={
        "Authorization": "Basic " + auth,
        "Content-Type": "application/x-ndjson",
        "Content-Encoding": "gzip",
    })
    try:
        with urllib.request.urlopen(request, timeout=60):
            return True
    except urllib.error.HTTPError as e:
        hint = " (wrong service name or password?)" if e.code == 401 else ""
        log(f"gadget answered {e.code} {e.reason}{hint}")
    except OSError as e:
        log(f"can't reach the gadget: {e}")
    return False


def finished(path):
    """True once Apache has moved on from this minute's file."""
    # Names end in the minute, e.g. access.2026-12-11.0946. Wait 5 s past
    # the minute, for a line Apache was still writing as the minute turned.
    logtype = os.path.basename(path).split(".")[0]
    current = logtype + time.strftime(".%Y-%m-%d.%H%M", time.gmtime(time.time() - 5))
    return os.path.basename(path) < current


def ship(path):
    """Send one minute file; on success archive it. True if done."""
    name = os.path.basename(path)
    logtype = name.split(".")[0]
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()
    records = [to_record(line, logtype, name) for line in lines if line]
    if records and not post(records):
        return False
    # access.2026-12-11.0946 goes on the end of access.2026-12-11.log
    archive = os.path.join(LOG_DIR, name.rsplit(".", 1)[0] + ".log")
    with open(path, "rb") as src, open(archive, "ab") as dst:
        dst.write(src.read())
    os.remove(path)
    return True


def prune():
    """Delete daily archives older than KEEP_DAYS."""
    cutoff = time.time() - KEEP_DAYS * 86400
    for path in glob.glob(os.path.join(LOG_DIR, "*.log")):
        if os.path.getmtime(path) < cutoff:
            os.remove(path)
            log(f"deleted {path}, older than {KEEP_DAYS} days")


def run():
    log(f"logship: sending {SPOOL} to {URL} as {SERVICE}")
    while True:
        # Oldest first within each log; stop at the first failure and try
        # again next round, so files go in order and a down gadget gets one
        # attempt every 30 s.
        paths = glob.glob(os.path.join(SPOOL, "access.*")) + glob.glob(os.path.join(SPOOL, "error.*"))
        for path in sorted(paths):
            if finished(path) and not ship(path):
                break
        prune()
        time.sleep(30)


def check():
    """Send one test record (the gadget's contract C11)."""
    now = time.gmtime()
    record = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", now),
        "message": time.strftime('192.0.2.1 - - [%d/%b/%Y:%H:%M:%S +0000] '
                                 '"GET /logship-check HTTP/1.1" 200 0 "-" "logship-check"', now),
        "client_ip": "192.0.2.1", "method": "GET", "path": "/logship-check",
        "protocol": "HTTP/1.1", "status": 200, "bytes": 0, "user_agent": "logship-check",
        "service": SERVICE, "logtype": "access", "source": "test", "vm": VM, "log_file": "check",
    }
    if not post([record]):
        sys.exit(1)
    log(f"OK: sent a test record. On the gadget: _time:15m service:{SERVICE} source:test")


if __name__ == "__main__":
    check() if sys.argv[1:] == ["check"] else run()
