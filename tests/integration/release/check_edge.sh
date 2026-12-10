#!/bin/sh
set -eu
version=${1:?usage: check_edge.sh VERSION}
dir=$(readlink -f /opt/gsytrace/current)
[ "$(basename "$dir")" = "$version" ]
[ "$(cut -d ' ' -f 1 "$dir/RELEASE")" = "$version" ]
(cd "$dir"; sha256sum -c FILES.sha256)
"$dir/rv-app" status
