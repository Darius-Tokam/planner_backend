#!/bin/bash
set -euo pipefail
cd /data
version=quebec-261227
profile=car
graph="${version}-${profile}-mld-26.11"
if [[ ! -d "$graph" ]]; then
  echo "OSRM $graph preparing network"
  df -h /data
  cat /sys/fs/cgroup/memory.max || true
  mkdir -p "$graph.build"
  cd "$graph.build"
  verify_graph() {
    osrm-routed --algorithm mld --mmap=true --trial=true map.osrm
  }
  if [[ ! -s map.osrm.mldgr ]] || ! verify_graph; then
    curl -fsSL --retry 4 --retry-delay 4 --connect-timeout 15 -C - \
      "https://download.geofabrik.de/north-america/canada/quebec/$version.osm.pbf" -o map.osm.pbf
    echo "c60cdbe4cd104111580b11363bb2f11e  map.osm.pbf" | md5sum -c -
    osrm-extract -t 3 -p "/opt/$profile.lua" map.osm.pbf
    osrm-partition -t 3 map.osrm
    osrm-customize -t 3 map.osrm
    verify_graph
  fi
  if [[ -f map.osm.pbf ]]; then unlink map.osm.pbf; fi
  cd ..
  mv "$graph.build" "$graph"
fi
chgrp nogroup /data
chmod g+x /data
chown -R nobody:nogroup "$graph"
chmod u+rx "$graph"
chmod u+r "$graph"/map.osrm.*
echo "OSRM $graph starting on private port 5000"
# Page the road network into memory before the first real request.
(
  for attempt in {1..30}; do
    if curl -fgs --max-time 45 --noproxy '*' 'http://[::1]:5000/route/v1/driving/-71.069183,48.405959;-72.5018764,45.8864303?overview=false' | grep -q '"routes"'; then
      echo "OSRM driving route ready"
      exit 0
    fi
    sleep 2
  done
  echo "OSRM driving route warmup failed" >&2
) &
exec setpriv --reuid=nobody --regid=nogroup --clear-groups osrm-routed \
  --mmap=true --algorithm mld --ip :: --port 5000 --threads 3 --verbosity WARNING "$graph/map.osrm"
