#!/bin/sh
# The first process of the second site: a store for backups, and once an hour somebody who throws away what is too old.
set -eu

# Each bucket has a rule for that, and the store follows it only when it is told to look.
clear_up() {
  while sleep 3600; do
    echo "s3.lifecycle.run-shard -shards 0-15 -s3 127.0.0.1:18443" | weed shell -master=127.0.0.1:9333
  done
}

clear_up &
# From outside there is one door: S3, over TLS. The store consists of several programs, and theirs is on port 18443,
# where they ask each other for a certificate (lab/second-site.toml). Everything else stays inside.
exec weed server -dir=/data -ip=127.0.0.1 -ip.bind=127.0.0.1 -filer \
  -s3 -s3.ip.bind=0.0.0.0 -s3.port=8443 -s3.port.iceberg=0 -s3.port.lance=0 \
  -s3.cert.file=/keys/tls.crt -s3.key.file=/keys/tls.key -s3.config=/keys/accounts.json -s3.iam=false \
  -volume.max=0 -volume.index=leveldb -master.volumeSizeLimitMB=256
