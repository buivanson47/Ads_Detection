#!/usr/bin/env bash
# restreamer.sh
# Dual-output transport stream processor utilizing FFmpeg and TSDuck for real-time SCTE-35 injection.

set -euo pipefail

INPUT_IP="${1}"
INPUT_PORT="${2}"
OUTPUT_IP="${3}"
OUTPUT_PORT="${4}"
LOCAL_IP="${5}"
IFACE="${6}"
MUXRATE="${7}"
SPOOL_DIR="${8}"
SCTE35_PID="${9}"
TTL="${10}"
PTS_PID="${11}"
SERVICE_ID="${12}"
FRAME_FIFO="${13}"
POLL_MS="${14}"

TS_FIFO="/tmp/ts_pipe_$$"

cleanup() {
    kill "${FFMPEG_PID}" 2>/dev/null || true
    kill "${TSP_PID}" 2>/dev/null || true
    wait "${FFMPEG_PID}" 2>/dev/null || true
    wait "${TSP_PID}" 2>/dev/null || true
    rm -f "${TS_FIFO}" "${FRAME_FIFO}" 2>/dev/null || true
}
trap cleanup SIGINT SIGTERM EXIT

rm -f "${TS_FIFO}" "${FRAME_FIFO}" 2>/dev/null || true
mkfifo "${TS_FIFO}"
mkfifo "${FRAME_FIFO}"

mkdir -p "${SPOOL_DIR}"
rm -f "${SPOOL_DIR}"/*.xml "${SPOOL_DIR}"/.w_*.tmp 2>/dev/null || true

INPUT_URL="udp://@${INPUT_IP}:${INPUT_PORT}?reuse=1&fifo_size=5000000&overrun_nonfatal=1"

ffmpeg \
    -hide_banner -loglevel warning \
    -fflags +genpts+discardcorrupt \
    -err_detect ignore_err \
    -i "${INPUT_URL}" \
    -map 0 -c copy -f mpegts -muxrate "${MUXRATE}" -y "${TS_FIFO}" \
    -map 0:v:0 -c:v rawvideo -pix_fmt bgr24 \
    -vf "scale=640:-2" \
    -f rawvideo -y "${FRAME_FIFO}" &
FFMPEG_PID=$!

sleep 2

tsp \
    --bitrate="${MUXRATE}" \
    --max-flushed-packets=7 \
    --max-input-packets=1000 \
    -I file "${TS_FIFO}" \
    -P regulate --bitrate="${MUXRATE}" --packet-burst=7 \
    -P pcrbitrate \
    -P spliceinject --pid "${SCTE35_PID}" --pts-pid "${PTS_PID}" --files "${SPOOL_DIR}/*.xml" --poll-interval "${POLL_MS}" --delete-files \
    -P pmt --service "${SERVICE_ID}" --add-pid "${SCTE35_PID}/0x86" \
    -P continuity --pid "${SCTE35_PID}" \
    -P continuity --pid "${SCTE35_PID}" \
    -P splicemonitor --all --display-commands \
    -O ip "${OUTPUT_IP}:${OUTPUT_PORT}" --local-address="${LOCAL_IP}" --ttl="${TTL}" --packet-burst=1 &
TSP_PID=$!

while true; do
    sleep 3
    if ! kill -0 "${TSP_PID}" 2>/dev/null; then
        exit 1
    fi
    if ! kill -0 "${FFMPEG_PID}" 2>/dev/null; then
        sleep 3
        [ -p "${TS_FIFO}" ] || mkfifo "${TS_FIFO}"
        [ -p "${FRAME_FIFO}" ] || mkfifo "${FRAME_FIFO}"
        
        ffmpeg -hide_banner -loglevel warning \
            -fflags +genpts+discardcorrupt -err_detect ignore_err \
            -i "${INPUT_URL}" \
            -map 0 -c copy -f mpegts -muxrate "${MUXRATE}" -y "${TS_FIFO}" \
            -map 0:v:0 -c:v rawvideo -pix_fmt bgr24 \
            -vf "scale=640:-2" \
            -f rawvideo -y "${FRAME_FIFO}" &
        FFMPEG_PID=$!
    fi
done