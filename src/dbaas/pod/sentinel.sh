#!/bin/sh
# Starts Sentinel, and does two things beside it that Sentinel does not do by itself.
set -eu
# shellcheck source=src/dbaas/pod/common.sh
. /platform/common.sh

# The others choose a new primary when this one has not answered for 5 seconds. A server that is cut off cannot know
# whether they have, so its Redis stops earlier than that, after 4 seconds at the latest.
#
# It is not enough that a primary without replicas takes no writes. A sentinel that comes back with old news can order
# the new primary to follow the old one, and the new primary then throws away all that was confirmed meanwhile. It does
# not do so when the old one is gone.
#
# It takes two looks in a row. The sentinel that makes a server the primary ends all connections to it except its own,
# and a primary that was busy for some seconds has not read yet what the others have sent. A second later they are back.
stop_primary_when_cut_off() {
  if is_primary_without_replicas && is_cut_off; then
    seen=$((seen + 1))
  else
    seen=0
  fi
  if [ "$seen" -eq 2 ]; then
    echo "stopping Redis: it is the primary, and this server is cut off from the others"
    ask_here 6379 shutdown nosave now
  fi
}

# Every replica reports once a second. A primary that has only just started has not met anybody yet.
is_primary_without_replicas() {
  echo "$info" | awk -F '[:,=]' '
    $1 == "uptime_in_seconds" && $2 >= 10 {settled = 1}
    $1 == "role" && $2 == "master" {primary = 1}
    /^slave[0-9]+:.*state=online/ {for (i = 2; i < NF; i++) if ($i == "lag" && $(i + 1) < 2) followed = 1}
    END {exit !(settled && primary && !followed)}'
}

# Every sentinel asks this Redis once a second how it is. Here fewer than a majority have done so in the last two
# seconds, the one beside it included. What counts is that they reach it, and not that it reaches them. When servers come
# back, the one works some seconds before the other, and just then they may choose this one as the primary.
is_cut_off() {
  in_touch=$(ask_here 6379 client list | grep -cE ' name=sentinel-[0-9a-f]+-cmd .* idle=[01] .* user=platform ')
  [ "$in_touch" -lt "$majority" ]
}

# Sentinel refuses a replica that lost the primary long before the primary was gone, because it may miss writes. Only a
# sentinel that was there can tell. One that has started since refuses every replica, and if the others elect it,
# nothing happens until the next election. After two servers had been away, that went on for six minutes. So a sentinel
# that was there asks for votes every 10 seconds and all others every 30, which is twice the time that is set here.
ask_for_votes_more_often() {
  timeout=15000
  case $info in
    *master_link_status:up*) was_there=yes ;;
    *master_link_status:down*) if [ "$was_there" = yes ]; then timeout=5000; fi ;;
  esac
  if [ "$timeout" != "$agreed" ] &&
    ask_here 26379 sentinel set "$database" failover-timeout "$timeout" | grep -qx OK; then
    agreed=$timeout
  fi
}

watch() {
  seen=0
  was_there=no
  agreed=""
  while true; do
    info=$(ask_here 6379 info server replication)
    stop_primary_when_cut_off
    ask_for_votes_more_often
    sleep 1
  done
}

# Who the primary is, and which votes this sentinel has given.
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
watch &
exec redis-sentinel "$memory"
