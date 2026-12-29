#!/bin/bash
set -eu
cd "$(dirname "$0")/.."
runtime="$PWD/result/runtime"
unit=doris-kindred-parquet.service
case "${1:-}" in
  start)
    test -s "$runtime/loopback.so"
    systemd-run --user --unit="$unit" --service-type=oneshot --remain-after-exit \
       --working-directory="$runtime" -p MemoryMax=8G -p MemorySwapMax=0 \
       -p LimitNOFILE=655350 -p CPUQuota=400% -p CPUAffinity=2-5 \
       taskset -c 2-5 bash "$PWD/scripts/cluster.sh" launch ;;
  launch)
    cd "$runtime"
    unset http_proxy HTTP_PROXY https_proxy HTTPS_PROXY
    export LD_PRELOAD="$runtime/loopback.so"
    export JAVA_HOME=/home/kindred/software/JDK17
    export PATH="$JAVA_HOME/bin:$PATH"
    export SKIP_CHECK_ULIMIT=true
    ./fe/bin/start_fe.sh --daemon
    ./be/bin/start_be.sh --daemon ;;
  stop) systemctl --user stop "$unit" ;;
  *) echo "Usage: $0 start|stop"; exit 2 ;;
esac
