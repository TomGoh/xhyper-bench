#!/usr/bin/env bash
# Offline build. Acquire and review the five locked upstream archives first.
set -euo pipefail
src=$(realpath "$(dirname "$0")")
cache=$(realpath "${1:?source directory}")
mkdir "${2:?new output directory}"
out=$(realpath "$2")
mkdir "$out"/bin
arch=${3:-aarch64}
case "$arch" in
  aarch64) cc=aarch64-linux-gnu-gcc; target=(--host=aarch64-linux-gnu);;
  native) cc=cc; target=();;
  *) echo "expected aarch64 or native" >&2;exit 2;;
esac
export CC="$cc"
for lock in resident additional;do
  while read -r hash name url;do
    (cd "$cache"; printf '%s  %s\n' "$hash" "$name" | sha256sum -c -)
    dir="$out/${name%%[_.]*}"
    mkdir "$dir"
    tar -xzf "$cache/$name" --strip-components=1 -C "$dir"
  done < "$src/$lock.lock"
done
"$cc" --version >"$out/compiler.txt"
(
  cd "$out/fio"
  ./configure --cc="$cc" --build-static --disable-shm --disable-http --disable-numa --disable-rbd --disable-libnfs
  make -j3 fio
  cp fio "$out/bin/"
)
(
  cd "$out/fsmark"
  make -j2 CC="$cc" CFLAGS="-std=gnu11 -O2 -D_FILE_OFFSET_BITS=64 -fcommon"
  cp fs_mark "$out/bin/"
)
(
  cd "$out/iperf3"
  ./configure "${target[@]}" --enable-static-bin --disable-shared --without-openssl
  make -j3 CFLAGS="-O2 -std=gnu11"
  cp src/iperf3 "$out/bin/"
)
(
  cd "$out/netperf"
  sh autogen.sh
  cp "$out"/iperf3/config/{config.guess,config.sub} .
  mkdir -p build/src
  cp src/netperf_version.h.in build/src/
  cd build
  CFLAGS="-std=gnu11 -O2 -fcommon -D_GNU_SOURCE" LDFLAGS=-static ../configure "${target[@]}" --disable-omni
  make -C src -j3
  cd src
  "$cc" -O2 -Wall -Wextra -Werror -std=gnu11 -c "$src/netserver_pair.c" -o pair.o
  "$cc" -static -o "$out/bin/netserver-pair" -Wl,--wrap=bind,--wrap=accept pair.o netserver.o netlib.o \
    netsh.o nettest_bsd.o nettest_dlpi.o nettest_unix.o nettest_xti.o nettest_sctp.o nettest_sdp.o \
    nettest_omni.o net_uuid.o dscp.o netcpu_procstat.o -lm
  cp netperf "$out/bin/"
)
(
  cd "$out/coremark"
  "$cc" -std=gnu11 -O2 -Ilinux -Iposix -I. -DFLAGS_STR='"-O2 -static -std=gnu11"' -DITERATIONS=0 \
     -DPERFORMANCE_RUN=1 core_list_join.c core_main.c core_matrix.c core_state.c core_util.c posix/core_portme.c \
     -static -lrt -o "$out/bin/coremark"
)
(cd "$out/bin"; sha256sum * > ../SHA256SUMS; file *)
