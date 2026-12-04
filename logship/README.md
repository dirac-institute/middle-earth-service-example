# logship

A small container that sends a service VM's Apache logs to the DiRAC gadget
monitor
([middle-earth-gadget-monitor](https://github.com/dirac-institute/middle-earth-gadget-monitor)),
where they are kept in VictoriaLogs for a year, made into a traffic report per
service, and can be queried from Grafana. It runs
[Vector](https://vector.dev), follows the day files Apache writes, turns each
line into one record and posts them to the gadget.

The VM's own files stay the record of truth: logship only reads them, and
deletes them after 30 days.

Nothing in this folder is specific to a service. The same folder goes into
every service repo that follows
[middle-earth-service-example](https://github.com/dirac-institute/middle-earth-service-example),
unchanged. The format of what it sends is the gadget's **interface contract
v1**, at the end of the gadget monitor's `LOGS.md`; references like "C5"
below are to its sections.

## Adding it to a service

1. Copy this folder to the top level of the service's repo, as `logship/`.
2. Make Apache write the logs logship reads, as this repo does (see the
   `git log` of `apache/httpd.conf`, `Dockerfile`, `start.sh` and `init.sh`):
   - `apache/httpd.conf`: `mod_remoteip`, the `combined_remoteip` format, and
     `rotatelogs` writing `/srv/logs/access.%Y-%m-%d.log` and
     `error.%Y-%m-%d.log`. Copy those lines as they are: the format is part of
     the contract (C7).
   - `Dockerfile`: comment out the image's own `CustomLog`, so there is one
     access log.
   - `start.sh`: set `REMOTEIP_PROXY` (the address the VM's reverse proxy
     connects from) before starting Apache.
   - `init.sh`: create `LOG_DIR` and `LOGSHIP_STATE_DIR` and write them to
     `.env`.
   - `compose.yaml`: mount `${LOG_DIR}` into the app at `/srv/logs` with `:z`.
3. Add this to the `services:` in its `compose.yaml`, with the service's own
   name, which must be its `name` in the gadget monitor's
   `config/service_vms.toml`:

   ```yaml
     # Ships Apache's logs to the gadget monitor (logship/README.md).
     logship:
       extends:
         file: logship/compose.yaml
         service: logship
       build: logship
       container_name: myservice-logship
       environment:
         LOGSHIP_SERVICE: myservice
       volumes:
         - "/service/shire/myservice/secrets/logship-ingest-password:/run/secrets/logship-ingest-password:ro"
   ```

   Add the service's own `labels:` there too, if its other containers have
   them. podman-compose merges `environment` and `volumes` with those in
   `logship/compose.yaml`.
4. Register the service with the gadget (below), then deploy as usual
   (`sudo ./init.sh`, `podman compose up -d --build`) and run the check.

## Registering a service

The gadget only takes records from services it has a password for (C10).

1. Ask the gadget admin for ingest credentials for your service's name.
2. The admin sends you a password out of band. Never put it in git, a PR or
   an issue.
3. Save it on shire as the service account, readable only by it:

   ```bash
   source .env
   sudo -u $SVC_USER sh -c 'umask 077; cat > /service/shire/myservice/secrets/logship-ingest-password'
   # paste the password, then Ctrl-D
   ```

4. Deploy, then send a test record (C11):

   ```bash
   podman compose run --rm -T logship check
   # logship: check OK: sent one test record as myservice to https://...
   ```

5. Tell the admin, who can find it on the gadget with
   `_time:15m service:myservice source:test`. Nothing else needs setting up:
   the reports and queries pick up a new service by themselves.

## Backfill: sending old logs

Logs from before logship (a legacy server's `access_log*` files) go through
the same image, mapping and password, read from stdin and marked
`source: legacy`. Copy the files to a scratch directory first, never into
`LOG_DIR`, and try a dry run:

```bash
zcat /scratch/legacy/access_log*.gz | \
  podman compose run --rm -T logship backfill --name legacy-host-access --dry-run
```

| Option | Values | |
|---|---|---|
| `--name` | letters, digits, `.`, `_`, `-` | Required. Sent as `log_file`, so this backfill can be found again |
| `--format` | `combined` (default) or `common` | `common` lines get ` "-" "-"` appended, so they read as combined (C7) |
| `--logtype` | `access` (default) or `error` | Which Apache log the lines are from |
| `--dry-run` | | Read and map everything, send nothing, print five records |

It ends with a summary: lines read, records sent, lines rejected by reason,
the earliest and latest time, and how many records are older than 365 days
(the gadget drops those, C9). Lines it can't parse or whose time it can't read
are rejected rather than sent at "now" (C6), as are lines over 16 KiB. The
rejected lines are kept in `LOGSHIP_STATE_DIR/backfill/<name>-<time>/` on the
VM, with Vector's log of the run.

The exit status is 1 if anything was refused (a wrong password, a batch the
gadget wouldn't take) or the gadget couldn't be reached for about 25 minutes.
The summary then counts records that were not stored.

**A backfill isn't idempotent.** Running the same files twice stores them
twice, and only the gadget admin can delete records. Keep each run's summary
in the service's deploy notes. Backfilled records are queryable at once and
show in the traffic report after the gadget's nightly rebuild.

## How it works

`entrypoint.sh` picks the mode from its first argument; Vector does the rest.

| File | |
|---|---|
| `vector/common.yaml` | The record mapping (`to_record`), shared by every mode, and its unit tests |
| `vector/run.yaml` | `run`: follows `/srv/logs/{access,error}.*.log` and sends to the gadget |
| `vector/backfill.yaml`, `backfill-send.yaml`, `backfill-dry.yaml` | `backfill` and `check`: lines from stdin, sent once (or, dry, written out) |
| `vector/test.yaml` | Just enough around `common.yaml` for `vector test` |

**One record per line (C5).** The record is the line exactly as Apache wrote
it (`message`), its time, the service, VM, log type and file name, and the
parsed fields: client address, method, path, protocol, status, bytes, referrer,
user agent and user for access lines; level and module for error lines.
Fields Apache logged as `-` are left out. Quoted fields are kept as Apache
escaped them. A live line that can't be parsed is still sent, at the time it
was read, with `parse_error` saying why (C6). Lines over 16 KiB are dropped
with a warning in `podman logs`.

**Delivery (C8).** Records go in gzipped batches of at most 4 MiB or 10,000
records, at least every 10 s; a line normally shows on the gadget within
about 20 s. While the gadget can't be reached, or answers 401, 429 or 5xx,
batches wait in a 1 GiB disk buffer in `LOGSHIP_STATE_DIR` and are retried,
backing off to every 5 minutes, for ever. Once the buffer is full logship
stops reading the files and catches up from them later. Vector's checkpoints
(also in `LOGSHIP_STATE_DIR`) mean a restart neither skips nor repeats a line.
A retry after a timeout can still send a batch twice: delivery is
at-least-once.

**Pruning.** Once an hour, `access.*.log` and `error.*.log` files in
`/srv/logs` that haven't been written for `LOGSHIP_KEEP_DAYS` days are
deleted. A file older than that has long been sent, unless the gadget has
been unreachable for that long; then the gap can only be filled from a copy.

**The password** is read by Vector itself from
`/run/secrets/logship-ingest-password` (its `directory` secrets backend), so
it isn't in the environment, on a command line or in an image layer.

### What the compose settings are for

These are in `compose.yaml` here.

- **`LOGSHIP_URL`** is the gadget's front door (C1). It's the same for every
  service; `compose.dev.yaml` points it at a local VictoriaLogs instead.
- **`LOGSHIP_VM`** is the VM's FQDN (`SVC_FQDN`), sent as `vm` with every
  record.
- **`${LOG_DIR}:/srv/logs:z`**, read-write so old files can be pruned.
  Lowercase `:z` because the app mounts it too.
- **`${LOGSHIP_STATE_DIR}:/var/lib/logship:Z`**: checkpoints, the disk
  buffer and backfill summaries. Only logship uses it.
- **`user`**: it needs no privileges and runs as the service account, which
  owns both directories and can read the password on shire.
- **`TZ: UTC`**, as the app: the contract assumes it (C7).
- **`build`** and **`container_name`** are in the service's own
  `compose.yaml`, for the podman-compose reason in `monitoring/README.md`.

## Settings

Environment variables:

| Variable | Default | |
|---|---|---|
| `LOGSHIP_SERVICE` | (none; required) | The service's name (C5): `^[a-z][a-z0-9-]{0,39}$`, its `name` in the gadget's `config/service_vms.toml` |
| `LOGSHIP_URL` | `https://gadget.astro.washington.edu/insert/jsonline` | Where to send |
| `LOGSHIP_VM` | `SVC_FQDN` | Sent as `vm` |
| `LOGSHIP_KEEP_DAYS` | `30` | Days to keep Apache's files |

## Troubleshooting

- **Nothing arrives on the gadget:** `podman logs <service>-logship`. A wrong
  password shows as `Retrying after response. reason=Custom retry strategy:
  Unauthorized`, retried every few minutes; fix the file on shire and
  restart logship, and the buffered lines go out.
- **Every `client_ip` is the same private address:** the VM's reverse proxy
  isn't sending `X-Forwarded-For`, or connects from somewhere other than the
  container's gateway. `start.sh` logs nothing about it; check
  `podman exec <service>-app cat /proc/net/route` against the address in the
  access log.
- **`check` fails at once:** the password file is missing or empty, or the
  gadget refused it (401). `check` gives up after two retries.
- **logship restarts every few seconds, saying the password "is missing,
  empty or not a file":** it was deployed before the password was saved.
  podman-compose makes a missing bind-mount source into an empty directory
  where it can (root can't write to shire). Remove that directory as the
  service account, save the password, and `podman compose up -d logship`.

## Testing

The mapping's unit tests, inside the image:

```bash
podman compose run --rm -T logship test
```

Locally, `./dev-startup.sh` runs the app and logship with a VictoriaLogs that
stores records as the gadget does; browse them at
`http://localhost:9428/select/vmui/`.
