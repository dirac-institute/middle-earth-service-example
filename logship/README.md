# logship

Sends a service's Apache logs to the DiRAC gadget monitor
([middle-earth-gadget-monitor](https://github.com/dirac-institute/middle-earth-gadget-monitor)),
which keeps them for a year and shows them as traffic reports
(`https://gadget.astro.washington.edu/reports/`), in Grafana, and to AI
assistants through its MCP server.

It is one Python file, `logship.py`, standard library only. The same folder
works for every service: copy it unchanged.

## How it works

```
Apache (your container)                     logship                 gadget monitor
  writes access.2026-12-10.log   ──read──▶  new lines → records  ──POST──▶  stores them
         error.2026-12-10.log               every 10 seconds
         in LOG_DIR on the VM
```

1. **Apache writes one access log and one error log per UTC day** into a
   directory on the VM (`LOG_DIR`, `/var/log/<service account>/apache`), with
   the real client's address on each access line. `apache/httpd.conf` in this
   repo has the lines that do it.
2. **Every 10 seconds logship reads what was added** to those files, turns
   each line into one JSON record (the line itself, plus its parts: client
   address, path, status and so on), and sends them all in one gzipped
   request to `https://gadget.astro.washington.edu/insert/jsonline`.
3. **It remembers how far it got.** `LOG_DIR/logship-offsets.json` holds one
   number per file: how many bytes of it the gadget has accepted. The number
   moves forward only when the gadget says yes.

That third point is all the reliability there is, and all that's needed. If
the gadget is down, logship retries (after 10 s, then 20, 40 ... up to 5
minutes) and the lines wait in Apache's own files. If logship or the VM
restarts, it carries on from the saved numbers. Nothing is lost, and a line
is sent twice only if logship is stopped in the instant between the gadget
accepting a batch and the number being saved.

After an outage it catches up at once, 5,000 lines per request, without
waiting 10 seconds between requests.

**Disk use is bounded:** logship deletes day files older than 30 days
(`LOGSHIP_KEEP_DAYS`), whether or not they were sent.

## Adding it to a service

1. Copy this folder into the service's repo, unchanged.

2. Make Apache write the day files. Copy the `LoadModule remoteip_module`,
   `RemoteIP...`, `LogFormat`, `CustomLog` and `ErrorLog` lines from this
   repo's `apache/httpd.conf`, and the lines that set `REMOTEIP_PROXY` from
   `start.sh` (they must run before Apache starts). The log format is fixed
   by the gadget monitor (it parses the lines for its reports), so don't
   change it.

3. Have `init.sh` create `LOG_DIR` and write it to `.env` (copy the "Log
   directory" section from this repo's `init.sh`).

4. Mount `LOG_DIR` into the Apache container at `/srv/logs`, and add logship
   to `compose.yaml`:

   ```yaml
     logship:
       extends:
         file: logship/compose.yaml
         service: logship
       build: logship
       container_name: myservice-logship
       environment:
         # This service's `name` in the gadget monitor's config/service_vms.toml.
         LOGSHIP_SERVICE: myservice
       volumes:
         - "/service/shire/myservice/secrets:/run/secrets:ro"
       labels:
         idac.service: myservice-logship
   ```

A service with more than one Apache (a proxy in front of several app
containers, say) should log from **one** of them, the one every request
passes through. Otherwise each request is counted twice.

## Registering with the gadget

The gadget monitor only accepts logs from services it has a password for.

1. Ask the gadget monitor's admin for ingest credentials for your service
   name. They run `tools/logs_ingest_user.sh add <service>` there, which
   prints a password once.
2. They pass it to you out of band: never in git, a PR, an issue or Slack.
3. Put it on shire, as the service account (see `SECRETS.md` for
   `root_squash`):

   ```bash
   sudo -u $SVC_USER install -m 0600 /dev/stdin \
       /service/shire/<service>/secrets/logship-ingest-password
   # paste the password, Enter, Ctrl-D
   ```

4. Start (or restart) logship and check:

   ```bash
   podman compose up -d --build
   podman compose run --rm -T logship check
   # OK: https://gadget.astro.washington.edu/insert/jsonline accepted a test record from service 'myservice'
   ```

   `check` sends one record marked as a test, which the gadget keeps out of
   its traffic reports.

Until the password file exists, the `logship` container can't send: it logs
the error and retries. The rest of the service is unaffected, and nothing is
lost if the password arrives within 30 days.

logship reads the password once and keeps it in memory, so a running logship
keeps sending if shire is unavailable. If the gadget refuses the password
(401), it reads the file again, so a replaced password needs no restart.

## When something is wrong

```bash
podman logs --tail 20 myservice-logship
```

| It says | Meaning |
|---|---|
| `not sent, retrying in N s: HTTP Error 401` | Wrong password, or the gadget has no user for this service name. |
| `not sent ... No such file or directory: '/run/secrets/logship-ingest-password'` | The password isn't on shire yet, or shire isn't mounted. |
| `not sent ... Connection refused` / `timed out` / `HTTP Error 502` | The gadget monitor is down or unreachable. Nothing to do here: logship catches up when it's back. |
| `sending again` | A failure is over. |
| `dropped N line(s) over 16 KiB` | The gadget refuses lines that long. They stay in the day file. |
| Nothing after `shipping /srv/logs ...` | Normal. It only speaks when something goes wrong. Set `LOGSHIP_LOG_LEVEL=DEBUG` to see every batch. |

No lines arriving at all? Look in `LOG_DIR` on the VM: there should be an
`access.<today>.log` that grows when you request a page. If there isn't, the
problem is in the Apache configuration, not logship.

To send everything again from the start, stop logship and delete
`LOG_DIR/logship-offsets.json`. The gadget will then hold each line twice.

## What a record looks like

One per log line. The format is the gadget monitor's **interface contract
v1** (the end of its `LOGS.md`); it can't be changed on this side alone.

```json
{"message": "203.0.113.7 - - [10/Dec/2026:12:00:00 +0000] \"GET /api/hello HTTP/1.1\" 200 59 \"-\" \"curl/8.5\"",
 "service": "example", "vm": "example.astro.washington.edu",
 "logtype": "access", "source": "live", "log_file": "access.2026-12-10.log",
 "timestamp": "2026-12-10T12:00:00+00:00", "client_ip": "203.0.113.7", "status": 200,
 "method": "GET", "path": "/api/hello", "protocol": "HTTP/1.1", "bytes": 59, "user_agent": "curl/8.5"}
```

Error log lines carry `level` and `module` instead of the request fields. A
line logship can't parse is still sent, with `parse_error` and the time it
was read.

**These records contain client IP addresses.** Don't paste log lines or
records into issues, PRs or commit messages.

## Settings

Environment variables. Only `LOGSHIP_SERVICE` is set per service; the
defaults for the rest are what the gadget monitor expects.

| Variable | Default | |
|---|---|---|
| `LOGSHIP_SERVICE` | (required) | The service's name at the gadget monitor |
| `LOGSHIP_VM` | (required; `SVC_FQDN` in `compose.yaml`) | This VM's name, stored on each record |
| `LOGSHIP_URL` | `https://gadget.astro.washington.edu/insert/jsonline` | Where to send |
| `LOGSHIP_KEEP_DAYS` | `30` | Day files older than this are deleted |
| `LOGSHIP_INTERVAL` | `10` | Seconds between looks at the log files |
| `LOGSHIP_LOG_LEVEL` | `INFO` | `DEBUG` logs every batch |
| `LOGSHIP_LOG_DIR` | `/srv/logs` | Where the day files are mounted |
| `LOGSHIP_PASSWORD_FILE` | `/run/secrets/logship-ingest-password` | |

## Testing

```bash
python3 -m unittest discover logship -v
```

The tests need nothing but Python. They cover the line parsing, reading and
resuming files, retry after a failed send, and the request itself against a
local stand-in for the gadget.

`./dev-startup.sh` runs the whole thing on a laptop, with a local VictoriaLogs
in place of the gadget monitor; browse what it stored at
`http://localhost:9428/select/vmui/`.

## What it doesn't do

- **Old logs.** It ships what Apache writes from now on. Loading a legacy
  service's old log files into the gadget monitor is a separate, one-off job.
- **More than Apache.** It knows Apache's access and error formats and
  nothing else.
