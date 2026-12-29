# shellcheck shell=sh disable=SC2034
# Shared by the scripts beside it. SERVER is this one, such as carts-0, and SERVERS has the addresses of all, in order.
database=${SERVER%-*}
me=$(echo "$SERVERS" | cut -d " " -f $((${SERVER##*-} + 1)))
majority=$(($(echo "$SERVERS" | wc -w) / 2 + 1))
REDISCLI_AUTH=$(cat /secrets/platform)
export REDISCLI_AUTH
# The first process of a container ignores this signal unless it says otherwise, and is killed half a minute later.
trap 'exit 0' TERM

# ask <address> <port> <command...>. A dead server does not answer at all, so the wait has an end.
ask() {
  address=$1
  port=$2
  shift 2
  # The shell writes a line about every command that was ended, and that goes nowhere either.
  { timeout 2 redis-cli --user platform -h "$address" -p "$port" "$@" | tr -d '\r'; } 2>/dev/null
}

# ask_here <port> <command...>, for this server. No "timeout": the one in this image leaves a process behind every time,
# and Redis and Sentinel fill their logs with warnings about them.
ask_here() {
  port=$1
  shift
  redis-cli --user platform -h 127.0.0.1 -p "$port" "$@" 2>/dev/null | tr -d '\r'
}

# What the sentinels take for the primary, one line for each that answers.
votes() {
  for server in $SERVERS; do
    ask "$server" 26379 sentinel get-master-addr-by-name "$database" | head -n 1 &
  done
  wait
}

# After a full copy from the primary Redis makes a new snapshot, and writes its log into this file until that is there.
# Until then its disk has what was on it before the copy.
unfinished=/data/appendonlydir/temp-appendonly.aof.incr

# Says why the server is waiting, once for each reason.
waiting() {
  if [ "$1" != "${reason:-}" ]; then
    echo "waiting: $1"
  fi
  reason=$1
  sleep 1
}
