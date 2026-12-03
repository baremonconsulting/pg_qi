#!/usr/bin/env bash
set -euo pipefail
umask 077

scripts=$(cd "$(dirname "$0")" && pwd)
workspace=$(realpath -m "${1:?usage: build.sh NEW_WORK_DIRECTORY}")
taobench=a122cfd7a634fe0c99a1a57736d52517481d2501
profiles=f77b832efb7d2d0444a4f8bfec8c819afcb06f3e
mkdir -- "$workspace"

checkout() {
    local url=$1 revision=$2 directory=$3
    git init -q "$directory"
    GIT_TERMINAL_PROMPT=0 git -C "$directory" fetch --depth=1 "$url" "$revision"
    git -C "$directory" checkout --detach FETCH_HEAD
    test "$(git -C "$directory" rev-parse HEAD)" = "$revision"
}

checkout https://github.com/audreyccheng/taobench.git "$taobench" "$workspace/upstream"
checkout https://github.com/facebookresearch/taobench-data.git "$profiles" "$workspace/profiles"
git -C "$workspace/upstream" apply --check "$scripts/postgres.patch"
git -C "$workspace/upstream" apply "$scripts/postgres.patch"

cmake -S "$workspace/upstream" -B "$workspace/build" \
    -DWITH_YUGABYTE=ON -DCMAKE_BUILD_TYPE=Release \
    -DPG_QI_TAOBENCH_OVERLAY="$scripts/overlay"
cmake --build "$workspace/build" --parallel "${TAOBENCH_BUILD_JOBS:-2}"
{
    printf 'taobench=%s\nprofiles=%s\n' "$taobench" "$profiles"
    compiler=$(sed -n 's/^CMAKE_CXX_COMPILER:FILEPATH=//p' "$workspace/build/CMakeCache.txt")
    "$compiler" --version | sed -n '1p'
    printf '#include <pqxx/version>\n' | "$compiler" -dM -E -x c++ - |
        awk '$2 == "PQXX_VERSION" {print "libpqxx_header_version=" $3}'
    sha256sum "$scripts/postgres.patch" "$scripts"/overlay/* \
        "$workspace/profiles/workloads/workload_a.json" "$workspace/upstream/src/workload_o.json" \
        "$workspace/build/taobench"
    ldd "$workspace/build/taobench"
} >"$workspace/build-identity.txt"
