#!/bin/sh
# Ready is a server that customers may read from: the primary, or a replica that is in sync or was until a minute ago,
# and that could take over. sentinel.sh says whether it could.
set -eu
# shellcheck source=src/dbaas/pod/common.sh
. /platform/common.sh

[ "$(ask_here 6379 ping)" = PONG ]
# A primary that was asleep or cut off does not know yet that there is another one. The sentinel beside it does, if
# there is one.
primary=$(ask_here 26379 sentinel get-master-addr-by-name "$database" | head -n 1)
ask_here 6379 info replication | awk -F: -v chosen="$([ "${primary:-$me}" = "$me" ] && echo 1)" '
  $1 == "role" && $2 == "master" {ready = chosen}
  $1 == "master_link_status" && $2 == "up" {ready = 1}
  $1 == "master_link_down_since_seconds" && $2 >= 0 && $2 <= 60 {ready = 1}
  $1 == "slave_priority" && $2 == 0 {could_not = 1}
  END {exit !ready || could_not}'
