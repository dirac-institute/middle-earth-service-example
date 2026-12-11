"""logship: send this service's Apache logs to the gadget monitor.

Apache writes one access log and one error log per UTC day into LOG_DIR
(apache/httpd.conf). Every few seconds this program reads the lines added
since last time, turns each into one JSON record, and POSTs them in one
request to the gadget monitor (dirac-institute/middle-earth-gadget-monitor),
which stores them for its traffic reports, Grafana and its MCP server. The
record format is that repo's "interface contract v1", at the end of its
LOGS.md. See README.md in this folder for how to add logship to a service.

How it stays simple:

  The log files are the buffer. For each file we remember one number: how
  many bytes of it the gadget has accepted (OFFSETS_FILE). A batch is sent,
  and only when the gadget answers 2xx does the number move forward. If the
  gadget is down, or this container restarts, nothing is lost: we carry on
  from the saved number. If we stop between the 2xx and saving the number,
  that one batch is sent twice, which the contract allows.

  Files older than KEEP_DAYS are deleted, sent or not, so the disk is bounded.

Two commands: `run` (the default) loops for ever; `check` sends one test
record and says whether the gadget accepted it.

Standard library only, and nothing in here is specific to one service.
"""

import base64
import gzip
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

URL = os.environ.get("LOGSHIP_URL", "https://gadget.astro.washington.edu/insert/jsonline")
# This service's name in the gadget monitor's config/service_vms.toml. Also
# the user name the gadget knows us by.
SERVICE = os.environ.get("LOGSHIP_SERVICE", "")
VM = os.environ.get("LOGSHIP_VM", "")
LOG_DIR = Path(os.environ.get("LOGSHIP_LOG_DIR", "/srv/logs"))
PASSWORD_FILE = Path(os.environ.get("LOGSHIP_PASSWORD_FILE", "/run/secrets/logship-ingest-password"))
KEEP_DAYS = int(os.environ.get("LOGSHIP_KEEP_DAYS", "30"))
# Seconds between looks at the log files. The contract asks for 10 or less.
INTERVAL = float(os.environ.get("LOGSHIP_INTERVAL", "10"))

OFFSETS_FILE = "logship-offsets.json"  # in LOG_DIR
# One request carries at most this much log. A record is the line plus its
# parsed fields, about three times the line's size, so 1 MiB of lines stays
# under the 4 MiB the contract allows per request.
MAX_BATCH_BYTES = 1024 * 1024
MAX_BATCH_LINES = 5000
MAX_LINE_BYTES = 16 * 1024  # longer lines are dropped, never cut short
MAX_BACKOFF = 300  # seconds; the longest wait between retries

log = logging.getLogger("logship")


# ── One log line in, one record out ────────────────────────────────────────

# Apache's combined format with %a, as apache/httpd.conf writes it:
#   203.0.113.7 - - [10/Dec/2026:12:00:00 +0000] "GET /x HTTP/1.1" 200 512 "-" "curl/8.5"
# Apache writes a quote inside a quoted field as \" so those fields are
# "anything but a quote or backslash, or a backslash and one character".
QUOTED = r'"((?:[^"\\]|\\.)*)"'
ACCESS_LINE = re.compile(
    r'(\S+) \S+ (\S+) \[([^\]]+)\] ' + QUOTED + r' (\d{3}) (\S+) ' + QUOTED + " " + QUOTED)
# Apache 2.4's default error log format:
#   [Wed Dec 10 12:00:00.123456 2026] [core:error] [pid 12:tid 34] message
# The module (before the colon) is empty for some messages.
ERROR_LINE = re.compile(r'\[([^\]]+)\] \[([^:\]]*):([^\]]+)\] ')


def parse_access(line):
    """The contract's fields for an access log line. ValueError if it isn't one."""
    match = ACCESS_LINE.fullmatch(line)
    if not match:
        raise ValueError("not combined format")
    client_ip, user, when, request, status, size, referrer, user_agent = match.groups()
    fields = {
        "timestamp": datetime.strptime(when, "%d/%b/%Y:%H:%M:%S %z").isoformat(),
        "client_ip": client_ip,
        "status": int(status),
    }
    # A normal request is "GET /path HTTP/1.1". Apache logs "-" for a
    # connection that sent nothing (status 408); those have no such fields.
    parts = request.split(" ")
    if len(parts) == 3:
        fields["method"], fields["path"], fields["protocol"] = parts
    # Apache writes "-" for "no value". The contract says to leave those out.
    if size != "-":
        fields["bytes"] = int(size)
    for name, value in (("referrer", referrer), ("user_agent", user_agent), ("user", user)):
        if value != "-":
            fields[name] = value
    return fields


def parse_error(line):
    """The contract's fields for an error log line. ValueError if it isn't one."""
    match = ERROR_LINE.match(line)
    if not match:
        raise ValueError("not Apache's error format")
    when, module, level = match.groups()
    # The time has no zone. The containers run in UTC (the contract, C7).
    when = datetime.strptime(when, "%a %b %d %H:%M:%S.%f %Y").replace(tzinfo=timezone.utc)
    fields = {"timestamp": when.isoformat(), "level": level}
    if module:
        fields["module"] = module
    return fields


PARSERS = {"access": parse_access, "error": parse_error}


def make_record(line, logtype, log_file, source="live"):
    """The record the gadget stores for one log line."""
    try:
        fields = PARSERS[logtype](line)
    except ValueError as err:
        # Still sent, so nothing goes missing: stamped with the time we read
        # it, and marked so reports can leave it out (the contract, C6).
        fields = {"timestamp": datetime.now(timezone.utc).isoformat(), "parse_error": str(err)}
    return {"message": line, "service": SERVICE, "vm": VM, "logtype": logtype,
            "source": source, "log_file": log_file, **fields}


# ── Sending ────────────────────────────────────────────────────────────────

# The ingest password, once read. The file is on shire (NFS), the log files
# are on the VM's own disk: keeping the password in memory means trouble on
# shire can't stop a running logship from sending.
password = None


def post(records):
    """Send records to the gadget in one request. Raises OSError if it didn't take them."""
    global password
    if password is None:
        # A missing file raises OSError, like any failed send: logged, retried.
        password = PASSWORD_FILE.read_text().strip()
    login = base64.b64encode(f"{SERVICE}:{password}".encode()).decode()
    # One JSON object per line, gzipped.
    body = gzip.compress("".join(json.dumps(r) + "\n" for r in records).encode())
    request = urllib.request.Request(URL, data=body, method="POST", headers={
        "Authorization": f"Basic {login}",
        "Content-Type": "application/x-ndjson",
        "Content-Encoding": "gzip",
    })
    # Any answer that isn't 2xx raises urllib.error.HTTPError, an OSError.
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            response.read()
    except urllib.error.HTTPError as err:
        if err.code == 401:
            # Refused: the password may have been replaced. Read the file
            # again on the next try.
            password = None
        raise


# ── Reading the log files ──────────────────────────────────────────────────

def read_batch(path, offset):
    """New whole lines of a log file, starting at byte `offset`.

    Returns (lines, new offset, whether more is waiting). A last line that
    Apache hasn't finished writing is left for next time.
    """
    with open(path, "rb") as f:
        f.seek(offset)
        chunk = f.read(MAX_BATCH_BYTES)
    lines = chunk.split(b"\n")
    lines.pop()  # what follows the last newline: nothing, or an unfinished line
    if not lines and len(chunk) == MAX_BATCH_BYTES:
        # No newline in a whole batch's worth: not a log line. Step over it
        # so it can't block the file for ever.
        log.warning("skipped %d bytes with no line end in %s", len(chunk), path.name)
        return [], offset + len(chunk), True
    lines = lines[:MAX_BATCH_LINES]
    read = sum(len(line) + 1 for line in lines)
    more = len(lines) == MAX_BATCH_LINES or len(chunk) == MAX_BATCH_BYTES
    return [line.decode("utf-8", "replace") for line in lines], offset + read, more


def load_offsets(log_dir):
    """{file name: bytes of it already accepted by the gadget}."""
    try:
        return json.loads((log_dir / OFFSETS_FILE).read_text())
    except FileNotFoundError:
        return {}


def save_offsets(log_dir, offsets):
    # Written beside the real file and renamed over it, so a crash can't
    # leave half a file.
    tmp = log_dir / (OFFSETS_FILE + ".tmp")
    tmp.write_text(json.dumps(offsets, indent=1, sort_keys=True))
    tmp.replace(log_dir / OFFSETS_FILE)


def log_files(log_dir):
    """Apache's day files, oldest first: (path, "access" or "error", "YYYY-MM-DD")."""
    found = []
    for path in sorted(log_dir.glob("*.*.log")):
        logtype, day, _ = path.name.split(".", 2)
        if logtype in PARSERS:
            found.append((path, logtype, day))
    return found


def ship(log_dir, offsets, send=post):
    """Send what is new in every log file, one batch per file.

    Moves `offsets` forward and saves them after each batch the gadget
    accepts. Returns True if a file has more waiting than fitted in a batch.
    Raises OSError when a send fails; `offsets` then still describes exactly
    what the gadget has.
    """
    more_waiting = False
    for path, logtype, _ in log_files(log_dir):
        start = offsets.get(path.name, 0)
        lines, end, more = read_batch(path, start)
        if end == start:
            continue
        sendable = [line for line in lines if len(line.encode()) <= MAX_LINE_BYTES]
        if len(sendable) < len(lines):
            log.warning("dropped %d line(s) over 16 KiB from %s",
                        len(lines) - len(sendable), path.name)
        records = [make_record(line, logtype, path.name) for line in sendable]
        if records:
            send(records)
        offsets[path.name] = end
        save_offsets(log_dir, offsets)
        log.debug("sent %d record(s) from %s", len(records), path.name)
        more_waiting = more_waiting or more
    return more_waiting


def prune(log_dir, offsets, today=None):
    """Delete day files older than KEEP_DAYS, and forget files that are gone."""
    today = today or datetime.now(timezone.utc).date()
    oldest_kept = (today - timedelta(days=KEEP_DAYS)).isoformat()
    kept = set()
    for path, _, day in log_files(log_dir):
        if day < oldest_kept:  # ISO dates sort as text
            path.unlink()
            log.info("deleted %s (older than %d days)", path.name, KEEP_DAYS)
        else:
            kept.add(path.name)
    for name in set(offsets) - kept:
        del offsets[name]


# ── Commands ───────────────────────────────────────────────────────────────

def run():
    """Ship for ever. A failed send is retried, waiting longer each time."""
    log.info("shipping %s to %s as service %r", LOG_DIR, URL, SERVICE)
    offsets = load_offsets(LOG_DIR)
    wait = INTERVAL
    failing = False
    while True:
        try:
            prune(LOG_DIR, offsets)
            more_waiting = ship(LOG_DIR, offsets)
        except OSError as err:
            # Gadget down, wrong password, no password file, disk trouble.
            # Nothing is lost: the offsets haven't moved.
            log.error("not sent, retrying in %.0f s: %s", wait, err)
            failing = True
            time.sleep(wait)
            wait = min(wait * 2, MAX_BACKOFF)
            continue
        if failing:
            log.info("sending again")
        failing = False
        wait = INTERVAL
        # Behind (after an outage, or a burst)? Send the next batch at once.
        if not more_waiting:
            time.sleep(INTERVAL)


def check():
    """Send one test record. The gadget keeps it out of its traffic reports."""
    now = datetime.now(timezone.utc)
    line = (f'192.0.2.1 - - [{now:%d/%b/%Y:%H:%M:%S} +0000] '
            '"GET /logship-check HTTP/1.1" 200 0 "-" "logship-check"')
    try:
        post([make_record(line, "access", "check", source="test")])
    except OSError as err:
        sys.exit(f"FAILED: {URL} did not accept a record from service {SERVICE!r}: {err}")
    print(f"OK: {URL} accepted a test record from service {SERVICE!r}")


def main():
    logging.basicConfig(level=os.environ.get("LOGSHIP_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s")
    command = sys.argv[1] if len(sys.argv) > 1 else "run"
    if command not in ("run", "check"):
        sys.exit("usage: logship.py [run|check]")
    if not SERVICE or not VM:
        sys.exit("LOGSHIP_SERVICE and LOGSHIP_VM must be set (see logship/README.md)")
    check() if command == "check" else run()


if __name__ == "__main__":
    main()
