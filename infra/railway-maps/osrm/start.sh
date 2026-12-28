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
  curl -fsSL --retry 4 --retry-delay 4 --connect-timeout 15 -C - \
    "https://download.geofabrik.de/north-america/canada/quebec/$version.osm.pbf" -o map.osm.pbf
  echo "c60cdbe4cd104111580b11363bb2f11e  map.osm.pbf" | md5sum -c -
  osrm-extract -t 3 -p "/opt/$profile.lua" map.osm.pbf
  osrm-partition -t 3 map.osrm
  osrm-customize -t 3 map.osrm
  osrm-routed --algorithm mld --mmap --trial map.osrm
  unlink map.osm.pbf
  cd ..
  mv "$graph.build" "$graph"
fi
echo "OSRM $graph starting on private port 5000"
exec setpriv --reuid=nobody --regid=nogroup --clear-groups osrm-routed \
  --mmap --algorithm mld --ip :: --port 5000 --threads 3 --verbosity WARNING "$graph/map.osrm"
