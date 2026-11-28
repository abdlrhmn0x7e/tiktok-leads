#!/usr/bin/env bash
# Launch the 4-worker parallel US proxy fleet:
#   - 2 sharded following-list workers (--only following --shard 0/2, 1/2)
#   - 2 sharded hashtag workers (--only hashtags --shard 0/2, 1/2, min 3+ mentions)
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

# 16 fast verified US Webshare proxies (<2.3s to tiktok.com), 4 per worker
start_worker "following-0" "217.117.164.177:6819,152.232.123.237:6122,38.154.183.73:7841,213.169.212.96:6736" --only following --shard 0/2
start_worker "following-1" "154.6.113.148:7617,213.169.230.27:5668,82.232.203.42:5350,152.232.120.220:5982"     --only following --shard 1/2
start_worker "hashtags-0"  "31.57.86.193:5575,104.168.118.44:6000,107.175.208.201:6142,104.239.124.24:6302"     --only hashtags --shard 0/2
start_worker "hashtags-1"  "213.169.228.160:7800,152.232.120.240:6002,23.95.244.164:6117,46.202.248.157:8418"   --only hashtags --shard 1/2
