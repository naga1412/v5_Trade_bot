#!/bin/bash
# Save a container's log. Recreating a container deletes its log, and prod
# ships container logs nowhere else.
#
# STANDING RULE (operator, 2026-12-11): run this before any recreation that
# holds baseline evidence. deploy.yml runs it on every production deploy. A
# manual env flip does not go through deploy.yml, so run it by hand first:
#
#   cd /opt/trading-radar && bash scripts/dump_container_log.sh \
#     && docker compose up -d backend
#
# Usage: dump_container_log.sh [container]     (default: tr-backend)
# Exit 0: saved, or there is no such container. Exit 1: NOT saved.
set -uo pipefail

CONTAINER="${1:-tr-backend}"
# Not /var/log/*.log: Promtail ships that off the host.
OUT_DIR="${LOG_DUMP_DIR:-/var/backups/trading-radar/container-logs}"
# About 16 days of prod's log at 2026-12 rates. A cap because one log on
# this host once reached 114 GB.
MAX_LINES="${LOG_DUMP_MAX_LINES:-3000000}"

CREATED=$(docker inspect "$CONTAINER" --format '{{.Created}}' 2>/dev/null) || {
  echo "log dump: no container $CONTAINER, nothing to save"
  exit 0
}

umask 077   # request URLs end up in logs
stamp() { date -u "$@" +%Y%m%dT%H%M%SZ; }
FILE="$OUT_DIR/${CONTAINER}_$(stamp -d "$CREATED")_to_$(stamp).log.gz"
PART="$FILE.partial"

fail() {
  rm -f "$PART"
  echo "LOG DUMP FAILED for $CONTAINER: $1" >&2
  exit 1
}

mkdir -p "$OUT_DIR" || fail "cannot create $OUT_DIR"
docker logs --timestamps --tail "$MAX_LINES" "$CONTAINER" 2>&1 | gzip > "$PART" \
  || fail "docker logs or gzip did not finish"
LINES=$(gzip -dc "$PART" | wc -l) || fail "the file does not read back"
[ "$LINES" -gt 0 ] || fail "the log is empty"
mv "$PART" "$FILE" || fail "cannot write $FILE"

first() { gzip -dc "$FILE" 2>/dev/null | "$@" | cut -d' ' -f1; }
echo "log dump: $LINES lines, $(first sed -n 1p) to $(first tail -n 1) -> $FILE"
if [ "$LINES" -ge "$MAX_LINES" ]; then
  echo "log dump: TRUNCATED to the newest $MAX_LINES lines"
fi
