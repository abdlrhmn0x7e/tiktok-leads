#!/usr/bin/env bash
# Launch the 4-worker parallel US proxy fleet:
#   - 2 sharded following-list workers (--only following --shard 0/2, 1/2)
#   - 1 clean user-search worker (--only search, 98 queries x 60 results -> feeds L2 seeds)
#   - 1 hashtag worker (--only hashtags, min 3+ mentions, 3d recrawl)
# Each worker gets its own disjoint pool of 4 fast verified US Webshare proxies.
set -euo pipefail

cd "$(dirname "$0")"
export TMPDIR=/tmp
mkdir -p logs data/backups

NICHE="${1:-fitness}"
LIMIT="${LIMIT:-150}"
TODAY="$(date '+%Y-%m-%d')"

# Stop any previously running fleet or single daemon cleanly
pkill -f "tiktok-leads --daemon" 2>/dev/null || true
pkill -f "bash ./run.sh" 2>/dev/null || true
sleep 2

start_worker() {
  local name="$1"
  local proxies="$2"
  shift 2
  local logfile="logs/${name}-${TODAY}.log"
  PROXY_SERVERS="${proxies}" TIKTOK_NUM_SESSIONS=2 DISCOVERY_HARVESTED_MIN_MENTIONS=3 \
    DISCOVERY_HARVESTED_RECRAWL_AFTER_DAYS=3 DISCOVERY_SEARCH_RESULTS_PER_TERM=60 \
    nohup bash -c "
      export TMPDIR=/tmp
      while true; do
        echo \"[${name}] \$(date '+%Y-%m-%d %H:%M:%S') starting (proxies=${proxies})\"
        caffeinate -is uv run tiktok-leads --daemon --niche '${NICHE}' --limit '${LIMIT}' $*
        echo \"[${name}] \$(date '+%Y-%m-%d %H:%M:%S') exited; restarting in 30s\"
        sleep 30
      done
    " >> "${logfile}" 2>&1 < /dev/null &
  echo "Started ${name} PID=$! -> ${logfile}"
  sleep 12
}

# 16 fast verified US Webshare proxies (<2.6s to tiktok.com), 4 per worker
start_worker "following-0" "217.117.164.177:6819,152.232.123.237:6122,38.154.183.73:7841,213.169.212.96:6736" --only following --shard 0/2
start_worker "following-1" "154.21.96.117:5743,89.32.200.111:6567,23.27.78.94:5674,191.96.202.144:6190"     --only following --shard 1/2
start_worker "search"      "154.6.113.148:7617,213.169.230.27:5668,82.232.203.42:5350,152.232.120.220:5982"     --only search
start_worker "hashtags"    "23.26.68.172:6155,107.175.55.126:7067,198.201.191.128:5198,23.236.247.121:8153"   --only hashtags
