#!/bin/sh
# Starts Sentinel. Its file is its memory: who the primary is, and which votes it has given.
set -eu
# shellcheck source=src/dbaas/pod/common.sh
. /platform/common.sh

memory=/data/sentinel.conf

# On a new disk only the other sentinels know who the primary is. Before the first write it is the first server.
known_primary() {
  if [ -e /platform/initialised ]; then
    votes | grep . | head -n 1
  else
    echo "$SERVERS" | cut -d " " -f 1
  fi
}

while [ ! -s "$memory" ]; do
  primary=$(known_primary)
  if [ -z "$primary" ]; then
    waiting "no other sentinel says who the primary is"
    continue
  fi
  umask 077
  # The id is the same after a new disk. Otherwise the others would count a sentinel that no longer exists, and need
  # its vote for a majority.
  cat >"$memory.new" <<EOT
port 26379
dir /tmp
user default off
user platform on >$REDISCLI_AUTH ~* &* +@all
sentinel sentinel-user platform
sentinel sentinel-pass $REDISCLI_AUTH
sentinel myid $(printf %s "$SERVER" | sha1sum | cut -c 1-40)
sentinel announce-ip $me
sentinel announce-port 26379
sentinel monitor $database $primary 6379 $majority
sentinel auth-user $database platform
sentinel auth-pass $database $REDISCLI_AUTH
sentinel down-after-milliseconds $database 5000
sentinel failover-timeout $database 15000
sentinel parallel-syncs $database 1
EOT
  mv "$memory.new" "$memory"
done
exec redis-sentinel "$memory"
