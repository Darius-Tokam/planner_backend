#!/bin/bash
set -euo pipefail
version=canada-release-261220
base="/data/$version"
if [[ ! -d "$base/photon_data" ]]; then
  echo "Photon $version preparing index"
  df -h /data
  mkdir -p "$base" "$base/staging"
  archive="$base/index.tar.bz2"
  aria2c --continue=true --auto-file-renaming=false --file-allocation=none --max-tries=4 \
    --max-connection-per-server=4 --split=4 --min-split-size=128M --timeout=60 \
    --enable-color=false --summary-interval=30 --show-console-readout=false \
    --dir="$base" --out=index.tar.bz2 \
    "https://download1.graphhopper.com/public/north-america/canada/photon-db-$version.tar.bz2"
  echo "ddd2e9de393df07798403534c90a3e07  $archive" | md5sum -c -
  echo "Photon unpacking"
  lbzip2 -n 4 -dc "$archive" | tar -x --no-same-owner -C "$base/staging"
  test -d "$base/staging/photon_data"
  chown -R photon:photon "$base/staging/photon_data"
  mv "$base/staging/photon_data" "$base/photon_data"
  unlink "$archive"
fi
cd "$base"
export HOME=/home/photon
# OpenSearch gives the embedded node 30s to recover all primary shards. The
# remote volume is cold on a new container. Read it sequentially before that
# deadline starts. This fills the reclaimable page cache, not the JVM heap.
echo "Photon $version warming index files"
find photon_data -type f -print0 | xargs -0 -r -P 4 -n 4 cat > /dev/null
echo "Photon $version starting on private port 2322"
# Initialize the search pipeline without using a customer query.
(
  for attempt in {1..60}; do
    if curl -fgs --max-time 40 --noproxy '*' 'http://[::1]:2322/api/?q=Quebec&countrycode=ca&lang=fr&layer=city&limit=5' | grep -q '"geometry"'; then
      echo "Photon city search ready"
      exit 0
    fi
    sleep 3
  done
  echo "Photon city search warmup failed" >&2
) &
exec setpriv --reuid=photon --regid=photon --init-groups java \
  -XX:ActiveProcessorCount=3 -Xms384m -Xmx1536m -jar /opt/photon/photon.jar serve \
  -listen-ip :: -listen-port 2322
