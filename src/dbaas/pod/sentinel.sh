#!/bin/sh
# Starts Sentinel, and does three things beside it that Sentinel does not do by itself.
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
  fi
  # Redis refuses while its disk has less than its memory, and is asked again until it does.
  if [ "$seen" -ge 2 ]; then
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

# Sentinel never chooses a replica with priority 0. Every replica has that until all that the primary has is in its
# memory and also on its disk. If one took over earlier and then all servers lost their power, it would come back with
# what it had before the copy, and the others would copy that from it.
#
# INFO does not tell the first snapshot after a copy from an ordinary one, in which the old files are still good. But an
# ordinary one must change nothing: all replicas make theirs at the same time, and nobody could take over just then.
#
# A replica that has not seen the primary since it started may miss writes, and Sentinel would not notice. A person may
# know better, and a planned move needs a certain server. So any other number than 0 and 100 is somebody's choice, and
# holds for a minute. If it stayed, Sentinel would go on preferring that server, even to one that has more.
allow_promotion_once_all_is_on_the_disk() {
  if [ -z "$info" ]; then
    return
  fi
  first_snapshot=0
  if [ -e "$unfinished" ]; then
    first_snapshot=1
  fi
  read -r now wanted <<EOF
$(echo "$info" | awk -F: -v first_snapshot="$first_snapshot" -v before="$priority" -v looks="$chosen_for" '
    {is[$1] = $2}
    END {
      # A primary does not say which one it has.
      now = is["role"] == "slave" ? is["slave_priority"] : before
      chosen = now != 0 && now != 100 && looks < 60
      if (is["role"] != "slave") wanted = 100
      else if (is["master_link_status"] != "up" && is["master_link_down_since_seconds"] < 0) wanted = chosen ? now : 0
      else if (first_snapshot || !is["aof_enabled"]) wanted = 0
      else if (is["aof_rewrite_scheduled"] || is["master_sync_in_progress"]) wanted = 0
      else if (is["aof_rewrite_in_progress"] || chosen) wanted = now
      else wanted = 100
      print now, wanted
    }')
EOF
  if [ "$now" != "$wanted" ]; then
    ask_here 6379 config set replica-priority "$wanted" >/dev/null
  fi
  priority=$wanted
  case "$wanted" in
    0 | 100) chosen_for=0 ;;
    *) chosen_for=$((chosen_for + 1)) ;;
  esac
}

watch() {
  seen=0
  was_there=no
  agreed=""
  priority=unknown
  chosen_for=0
  while true; do
    info=$(ask_here 6379 info server replication persistence)
    stop_primary_when_cut_off
    ask_for_votes_more_often
    allow_promotion_once_all_is_on_the_disk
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
