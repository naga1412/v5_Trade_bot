#!/bin/bash
# READ-ONLY. Is the evidence actually INSIDE the saved backend log? A file
# being written is not the same as the evidence being in it.
#
# Counts the two kinds that exist nowhere but the log, in the newest file
# scripts/dump_container_log.sh wrote, then in the running container:
#   - validator ticks         ("prediction_validator: validated")
#   - partial MTF failures    ("mtf_kline_fetch_failed")
set -uo pipefail
CONTAINER="${1:-tr-backend}"
DIR="${LOG_DUMP_DIR:-/var/backups/trading-radar/container-logs}"

count() {
  awk '
    NR == 1 { first = $1 }
    { last = $1 }
    /prediction_validator: validated/ { v++; if (v == 1) vf = $1; vl = $1 }
    /mtf_kline_fetch_failed/ { m++; if (m == 1) mf = $1; ml = $1 }
    function line(name, n, a, b) {
      if (n) printf "  %-22s %8d lines  %s to %s\n", name, n, a, b
      else printf "  %-22s MISSING\n", name
    }
    END {
      line("whole log", NR, first, last)
      line("validator ticks", v, vf, vl)
      line("partial MTF failures", m, mf, ml)
    }'
}

echo "saved logs in $DIR:"
ls -l --time-style=full-iso "$DIR" 2>/dev/null | grep '\.gz' || echo "  none"
NEWEST=$(ls -t "$DIR/${CONTAINER}"_*.log.gz 2>/dev/null | head -1)
if [ -n "$NEWEST" ]; then
  echo "newest: $NEWEST"
  gzip -dc "$NEWEST" | count
fi
echo "running $CONTAINER, created $(docker inspect "$CONTAINER" --format '{{.Created}}'):"
docker logs --timestamps "$CONTAINER" 2>&1 | count
