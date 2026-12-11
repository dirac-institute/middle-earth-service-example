# logship

Sends the service's Apache access and error logs to the DiRAC gadget monitor
([middle-earth-gadget-monitor](https://github.com/dirac-institute/middle-earth-gadget-monitor)),
which keeps them for a year in VictoriaLogs and serves them as GoAccess
reports, in Grafana and to AI assistants (its `LOGS.md`).

## How it works

```
 app container                               logship container
 ┌────────────────────────────┐               ┌─────────────────────────────┐
 │ apache ──► rotatelogs ──►  │  LOG_DIR/     │ every 30 s, each finished   │   POST, gzip
 │  (tab-separated lines)     │  spool/       │ minute file: lines → JSON ──┼──────────────► gadget monitor
 │  one file per minute       │  access.2026-12-11.0946 ──► then appended to │   /insert/jsonline
 └────────────────────────────┘  error.…      │ LOG_DIR/access.2026-12-11.log│
                                              └─────────────────────────────┘
```

1. **Apache writes the lines** (`logship-apache.conf`). Each access or error
   line is its fields separated by tabs. Apache escapes every value that
   comes from a client, so a tab can't occur inside a field, and splitting
   on tabs is the whole of the parsing. The access line ends with the usual
   combined-format line, which the gadget's GoAccess reports read.
2. **Apache cuts them into batches.** The lines go through `rotatelogs`,
   which comes with Apache and starts a new file every minute:
   `LOG_DIR/spool/access.2026-12-11.0946` holds 09:46 UTC.
3. **logship.py sends each finished minute** (one that isn't the current
   minute) as one gzipped POST of JSON records, oldest first. When the
   gadget says 2xx, it appends the file to the day's archive,
   `LOG_DIR/access.2026-12-11.log`, and deletes it from the spool.
4. **If the gadget can't be reached**, the file stays in the spool and is
   tried again 30 s later; later files wait behind it. Nothing else is
   kept: the spool is the queue, so a restart of either container loses
   nothing. (If logship stops between the POST and the archive step, that
   one minute is sent twice; the gadget accepts duplicates.)
5. Archives older than `LOGSHIP_KEEP_DAYS` (30) are deleted.

A line reaches the gadget one to two minutes after Apache writes it.

## Files

| File | What |
|---|---|
| `logship-apache.conf` | The log formats and `rotatelogs` lines. Included in the service's `<VirtualHost>`; also sets up `mod_remoteip`, so the logs have the real client address, not the VM's proxy |
| `logship.py` | The sender, standard library only. `python3 logship.py check` sends one test record |
| `Dockerfile`, `compose.yaml` | Its image, and the compose settings every service shares |

`ACCESS_FIELDS` and `ERROR_FIELDS` in `logship.py` must list the fields in
the order `logship-apache.conf` writes them. Change both together.

## Settings

| Variable | Default | Set in |
|---|---|---|
| `LOGSHIP_SERVICE` | (required) | the service's `compose.yaml`: its name at the gadget monitor (`config/service_vms.toml` there) |
| `LOGSHIP_VM` | `SVC_FQDN` | `logship/compose.yaml` |
| `LOG_DIR` (host) | `/var/log/<service account>/apache` | `.env`, written by `init.sh` |
| `LOGSHIP_URL` | `https://gadget.astro.washington.edu/insert/jsonline` | |
| `LOGSHIP_PASSWORD_FILE` | `/secrets/logship-ingest-password` | the secrets directory is mounted at `/secrets` |
| `LOGSHIP_KEEP_DAYS` | `30` | |

## Adding it to a service

1. Copy this folder to the top level of the service's repo, as `logship/`.
2. In the service's Apache config, load `mod_remoteip` at the top level and
   include the log settings inside the `<VirtualHost>` (see
   `apache/httpd.conf` here):

   ```apache
   LoadModule remoteip_module modules/mod_remoteip.so
   <VirtualHost *:8080>
       ...
       Include conf/extra/logship-apache.conf
   </VirtualHost>
   ```

   and copy it into the image (`Dockerfile`):

   ```dockerfile
   COPY logship/logship-apache.conf /usr/local/apache2/conf/extra/logship-apache.conf
   ```

   The container must run with `TZ=UTC`, and something must create
   `/srv/logs/spool` before Apache starts (`start.sh` here).
3. In `compose.yaml`, mount `${LOG_DIR}:/srv/logs:z` in the Apache
   container and add the logship container:

   ```yaml
     logship:
       extends:
         file: logship/compose.yaml
         service: logship
       build: logship
       container_name: myservice-logship
       environment:
         LOGSHIP_SERVICE: myservice
       volumes:
         - "/service/shire/myservice/secrets:/secrets:ro"
   ```

4. In `init.sh`, create `LOG_DIR` owned by the service account and write it
   to `.env` (see `init.sh` here, "Log directory").
5. Get an ingest password from the gadget monitor's admin (its `LOGS.md`,
   "Registering a service") and put it in place as the service account
   (`SECRETS.md`):

   ```bash
   sudo -u $SVC_USER install -m 0600 /path/to/password \
       /service/shire/myservice/secrets/logship-ingest-password
   ```

6. Deploy, then check:

   ```bash
   podman exec myservice-logship python3 /srv/logship.py check
   ```

   It prints `OK` and the query that shows the test record on the gadget.
   A minute or two after some traffic, `LOG_DIR` has a dated
   `access.*.log` and `LOG_DIR/spool` holds only the current minute.

## When something is wrong

`podman logs <service>-logship` shows each failed attempt: `401` is a wrong
service name or password, a connection error means the gadget or the
network. Files pile up in `LOG_DIR/spool` meanwhile and all go once it
works again.

To send an archived day again (the gadget lost it, say), move it back into
the spool under a minute name, e.g. `mv access.2026-12-01.log
spool/access.2026-12-01.0000`; it returns to the archive once sent. The
gadget takes at most 8 MiB per request, gzipped, so split a big day first
(`split -l 50000`, giving each piece its own minute name).
