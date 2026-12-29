#!/usr/bin/env bash
# Linux: bash scripts/run_dual_loop_24x7.sh [--dry-run]
# Override times as HH:MM and paths as absolute paths. The miner reads
# config.json by default. Set scheduler.domestic_ratio to 1.0 there as well.
set -euo pipefail

export TZ=${TZ:-Asia/Shanghai}
MINING_START=${MINING_START:-08:30}
RSI_START=${RSI_START:-00:30}
MINER_DIR=${MINER_DIR:-$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)}
RUN_DIR=${RUN_DIR:-$MINER_DIR/runs}
RSI_DIR=${RSI_DIR:-$MINER_DIR/../rsi-runner}
RSI_SCRIPT=${RSI_SCRIPT:-$RSI_DIR/scripts/run_nightly.sh}
LOCK_FILE=${LOCK_FILE:-$RUN_DIR/dual-loop.lock}
STOP=$RUN_DIR/STOP
marker=quant-dual-loop
miner=("${PYTHON_BIN:-python3}" -u -m src.runner --db "$RUN_DIR/state.sqlite"
       --cache "$RUN_DIR/.cache" --output "$RUN_DIR/outputs")
if [[ -n ${CONFIG_FILE:-} ]]; then
    miner+=(--config "$CONFIG_FILE")
fi
miner+=(run --daemon)

seconds_of_day() {
    if [[ ! $1 =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]]; then
        echo "Invalid HH:MM time: $1" >&2
        return 2
    fi
    echo $((10#${1:0:2} * 3600 + 10#${1:3:2} * 60))
}

mining=$(seconds_of_day "$MINING_START")
rsi=$(seconds_of_day "$RSI_START")
if (( mining == rsi )); then
    echo "MINING_START and RSI_START must differ" >&2
    exit 2
fi

# Use wall time on every check so restarts and windows spanning midnight work.
window() {
    local clock now
    clock=$(date +%H%M%S)
    now=$((10#${clock:0:2} * 3600 + 10#${clock:2:2} * 60 + 10#${clock:4:2}))
    until_mining=$(((mining - now + 86400) % 86400))
    until_rsi=$(((rsi - now + 86400) % 86400))
    if (( until_mining == 0 || (until_rsi > 0 && until_rsi < until_mining) )); then
        phase=mining
        remaining=$until_rsi
    else
        phase=rsi
        remaining=$until_mining
    fi
}

if [[ $# == 1 && $1 == --dry-run ]]; then
    window
    echo "TZ=$TZ current=$phase remaining=${remaining}s lock=$LOCK_FILE"
    printf '%s-%s mining in %s:' "$MINING_START" "$RSI_START" "$MINER_DIR"
    printf ' %q' "${miner[@]}"
    printf '\n%s-%s RSI in %s: create %s, wait for miner, bash %q, resume at %s\n' \
        "$RSI_START" "$MINING_START" "$RSI_DIR" "$STOP" "$RSI_SCRIPT" "$MINING_START"
    exit 0
elif (( $# )); then
    echo "Usage: $0 [--dry-run]" >&2
    exit 2
fi

mkdir -p -- "$RUN_DIR"
exec 9>>"$LOCK_FILE"
flock -n 9 || { echo "Cannot acquire dual-loop lock: $LOCK_FILE" >&2; exit 1; }
exec 8>>"$RUN_DIR/scheduler.lock"

# Never clear a manual pause or a STOP written by the miner's budget guard.
pause_miner() {
    if [[ ! -e $STOP ]]; then
        (set -C; echo "$marker" > "$STOP") || [[ -e $STOP ]]
    fi
}

resume_miner() {
    if [[ -f $STOP && ! -L $STOP && $(<"$STOP") == "$marker" ]]; then
        rm -- "$STOP"
    fi
}

miner_pid=
rsi_pid=
shutdown() {
    trap '' TERM INT
    if [[ -n $miner_pid ]]; then
        pause_miner
        wait "$miner_pid" || true
        resume_miner
    elif [[ -n $rsi_pid ]]; then
        kill -TERM "$rsi_pid" 2>/dev/null || true
        wait "$rsi_pid" || true
    fi
    exit 0
}
trap shutdown TERM INT

rsi_done=0
while true; do
    window
    if [[ $phase == mining ]]; then
        rsi_done=0
        resume_miner
        if [[ ! -e $STOP ]]; then
            echo "$(date -Is) starting miner"
            (cd -- "$MINER_DIR" && exec "${miner[@]}") 8>&- 9>&- &
            miner_pid=$!
            while kill -0 "$miner_pid" 2>/dev/null; do
                window
                if [[ $phase == rsi ]]; then
                    echo "$(date -Is) requesting graceful miner shutdown"
                    pause_miner
                    break
                fi
                sleep "$((remaining < 5 ? remaining : 5))"
            done
            wait "$miner_pid"
            miner_pid=
            window
            if [[ $phase == rsi ]]; then
                continue
            fi
        fi
    elif (( ! rsi_done )); then
        pause_miner
        # Also exclude a separately started daemon using scheduler.exclusive().
        if flock -n 8; then
            echo "$(date -Is) starting RSI for up to ${remaining}s"
            (cd -- "$RSI_DIR" && exec timeout -k 60s "${remaining}s" bash "$RSI_SCRIPT") 8>&- 9>&- &
            rsi_pid=$!
            status=0
            wait "$rsi_pid" || status=$?
            rsi_pid=
            flock -u 8
            echo "$(date -Is) RSI exited with status $status"
            rsi_done=1
            continue
        fi
    fi
    # If RSI finishes early, keep the miner paused until its scheduled window.
    sleep "$((remaining < 5 ? remaining : 5))"
done
