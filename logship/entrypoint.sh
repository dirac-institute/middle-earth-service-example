#!/bin/bash
# logship: ship this VM's Apache logs to the gadget monitor's VictoriaLogs
# (README.md). One image, four modes:
#
#   run                 follow /srv/logs and ship every line (the default)
#   backfill [options]  ship legacy lines from stdin, once, then summarize
#   check               send one test record (contract C11)
#   test                run the record mapping's unit tests
#
# backfill options: --name NAME (required), --format combined|common,
# --logtype access|error, --dry-run.
set -euo pipefail

CONF=/etc/logship
SECRET=/run/secrets/logship-ingest-password
STATE=/var/lib/logship
LOGS=/srv/logs

# The configs take the URL, service name and work directory from LOGSHIP_*
# variables. Vector 0.62 only expands variables when told to, because a
# variable holding a secret would end up in the config; the password isn't
# one (check_secret).
export VECTOR_DANGEROUSLY_ALLOW_ENV_VAR_INTERPOLATION=true

die() { echo "logship: $*" >&2; exit 1; }

check_env() {
    [[ "${LOGSHIP_SERVICE:-}" =~ ^[a-z][a-z0-9-]{0,39}$ ]] \
        || die "LOGSHIP_SERVICE '${LOGSHIP_SERVICE:-}' isn't a service name (^[a-z][a-z0-9-]{0,39}\$)"
    [ -n "${LOGSHIP_VM:-}" ] || die "LOGSHIP_VM is empty (SVC_FQDN in .env)"
    [ -n "${LOGSHIP_URL:-}" ] || die "LOGSHIP_URL is empty"
}

check_secret() {
    # Vector reads the password itself (secret backend in the configs), so
    # it's never in the environment or on a command line.
    # podman-compose makes a missing bind-mount source into a directory, so
    # a deploy before the password was saved leaves one in its place.
    if ! [ -f "$SECRET" ] || ! [ -r "$SECRET" ] || ! [ -s "$SECRET" ]; then
        die "$SECRET is missing, empty or not a file: see logship/README.md, \"Registering a service\""
    fi
}

# Old day files go after LOGSHIP_KEEP_DAYS, judged by when they were last
# written, so today's file never qualifies. Only names Apache's rotatelogs
# writes are touched.
prune() {
    local keep="${LOGSHIP_KEEP_DAYS:-30}"
    [[ "$keep" =~ ^[1-9][0-9]*$ ]] || die "LOGSHIP_KEEP_DAYS '$keep' isn't a whole number of days"
    find "$LOGS" -maxdepth 1 -type f \
        \( -name 'access.????-??-??.log' -o -name 'error.????-??-??.log' \) \
        -mmin +$((keep * 1440)) -print -delete 2>&1 \
        | sed 's/^/logship: pruned /' || true
}

run() {
    check_env
    check_secret
    [ -w "$STATE" ] || die "$STATE isn't writable (LOGSHIP_STATE_DIR in .env)"
    [ -w "$LOGS" ] || die "$LOGS isn't writable, so old files can't be pruned (LOG_DIR in .env)"
    prune
    ( while sleep 3600; do prune; done ) &
    # Stop within podman's 10 s, even while a batch is being retried: what
    # isn't sent yet is in the disk buffer, and the checkpoints are saved.
    exec vector --quiet --graceful-shutdown-limit-secs 5 \
        --config "$CONF/common.yaml" --config "$CONF/run.yaml"
}

# send SOURCE LOGTYPE NAME FORMAT DRY: lines on stdin through backfill.yaml.
# Leaves its files in $LOGSHIP_WORK; returns non-zero if Vector failed or a
# batch was refused.
send() {
    export LOGSHIP_SOURCE="$1" LOGSHIP_LOGTYPE="$2" LOGSHIP_NAME="$3" LOGSHIP_FORMAT="$4"
    local dry="$5" out=("--config" "$CONF/backfill-send.yaml") rc=0
    [ "$dry" = 1 ] && out=("--config" "$CONF/backfill-dry.yaml")
    : > "$LOGSHIP_WORK/sent.ndjson"
    : > "$LOGSHIP_WORK/rejects.ndjson"
    # Vector's own log goes to the terminal and to vector.log, which is
    # searched afterwards for refused batches: Vector exits 0 regardless.
    vector --quiet --no-graceful-shutdown-limit \
        --config "$CONF/common.yaml" --config "$CONF/backfill.yaml" "${out[@]}" \
        2> >(tee "$LOGSHIP_WORK/vector.log" >&2) || rc=$?
    wait
    if [ "$rc" -ne 0 ]; then
        echo "logship: vector exited with status $rc" >&2
        return 1
    fi
    if grep -qE 'Events dropped|component_errors_total|Service call failed|Not retriable' "$LOGSHIP_WORK/vector.log"; then
        echo "logship: some batches were refused or failed; see $LOGSHIP_WORK/vector.log" >&2
        return 1
    fi
}

backfill() {
    local name="" format=combined logtype=access dry=0
    while [ $# -gt 0 ]; do
        case "$1" in
            --name)    name="${2:-}"; shift 2 ;;
            --format)  format="${2:-}"; shift 2 ;;
            --logtype) logtype="${2:-}"; shift 2 ;;
            --dry-run) dry=1; shift ;;
            *) die "backfill: unknown option '$1'" ;;
        esac
    done
    [[ "$name" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$ ]] \
        || die "backfill: --name is required: letters, digits, '.', '_' and '-' (it's sent as log_file)"
    [[ "$format" =~ ^(combined|common)$ ]] || die "backfill: --format is combined or common"
    [[ "$logtype" =~ ^(access|error)$ ]] || die "backfill: --logtype is access or error"
    [ "$logtype" = access ] || [ "$format" = combined ] || die "backfill: --format common is for access logs"
    [ -t 0 ] && die "backfill: reads the log lines from stdin; pipe them in (podman compose run -T)"
    check_env
    [ "$dry" = 1 ] || check_secret

    # Kept under the state directory, so the summary's files outlive the
    # container (LOGSHIP_STATE_DIR on the host).
    LOGSHIP_WORK="$STATE/backfill/$name-$(date -u +%Y%m%dT%H%M%SZ)"
    [ "$dry" = 1 ] && LOGSHIP_WORK="$LOGSHIP_WORK-dry-run"
    export LOGSHIP_WORK
    mkdir -p "$LOGSHIP_WORK"

    local ok=1
    export LOGSHIP_RETRY_ATTEMPTS=16
    send legacy "$logtype" "$name" "$format" "$dry" || ok=0
    summary "$dry"
    [ "$ok" = 1 ] || die "backfill: FAILED; not everything above was stored"
}

summary() {
    local dry="$1" sent rejects first last old cutoff verb=sent
    [ "$dry" = 1 ] && verb="to send"
    sent=$(wc -l < "$LOGSHIP_WORK/sent.ndjson")
    rejects=$(wc -l < "$LOGSHIP_WORK/rejects.ndjson")
    # Times are all RFC 3339 in UTC, so they sort as text.
    sed -n 's/^{"t":"\([^"]*\)"}$/\1/p' "$LOGSHIP_WORK/sent.ndjson" | sort > "$LOGSHIP_WORK/times"
    first=$(head -n 1 "$LOGSHIP_WORK/times")
    last=$(tail -n 1 "$LOGSHIP_WORK/times")
    cutoff=$(date -u -d '365 days ago' +%Y-%m-%dT%H:%M:%S)
    old=$(awk -v c="$cutoff" '$0 < c' "$LOGSHIP_WORK/times" | wc -l)
    rm -f "$LOGSHIP_WORK/times"
    echo
    echo "== logship backfill: $LOGSHIP_NAME ($LOGSHIP_LOGTYPE, $LOGSHIP_FORMAT format) =="
    echo "  lines read:          $((sent + rejects))"
    printf '  %-20s %s\n' "records $verb:" "$sent"
    echo "  rejected:            $rejects"
    if [ "$rejects" -gt 0 ]; then
        grep -o '"reason":"[a-z_]*"' "$LOGSHIP_WORK/rejects.ndjson" | cut -d'"' -f4 \
            | sort | uniq -c | sed 's/^ */    /'
    fi
    echo "  earliest timestamp:  ${first:--}"
    echo "  latest timestamp:    ${last:--}"
    echo "  older than 365 days: $old (the gadget will drop these: contract C9)"
    echo "  rejects file:        $LOGSHIP_WORK/rejects.ndjson"
    echo "                       (LOGSHIP_STATE_DIR${LOGSHIP_WORK#"$STATE"} on the host)"
    if [ "$dry" = 1 ]; then
        echo
        echo "First five records:"
        head -n 5 "$LOGSHIP_WORK/records.ndjson"
        rm -f "$LOGSHIP_WORK/records.ndjson"
    fi
}

check() {
    check_env
    check_secret
    LOGSHIP_WORK=$(mktemp -d)
    export LOGSHIP_WORK LOGSHIP_RETRY_ATTEMPTS=2
    local line
    line="192.0.2.1 - - [$(date -u '+%d/%b/%Y:%H:%M:%S +0000')] \"GET /logship-check HTTP/1.1\" 200 0 \"-\" \"logship-check\""
    if printf '%s\n' "$line" | send test access check combined 0 \
        && [ "$(wc -l < "$LOGSHIP_WORK/sent.ndjson")" -eq 1 ]; then
        echo "logship: check OK: sent one test record as $LOGSHIP_SERVICE to $LOGSHIP_URL"
        echo "  On the gadget: _time:15m service:$LOGSHIP_SERVICE source:test"
    else
        die "check FAILED: nothing was stored on the gadget"
    fi
}

mode="${1:-run}"
[ $# -gt 0 ] && shift
case "$mode" in
    run)      run ;;
    backfill) backfill "$@" ;;
    check)    check ;;
    test)     LOGSHIP_SERVICE=example LOGSHIP_VM=example.test \
                  exec vector test "$CONF/common.yaml" "$CONF/test.yaml" ;;
    *)        die "unknown mode '$mode': run, backfill, check or test" ;;
esac
