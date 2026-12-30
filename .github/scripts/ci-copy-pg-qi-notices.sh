#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
set -euo pipefail

output=${1:?pg_qi notices output directory is required}
revision=${2:?full source commit is required}
archive=${3:?path to a new source archive is required}
root=$(cd "$(dirname "$0")/../.." && pwd)
[[ $revision =~ ^[0-9a-f]{40}$ ]]
test "$(git -C "$root" rev-parse "$revision^{commit}")" = "$revision"
mkdir -p "$output/LICENSES"

# Read exactly the source revision, rather than a potentially dirty worktree.
for file in LICENSE NOTICE LICENSING.md LICENSE_MAP.tsv \
    LICENSES/Apache-2.0.txt LICENSES/CC0-1.0.txt LICENSES/CC-BY-4.0.txt; do
    git -C "$root" show "$revision:$file" > "$output/$file"
    test -s "$output/$file"
done
printf '%s\n' "$revision" > "$output/SOURCE_REVISION"
# Retain the exact source archive alongside the installed runtime artefact.
bash "$root/scripts/beta/archive.sh" "$revision" "$archive"
