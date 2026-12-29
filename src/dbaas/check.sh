#!/bin/sh
# Has Redis read what src/dbaas_archiver/check.py has fetched, one folder after the other, and writes down what is in
# each: how many keys, and a checksum of all of them.
set -eu

ask() {
  redis-cli -e -s /run/redis/socket "$@"
}

for folder in by-itself with-the-log; do
  # As the replica of a primary that is not there. A primary would delete the keys whose time is over by now.
  redis-server --port 0 --unixsocket /run/redis/socket --dir /data --appendonly yes --appenddirname "$folder" \
    --save "" --replicaof 127.0.0.1 1 --enable-debug-command local --logfile /run/redis/log &
  redis=$!
  until [ "$(ask ping 2>/dev/null)" = PONG ]; do
    if ! kill -0 "$redis" 2>/dev/null; then
      # It cannot read the files, and its last warning says why.
      sed -n "s/.* # //p" /run/redis/log | tail -n 1 >/dev/termination-log
      exit 1
    fi
    sleep 1
  done
  keys=$(ask info keyspace | awk -F "[=,]" '/^db/ {keys += $2} END {print keys + 0}')
  checksum=$(ask debug digest)
  echo "$folder $keys $checksum" >>/dev/termination-log
  ask shutdown nosave
  wait "$redis"
done
