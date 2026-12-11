# Secrets layout

No secret is ever committed to this repo or baked into a container image.

This example has one secret, `logship-ingest-password`: the password logship
uses to send Apache's logs to the gadget monitor (`logship/README.md`). It
lives in `/service/shire/example/secrets/` and is mounted into the logship
container at `/secrets`. This document describes the pattern for handling
secrets on DiRAC VM infrastructure.

## How secrets are stored

Secrets are placed on the `/service/shire` NFS share and bind-mounted
read-only into the container at runtime. The compose file uses a volume mount
to make them available inside the container without baking them into the image.

Example compose volume entry:

```yaml
volumes:
  - "/service/shire/<service>/secrets:/app/secrets:ro"
```

## Ownership and root_squash

`/service/shire` is exported with `root_squash`, so **root on the VM cannot
write to it** — root is mapped to `nobody`. The tree is owned by the service
account named in IT's `/root/VM.set` (`VMUSER`, `VMUID`, `VMGID`), which
`init.sh` also writes to the repo's `.env` as `SVC_USER`, `SVC_UID`, `SVC_GID`.

To place or update secrets, become that user (`VMUSER`). The commands below
use the `SVC_*` names; in bash, `source .env` in the repo directory first to
set them.

```bash
sudo -u $SVC_USER install -m 0600 /path/to/secret \
    /service/shire/<service>/secrets/my-secret
```

IT creates this account on the VM, and `init.sh` checks that it matches
`VM.set`. If the account is not available by name, use the numeric ids
(`VMUID`, `VMGID`) instead:

```bash
setpriv --reuid=$SVC_UID --regid=$SVC_GID --clear-groups \
    install -m 0600 /path/to/secret /service/shire/<service>/secrets/my-secret
```

The container must *run* as that uid, or it cannot read mode-0600 files on the
share. The image creates a user with that uid/gid and the compose file sets
`user:` accordingly. All three values come from `VM.set` (via `.env`) with
no hardcoded defaults.

## Permissions

Secret files should be owned by the service account and have restrictive
permissions:

```
/service/shire/<service>/secrets/                0755  $SVC_USER
/service/shire/<service>/secrets/<secret-file>   0600  $SVC_USER
```
