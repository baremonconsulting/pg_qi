#!/usr/bin/env bash
set -euo pipefail
umask 077

revision=${1:?full source commit is required}
archive=${2:?path to a new source archive is required}
root=$(cd "$(dirname "$0")/../.." && pwd)
[[ $revision =~ ^[0-9a-f]{40}$ ]]
test "$(git -C "$root" rev-parse "$revision^{commit}")" = "$revision"

set -o noclobber
git -C "$root" -c tar.umask=0002 archive --format=tar "$revision" | gzip -n -9 >"$archive"
