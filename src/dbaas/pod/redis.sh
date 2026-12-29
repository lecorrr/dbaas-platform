#!/bin/sh
# Starts Redis as the primary or as a replica, and decides which every time the container starts.
#
# The danger is a primary that comes back with less than it had. After a crash the last second may be missing from its
# log, after a new disk everything is, and the replicas would copy the loss.
set -eu
# shellcheck source=src/dbaas/pod/common.sh
. /platform/common.sh

primary_by_majority() {
  if [ "$majority" = 1 ]; then
    echo "$me"
    return
  fi
  named=$(votes)
  for server in $SERVERS; do
    if [ "$(echo "$named" | grep -cxF "$server")" -ge "$majority" ]; then
      echo "$server"
    fi
  done
}

# Reads "info replication". Whether that server has everything that was confirmed: it is a primary, or a replica that has
# been in sync since it started. One that restarted and never reached its primary reports -1 here, and may miss what came
# while it was away.
is_up_to_date() {
  awk -F: '
    $1 == "role" && $2 == "master" {current = 1}
    $1 == "master_link_status" && $2 == "up" {current = 1}
    $1 == "master_link_down_since_seconds" && $2 >= 0 {current = 1}
    END {exit !current}'
}

another_is_up_to_date() {
  for server in $SERVERS; do
    if [ "$server" != "$me" ] && ask "$server" 6379 info replication | is_up_to_date; then
      return 0
    fi
  done
  return 1
}

start() {
  umask 077
  {
    cat /platform/redis.conf
    echo "replica-announce-ip $me"
    echo "user platform on >$REDISCLI_AUTH ~* &* +@all"
    # Everything but running the server. The sentinels tell each other in the channel __sentinel__:hello who the primary
    # is. Whoever could write there would send them to a server of their own, and they would show it our password. So a
    # customer writes to no channel that begins with an underscore, and may listen to all.
    echo "user customer on >$(cat /secrets/customer) ~* &[^_]* +@all -@admin -migrate" \
      "(&* +subscribe +psubscribe +ssubscribe)"
    echo "masteruser platform"
    echo "masterauth $REDISCLI_AUTH"
    if [ "$1" != "$me" ]; then
      echo "replicaof $1 6379"
      # Sentinel never chooses it. The script beside this one allows it later.
      echo "replica-priority 0"
    fi
  } >/run/redis/redis.conf
  exec redis-server /run/redis/redis.conf
}

# The tool would cut off everything from the first mistake on, wherever that is. After a write that is only cut off comes
# nothing more. Every second in which somebody has written begins with its time, so another time means that writes would
# be lost, and nobody would know.
refuse_what_is_damaged() {
  rest=$(printf '%s\n' "$found" | sed -n 's/^AOF analyzed: .*, diff=\([1-9][0-9]*\)$/\1/p')
  if [ -z "$rest" ] || tail -c "$rest" /data/restored/appendonly.aof.1.incr.aof | grep -qaE '^#TS:[0-9]'; then
    echo "the backup is damaged, and Redis can read only a part of it" | tee /dev/termination-log
    exit 1
  fi
}

# What src/dbaas_archiver/restore.py has fetched. Its log may end within a write, and it goes on after the wanted second.
# Redis has a tool that cuts off both. This can stop anywhere and be done again.
put_restored_in_place() {
  manifest=/data/restored/appendonly.aof.manifest
  if ! found=$(redis-check-aof "$manifest" </dev/null); then
    printf '%s\n' "$found"
    refuse_what_is_damaged
    echo y | redis-check-aof --fix "$manifest"
  fi
  if [ -e /data/restored/until ]; then
    redis-check-aof --truncate-to-timestamp "$(cat /data/restored/until)" "$manifest" </dev/null
    rm /data/restored/until
  fi
  mv /data/restored /data/appendonlydir
}

while true; do
  primary=$(primary_by_majority)
  if [ -z "$primary" ]; then
    waiting "fewer than $majority sentinels agree on a primary"
  elif [ "$primary" != "$me" ]; then
    start "$primary"
  elif [ -e /platform/initialised ] && [ ! -e /data/appendonlydir ]; then
    waiting "not the primary, because this disk is empty and the database is not"
  elif [ -e "$unfinished" ]; then
    waiting "not the primary, because it was stopped before it had everything of the others on its disk"
  elif another_is_up_to_date; then
    waiting "not the primary, because another server may have writes that this disk misses"
  else
    if [ -e /data/restored ]; then
      put_restored_in_place
    fi
    start "$me"
  fi
done
