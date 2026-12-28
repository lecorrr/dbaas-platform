#!/bin/sh
# Ready is a server that customers may read from: the primary, or a replica that is in sync or was until a minute ago.
set -eu
# shellcheck source=src/dbaas/pod/common.sh
. /platform/common.sh

[ "$(ask 127.0.0.1 6379 ping)" = PONG ]
ask 127.0.0.1 6379 info replication | awk -F: '
  $1 == "role" && $2 == "master" {ready = 1}
  $1 == "master_link_status" && $2 == "up" {ready = 1}
  $1 == "master_link_down_since_seconds" && $2 >= 0 && $2 <= 60 {ready = 1}
  END {exit !ready}'
