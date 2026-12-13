#!/usr/bin/env bash
# Build the pinned Linux workloads for a test initrd without running any target binary.
set -euo pipefail
export LC_ALL=C
cc=${CC:-aarch64-linux-gnu-gcc}
case "$("$cc" -dumpmachine)" in
    aarch64*-linux-gnu) arch=arm64; triple=aarch64-linux-gnu ;;
    x86_64*-linux-gnu) arch=amd64; triple=x86_64-linux-gnu ;;
    *) echo "Expected a Linux GNU toolchain (aarch64 or x86_64)" >&2; exit 2 ;;
esac
lock=$(dirname "$(realpath "$0")")/sources.lock
out=$(realpath -m "${1:?usage: build.sh OUTPUT_ROOT [SOURCE_CACHE]}")
cache=$(realpath -m "${2:-$out/sources}")
mkdir -p "$cache" "$out"
tmp=$(mktemp -d "$out/.build.XXXXXXXX")
trap 'rm -rf -- "$tmp"' EXIT
bin=$tmp/bin
mkdir "$bin" "$tmp/sysroot"

while read -r sha name url; do
    case "$name" in *.deb) [[ $name == *_"$arch".deb ]] || continue ;; esac
    if [[ ! -f $cache/$name ]]; then
        curl -fsSL --max-time 90 --retry 2 "$url" -o "$tmp/download"
        echo "$sha  $tmp/download" | sha256sum --check
        mv "$tmp/download" "$cache/$name"
    fi
    echo "$sha  $cache/$name" | sha256sum --check
    case "$name" in
        *.deb) dpkg-deb -x "$cache/$name" "$tmp/sysroot" ;;
        *.tar.*) tar -xf "$cache/$name" -C "$tmp" ;;
    esac
done < "$lock"

cd "$tmp"
inc="$tmp/sysroot/usr/include"
flags=(-static -O2 -std=gnu11)
ub=byte-unixbench-986b674a1e50eedd944bc08d6bdc8be925b2bc65/UnixBench/src
"$cc" -static -std=gnu89 -O3 -ffast-math -DREG=register -DHZ=100 \
    "$ub"/dhry_{1,2}.c -o "$bin/dhry2reg"
"$cc" -static -std=gnu89 -O3 -ffast-math -DDP -DGTODay -DUNIXBENCH \
    "$ub"/whets.c -lm -o "$bin/whetstone-double"
"$cc" "${flags[@]}" -DSTREAM_ARRAY_SIZE=8388608 -DNTIMES=10 "$cache/stream.c" -lm -o "$bin/stream"
"$cc" "${flags[@]}" -D_GNU_SOURCE -D_LARGEFILE_SOURCE -D_FILE_OFFSET_BITS=64 \
    "$cache/schbench.c" -lpthread -lm -o "$bin/schbench"
(
    cd rt-tests-2.10/src
    "$cc" "${flags[@]}" -D_GNU_SOURCE -Iinclude -DVERSION=2.10 hackbench/hackbench.c -lpthread -lrt -o "$bin/hackbench"
    "$cc" "${flags[@]}" -D_GNU_SOURCE -Iinclude -I"$inc" -DVERSION=2.10 cyclictest/cyclictest.c \
        lib/rt-{error,get_cpu,sched,utils,numa}.c lib/histogram.c "$tmp/sysroot/usr/lib/$triple/libnuma.a" \
        -lpthread -lrt -ldl -o "$bin/cyclictest"
)
(
    cd lmbench-*/src
    flags+=(-I"$inc/tirpc" -DHAVE_uint64_t -DHAVE_int64_t -DHAVE_SCHED_SETAFFINITY)
    "$cc" "${flags[@]}" -c lib_{timing,mem,stats,debug,sched}.c getopt.c
    for tool in lat_syscall lat_proc lat_ctx lat_pipe lat_mem_rd; do
        "$cc" "${flags[@]}" "$tool.c" ./*.o -lm -o "$bin/$tool"
    done
)
dest=$out/opt/xhyper-bench
mkdir -p "$dest/bin"
install -m 755 "$bin"/* "$dest/bin"
cd "$dest"
sha256sum bin/* > SHA256SUMS
"$cc" --version > compiler.txt
cp "$lock" .
