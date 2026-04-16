#!/usr/bin/env bash
# run_scte35.sh
# Usage: ./run_scte35.sh <input_ip:port> <output_ip:port> <muxrate>
# Example: ./run_scte35.sh 237.19.204.169:5507 239.255.0.2:5001 15000000

set -euo pipefail

if [ $# -lt 3 ]; then
    echo "Usage: $0 <input_ip:port> <output_ip:port> <muxrate>"
    echo "Example: $0 237.19.204.169:5507 239.255.0.2:5001 15000000"
    exit 1
fi

INPUT_IP="${1%%:*}"
INPUT_PORT="${1##*:}"
OUTPUT_IP="${2%%:*}"
OUTPUT_PORT="${2##*:}"
MUXRATE="$3"

if [ -z "$INPUT_IP" ] || [ -z "$INPUT_PORT" ] || [ -z "$OUTPUT_IP" ] || [ -z "$OUTPUT_PORT" ]; then
    echo "[ERROR] Invalid address format. Use ip:port"
    exit 1
fi

LOCAL_IP=""
IFACE=""
TTL="1"
SERVICE_ID=""
PTS_PID=""
SCTE35_PID=""
ANALYZE_DURATION="8"

SPOOL_DIR="/spool/scte35"
SPOOL_POLL_MS="100"
FRAME_FIFO="/tmp/scte35_frame_pipe"

REF_FOLDER="$(cd "$(dirname "$0")" && pwd)/images"
DEFAULT_DURATION="60"
SKIP_FRAMES="4"
PROCESSING_WIDTH="640"
COOLDOWN="0"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LOG_DIR="${SCRIPT_DIR}/logs"

for bin in tsp ffmpeg python3; do
    command -v "${bin}" >/dev/null 2>&1 || { echo "[ERROR] ${bin} not found"; exit 1; }
done
[ -f "${SCRIPT_DIR}/restreamer.sh" ]      || { echo "[ERROR] restreamer.sh not found"; exit 1; }
[ -f "${SCRIPT_DIR}/main_controller.py" ] || { echo "[ERROR] main_controller.py not found"; exit 1; }
[ -f "${SCRIPT_DIR}/stream_analyzer.py" ] || { echo "[ERROR] stream_analyzer.py not found"; exit 1; }
[ -d "${REF_FOLDER}" ]                    || { echo "[ERROR] images/ not found"; exit 1; }

chmod +x "${SCRIPT_DIR}/restreamer.sh"
mkdir -p "${LOG_DIR}"

sudo sysctl -w net.core.rmem_max=134217728      2>/dev/null || true
sudo sysctl -w net.core.wmem_max=134217728      2>/dev/null || true
sudo sysctl -w net.core.netdev_max_backlog=5000 2>/dev/null || true

echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "[STEP 1] Analyzing ${INPUT_IP}:${INPUT_PORT} (${ANALYZE_DURATION}s)..."
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

ANALYZE_JSON=$(python3 "${SCRIPT_DIR}/stream_analyzer.py" \
    --input-ip "${INPUT_IP}" --input-port "${INPUT_PORT}" \
    ${LOCAL_IP:+--local-ip "$LOCAL_IP"} \
    ${IFACE:+--interface "$IFACE"} \
    --duration "${ANALYZE_DURATION}" --json 2>"${LOG_DIR}/analyzer.log")

if [ -z "${ANALYZE_JSON}" ]; then
    echo "[ERROR] Stream analysis failed — check ${LOG_DIR}/analyzer.log"
    exit 1
fi

_jq() {
    echo "${ANALYZE_JSON}" | python3 -c "import sys,json; print(json.load(sys.stdin).get('$1','$2'))"
}

D_SID=$(_jq service_id 0)
D_VPID=$(_jq video_pid 0)
D_VPID_HEX=$(_jq video_pid_hex "0x0100")
D_SCTE=$(_jq scte35_pid 3000)
D_LIP=$(_jq local_ip "0.0.0.0")
D_IF=$(_jq interface "eth0")
D_SNAME=$(_jq service_name "")
D_VCODEC=$(_jq video_codec "")
D_VRES=$(_jq video_resolution "")
D_BR=$(_jq bitrate 0)

if [ "${D_SID}" = "0" ] || [ "${D_VPID}" = "0" ]; then
    echo "[ERROR] Cannot detect: Service=${D_SID} Video=${D_VPID}"
    exit 1
fi

SERVICE_ID="${SERVICE_ID:-$D_SID}"
PTS_PID="${PTS_PID:-$D_VPID_HEX}"
SCTE35_PID="${SCTE35_PID:-$D_SCTE}"
LOCAL_IP="${LOCAL_IP:-$D_LIP}"
IFACE="${IFACE:-$D_IF}"

ip route show | grep -q "224.0.0.0/4" \
    || sudo ip route add 224.0.0.0/4 dev "${IFACE}" 2>/dev/null || true

echo ""
echo "┌─────────────────────────────────────────────────────────────────────┐"
echo "│ DETECTED                                                           │"
echo "├──────────────┬──────────────────────────────────────────────────────┤"
printf "│ %-12s │ %-52s │\n" "Service"     "${SERVICE_ID} — ${D_SNAME}"
printf "│ %-12s │ %-52s │\n" "Video"       "${D_VPID} (${PTS_PID}) — ${D_VCODEC} ${D_VRES}"
printf "│ %-12s │ %-52s │\n" "SCTE-35"     "${SCTE35_PID}"
printf "│ %-12s │ %-52s │\n" "Content BR"  "${D_BR} b/s"
printf "│ %-12s │ %-52s │\n" "Muxrate"     "${MUXRATE} b/s (CBR)"
printf "│ %-12s │ %-52s │\n" "Network"     "${LOCAL_IP} (${IFACE})"
echo "└──────────────┴──────────────────────────────────────────────────────┘"
echo ""
echo "${ANALYZE_JSON}" > "${LOG_DIR}/detected_params.json"

echo "[STEP 2] Setting up tmpfs spool..."
sudo mkdir -p "${SPOOL_DIR}"
if ! mount | grep -q "${SPOOL_DIR}"; then
    sudo mount -t tmpfs -o size=10M,mode=1777 tmpfs "${SPOOL_DIR}"
fi
sudo chown "${USER}" "${SPOOL_DIR}"
rm -f "${SPOOL_DIR}"/*.xml "${SPOOL_DIR}"/.w_*.tmp 2>/dev/null || true
echo "[OK] ${SPOOL_DIR} (tmpfs)"

echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "[STEP 3] Starting pipeline..."
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

RESTREAMER_PID=""
CONTROLLER_PID=""
TAIL_PID=""

cleanup() {
    echo ""
    echo "[INFO] Stopping..."
    [ -n "${RESTREAMER_PID}" ]  && kill -- -"${RESTREAMER_PID}" 2>/dev/null || true
    [ -n "${CONTROLLER_PID}" ] && kill -- -"${CONTROLLER_PID}" 2>/dev/null || true
    [ -n "${TAIL_PID}" ]       && kill "${TAIL_PID}"            2>/dev/null || true
    rm -f "${FRAME_FIFO}" 2>/dev/null || true
    rm -f "${SPOOL_DIR}"/*.xml "${SPOOL_DIR}"/.w_*.tmp 2>/dev/null || true
    wait 2>/dev/null || true
    echo "[INFO] Stopped."
}
trap cleanup SIGINT SIGTERM EXIT

setsid "${SCRIPT_DIR}/restreamer.sh" \
    "${INPUT_IP}"    "${INPUT_PORT}"  \
    "${OUTPUT_IP}"   "${OUTPUT_PORT}" \
    "${LOCAL_IP}"    "${IFACE}"       \
    "${MUXRATE}"     "${SPOOL_DIR}"   \
    "${SCTE35_PID}"  "${TTL}"         \
    "${PTS_PID}"     "${SERVICE_ID}"  \
    "${FRAME_FIFO}"  "${SPOOL_POLL_MS}" \
    > "${LOG_DIR}/restreamer.log" 2>&1 &
RESTREAMER_PID=$!
sleep 4

if ! kill -0 "${RESTREAMER_PID}" 2>/dev/null; then
    echo "[ERROR] Restreamer failed — check ${LOG_DIR}/restreamer.log"
    exit 1
fi

setsid python3 "${SCRIPT_DIR}/main_controller.py" \
    --input-ip          "${INPUT_IP}"          \
    --input-port        "${INPUT_PORT}"        \
    --local-ip          "${LOCAL_IP}"          \
    --output-ip         "${OUTPUT_IP}"         \
    --output-port       "${OUTPUT_PORT}"       \
    --frame-fifo        "${FRAME_FIFO}"        \
    --frame-width       "${PROCESSING_WIDTH}"  \
    --spool-dir         "${SPOOL_DIR}"         \
    --scte35-pid        "${SCTE35_PID}"        \
    --ref-folder        "${REF_FOLDER}"        \
    --default-duration  "${DEFAULT_DURATION}"  \
    --skip-frames       "${SKIP_FRAMES}"       \
    --processing-width  "${PROCESSING_WIDTH}"  \
    --cooldown          "${COOLDOWN}"          \
    > "${LOG_DIR}/controller.log" 2>&1 &
CONTROLLER_PID=$!
sleep 4

kill -0 "${RESTREAMER_PID}" 2>/dev/null \
    || { echo "[ERROR] Restreamer died — check ${LOG_DIR}/restreamer.log"; exit 1; }
kill -0 "${CONTROLLER_PID}" 2>/dev/null \
    || { echo "[ERROR] Controller died — check ${LOG_DIR}/controller.log"; exit 1; }

echo ""
echo "┌─────────────────────────────────────────────────────────────────────┐"
echo "│ PIPELINE RUNNING                                                   │"
echo "├─────────────────────────────────────────────────────────────────────┤"
printf "│ %-67s │\n" "Input:  ${INPUT_IP}:${INPUT_PORT}"
printf "│ %-67s │\n" "Output: ${OUTPUT_IP}:${OUTPUT_PORT} (CBR ${MUXRATE} bps)"
printf "│ %-67s │\n" "Spool:  ${SPOOL_DIR} (tmpfs)"
printf "│ %-67s │\n" "Service=${SERVICE_ID} pts=${PTS_PID} SCTE-35=${SCTE35_PID}"
echo "│ Ctrl+C to stop                                                    │"
echo "└─────────────────────────────────────────────────────────────────────┘"
echo ""

tail -qF "${LOG_DIR}/controller.log" "${LOG_DIR}/restreamer.log" 2>/dev/null &
TAIL_PID=$!

while true; do
    sleep 5
    kill -0 "${RESTREAMER_PID}" 2>/dev/null || { echo "[ERROR] Restreamer died"; exit 1; }
    kill -0 "${CONTROLLER_PID}" 2>/dev/null || { echo "[ERROR] Controller died"; exit 1; }
done
