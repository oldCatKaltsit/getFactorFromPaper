#!/usr/bin/env bash
# 7x24 rolling cycle: 3h factor mining (hourly GitHub Pages push at 1h/2h/3h) -> 1.5h RSI
set -uo pipefail

export TZ=${TZ:-Asia/Shanghai}
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
export PYTHONDONTWRITEBYTECODE=1

MINER_DIR=${MINER_DIR:-/opt/quantparaMining/agentParaSearch}
RSI_DIR=${RSI_DIR:-/opt/quantparaMining/rsi-runner}
PYTHON_BIN=${PYTHON_BIN:-$MINER_DIR/.venv/bin/python}
ENV_FILE=${ENV_FILE:-/root/.rsi.env}
LOG_FILE=${LOG_FILE:-/opt/quantparaMining/session_7x24_3h_mine_1h30_rsi.log}
LOCK_FILE=${LOCK_FILE:-/opt/quantparaMining/quant-7x24-cycle.lock}

MINE_DURATION_SEC=${MINE_DURATION_SEC:-10800}   # 3 hours
RSI_DURATION_SEC=${RSI_DURATION_SEC:-5400}      # 1.5 hours
PAGES_INTERVAL_SEC=${PAGES_INTERVAL_SEC:-3600}  # 1 hour
MINE_WORKERS=${MINE_WORKERS:-15}
RSI_CONFIG=${RSI_CONFIG:-config.local.json}
RSI_DATASET=${RSI_DATASET:-datasets/v1}

if [[ ${1:-} == "--dry-run" ]]; then
    echo "7x24 Cycle Dry-Run: TZ=$TZ MINE=${MINE_DURATION_SEC}s (workers=$MINE_WORKERS, pages every ${PAGES_INTERVAL_SEC}s + phase end) -> RSI=${RSI_DURATION_SEC}s"
    echo "MINER_DIR=$MINER_DIR RSI_DIR=$RSI_DIR PYTHON_BIN=$PYTHON_BIN LOCK=$LOCK_FILE"
    exit 0
fi

mkdir -p "$(dirname "$LOG_FILE")"
exec >> "${LOG_FILE}" 2>&1

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"
}

# Single-instance guard
exec 9>>"${LOCK_FILE}"
if ! flock -n 9; then
    log "[ABORT] Another quant-7x24-cycle instance holds ${LOCK_FILE}."
    exit 1
fi

if [[ -f "${ENV_FILE}" ]]; then
    set -a
    # shellcheck disable=SC1090
    source "${ENV_FILE}"
    set +a
fi

WATCHER_PID=""
CHILD_PID=""

cleanup() {
    trap '' TERM INT
    log "[SIGNAL] Graceful shutdown requested..."
    if [[ -n "${WATCHER_PID}" ]]; then
        kill "${WATCHER_PID}" 2>/dev/null || true
        wait "${WATCHER_PID}" 2>/dev/null || true
    fi
    if [[ -n "${CHILD_PID}" ]]; then
        touch "${MINER_DIR}/runs/STOP" 2>/dev/null || true
        kill -TERM "${CHILD_PID}" 2>/dev/null || true
        wait "${CHILD_PID}" 2>/dev/null || true
    fi
    exit 0
}
trap cleanup TERM INT

push_pages_snapshot() {
    local label="$1"
    local sig_file="${MINER_DIR}/runs/.last_pages_sig"
    local cur_sig
    cur_sig=$("${PYTHON_BIN}" -c "import sqlite3; c=sqlite3.connect('file:${MINER_DIR}/runs/state.sqlite?mode=ro', uri=True); f=c.execute('SELECT count(*) FROM factors').fetchone()[0]; a=c.execute('SELECT count(*) FROM articles').fetchone()[0]; print(f'{f}:{a}')" 2>/dev/null || echo "")
    if [[ -n "${cur_sig}" && -f "${sig_file}" && "$(cat "${sig_file}" 2>/dev/null)" == "${cur_sig}" ]]; then
        log "[PAGES][${label}] Unchanged (${cur_sig} factors:articles), skipping empty push."
        return 0
    fi
    log "[PAGES][${label}] Exporting and pushing sanitized snapshot to gh-pages..."
    (
        cd "${MINER_DIR}"
        "${PYTHON_BIN}" scripts/export_pages_snapshot.py --push
    )
    local rc=$?
    if [[ "${rc}" -eq 0 && -n "${cur_sig}" ]]; then
        printf '%s\n' "${cur_sig}" > "${sig_file}"
    fi
    log "[PAGES][${label}] Snapshot push exited with rc=${rc}"
    return 0
}

run_mining_3h() {
    local cycle="$1"

    if ! systemctl is-active --quiet odl-hybrid.service 2>/dev/null; then
        log "[CYCLE ${cycle}][MINE] odl-hybrid.service not active; attempting restart..."
        systemctl restart odl-hybrid.service 2>/dev/null || true
        sleep 10
    fi

    rm -f "${MINER_DIR}/runs/STOP"

    local start_ts
    start_ts=$(date +%s)
    local end_ts=$(( start_ts + MINE_DURATION_SEC ))
    local sub=0

    # Background hourly ticker: pushes at Hour 1 and Hour 2 during the 3h mining phase.
    # Hour 3 push executes synchronously right after mining ends.
    (
        local hour_idx=1
        local max_bg_pushes=$(( (MINE_DURATION_SEC / PAGES_INTERVAL_SEC) - 1 ))
        while [ "${hour_idx}" -le "${max_bg_pushes}" ]; do
            sleep "${PAGES_INTERVAL_SEC}"
            push_pages_snapshot "Cycle ${cycle} Hour ${hour_idx}"
            hour_idx=$(( hour_idx + 1 ))
        done
    ) 9>&- &
    WATCHER_PID=$!

    while true; do
        local now
        now=$(date +%s)
        local rem=$(( end_ts - now ))
        if [ "${rem}" -le 30 ]; then
            break
        fi
        sub=$(( sub + 1 ))
        local rem_min=$(( (rem + 59) / 60 ))
        log "[CYCLE ${cycle}][MINE #${sub}] Starting factor mining: remaining=${rem}s (${rem_min}m), workers=${MINE_WORKERS}"
        cd "${MINER_DIR}"
        set +e
        timeout -k 45s "$(( rem + 60 ))s" \
            "${PYTHON_BIN}" -m src.runner run \
            --daemon \
            --duration-minutes "${rem_min}" \
            --workers "${MINE_WORKERS}" 9>&- &
        CHILD_PID=$!
        wait "${CHILD_PID}"
        local rc=$?
        CHILD_PID=""
        set -e
        log "[CYCLE ${cycle}][MINE #${sub}] Exited with rc=${rc}"

        now=$(date +%s)
        if [ "${now}" -lt $(( end_ts - 30 )) ]; then
            log "[CYCLE ${cycle}][MINE] Remaining $(( end_ts - now ))s; restarting in 10s..."
            sleep 10
        fi
    done

    if [[ -n "${WATCHER_PID}" ]]; then
        kill "${WATCHER_PID}" 2>/dev/null || true
        wait "${WATCHER_PID}" 2>/dev/null || true
        WATCHER_PID=""
    fi

    local final_hour=$(( MINE_DURATION_SEC / PAGES_INTERVAL_SEC ))
    push_pages_snapshot "Cycle ${cycle} Hour ${final_hour} (End of 3h Mining)"
    log "[CYCLE ${cycle}][MINE COMPLETE] elapsed=$(( $(date +%s) - start_ts ))s"
}

run_rsi_90m() {
    local cycle="$1"
    local start_ts
    start_ts=$(date +%s)
    local end_ts=$(( start_ts + RSI_DURATION_SEC ))
    local sub=0

    while true; do
        local now
        now=$(date +%s)
        local rem=$(( end_ts - now ))
        # Avoid launching a short tail RSI run that cannot finish baseline Dev + Holdout (<25m).
        if [ "${rem}" -lt 1500 ]; then
            if [ "${sub}" -gt 0 ]; then
                if [ "${rem}" -gt 0 ]; then
                    log "[CYCLE ${cycle}][RSI] Remaining ${rem}s (<25m) after ${sub} run(s); waiting out window instead of short restart."
                    sleep "${rem}"
                fi
                break
            elif [ "${rem}" -le 60 ]; then
                break
            fi
        fi
        sub=$(( sub + 1 ))
        local rem_min=$(( (rem + 59) / 60 ))
        local reserve_min=0
        if [ "${rem_min}" -ge 25 ]; then
            reserve_min=10
        elif [ "${rem_min}" -ge 15 ]; then
            reserve_min=5
        fi
        log "[CYCLE ${cycle}][RSI #${sub}] Starting RSI Scheme A: remaining=${rem}s (${rem_min}m), reserve=${reserve_min}m"
        cd "${RSI_DIR}"
        set +e
        timeout -k 60s "$(( rem + 60 ))s" \
            env PYTHON_BIN="${PYTHON_BIN}" \
            ./scripts/run_nightly.sh \
            --config "${RSI_CONFIG}" \
            --mode prompt \
            --dataset "${RSI_DATASET}" \
            --max-iters 999 \
            --max-wall-minutes "${rem_min}" \
            --max-consecutive-failures 999 \
            --finalize-reserve-minutes "${reserve_min}" \
            --run-holdout \
            --push 9>&- &
        CHILD_PID=$!
        wait "${CHILD_PID}"
        local rc=$?
        CHILD_PID=""
        set -e
        log "[CYCLE ${cycle}][RSI #${sub}] Exited with rc=${rc}"

        now=$(date +%s)
        if [ "${now}" -lt $(( end_ts - 1500 )) ]; then
            log "[CYCLE ${cycle}][RSI] Remaining $(( end_ts - now ))s (>=25m); restarting in 10s..."
            sleep 10
        fi
    done
    log "[CYCLE ${cycle}][RSI COMPLETE] elapsed=$(( $(date +%s) - start_ts ))s"
}

log "============================================================"
log "7x24 ROLLING CYCLE STARTED: 3h Mining (hourly Pages push) -> 1.5h RSI"
log "============================================================"

CYCLE=0
while true; do
    CYCLE=$(( CYCLE + 1 ))
    log "==================== CYCLE ${CYCLE} START ===================="
    run_mining_3h "${CYCLE}"
    run_rsi_90m "${CYCLE}"
    log "==================== CYCLE ${CYCLE} DONE ====================="
    sleep 5
done
