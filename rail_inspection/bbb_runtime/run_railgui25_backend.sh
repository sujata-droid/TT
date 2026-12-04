#!/bin/bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
LOG_DIR="$ROOT_DIR/bbb_runtime/logs"
SENSOR_LOG="$LOG_DIR/sensor_service.log"
DIAG_JSON="$LOG_DIR/backend_diag.json"
LTE_LOG="$LOG_DIR/lte_setup.log"
MODE="${1:-all}"
export RAIL_CLOUD_URL="${RAIL_CLOUD_URL:-http://20.8.1.15:5173/api/survey}"
export RAIL_CALIBRATION_PASSWORD="${RAIL_CALIBRATION_PASSWORD:-Patil@123}"
export RAIL_SCL_AXIS="${RAIL_SCL_AXIS:-X}"
export RAIL_ENCODER_PPR="${RAIL_ENCODER_PPR:-400}"
export RAIL_WHEEL_DIAMETER_MM="${RAIL_WHEEL_DIAMETER_MM:-50}"
export RAIL_ENCODER_INVERT="${RAIL_ENCODER_INVERT:-0}"
if [ -z "${RAIL_SAMPLING_DISTANCE_M:-}" ] && [ -f "$ROOT_DIR/rail_config.json" ]; then
    RAIL_SAMPLING_DISTANCE_M=$(python3 -c "import json; print(json.load(open('$ROOT_DIR/rail_config.json')).get('sampling_distance_m', 0.25))" 2>/dev/null || echo "0.25")
fi
export RAIL_SAMPLING_DISTANCE_M="${RAIL_SAMPLING_DISTANCE_M:-0.25}"
export RAIL_TWIST_BASE_M="${RAIL_TWIST_BASE_M:-3.0}"
export RAIL_ENCODER_DECODE="${RAIL_ENCODER_DECODE:-2.0}"
export RAIL_ENCODER_FACTOR="${RAIL_ENCODER_FACTOR:-1.025966}"
export RAIL_ENCODER_FORWARD_ONLY="${RAIL_ENCODER_FORWARD_ONLY:-1}"
export RAIL_GAUGE_READ_HZ="${RAIL_GAUGE_READ_HZ:-10}"
if [ -z "${RAIL_GPS_DEVICE:-}" ]; then
    if [ -e /dev/ttyO4 ]; then
        RAIL_GPS_DEVICE=/dev/ttyO4
    else
        RAIL_GPS_DEVICE=/dev/ttyS4
    fi
fi
export RAIL_GPS_DEVICE
export RAIL_CSV_DIR="${RAIL_CSV_DIR:-/home/debian/surveys}"
# This deployment uses the Panasonic laser for Track Gauge.
export RAIL_GAUGE_SOURCE="laser_adc"
# Track Gauge is an absolute 120..280 mm laser window, not a session-relative
# deviation. Force this to prevent an old environment variable restoring the
# legacy display mode.
export RAIL_GAUGE_OUTPUT_MODE="laser_window"
export RAIL_ADC_PATH="${RAIL_ADC_PATH:-/sys/bus/iio/devices/iio:device0/in_voltage0_raw}"
export RAIL_LASER_CAL_FILE="${RAIL_LASER_CAL_FILE:-$ROOT_DIR/laser_cal.json}"
export RAIL_ADC_MAX_RAW="4095"
export RAIL_LASER_MIN_MM="${RAIL_LASER_MIN_MM:-160.0}"
export RAIL_LASER_MAX_MM="${RAIL_LASER_MAX_MM:-0.0}"
export RAIL_LASER_ZERO_MM="${RAIL_LASER_ZERO_MM:-80.0}"
export RAIL_LASER_GAUGE_CENTER_MM="${RAIL_LASER_GAUGE_CENTER_MM:-200.0}"
export RAIL_LASER_DISPLAY_MIN_MM="87.4"
export RAIL_LASER_DISPLAY_MID_MM="162.4"
export RAIL_LASER_DISPLAY_MAX_MM="237.4"
export RAIL_LASER_DISPLAY_OFFSET_MM="87.4"
# MIN (87.4 mm), MID (162.4 mm), and MAX (237.4 mm) reference points
export RAIL_LASER_RAW_AT_MIN="${RAIL_LASER_RAW_AT_MIN:-3936}"
export RAIL_LASER_RAW_AT_MID="${RAIL_LASER_RAW_AT_MID:-0}"
export RAIL_LASER_RAW_AT_MAX="${RAIL_LASER_RAW_AT_MAX:-15}"
export RAIL_LASER_RAW_AT_PLUS40="3936"
export RAIL_LASER_RAW_AT_ZERO="1970"
export RAIL_LASER_RAW_AT_MINUS40="15"
export RAIL_LASER_RAW_AT_PLUS80="3936"
export RAIL_LASER_RAW_AT_MINUS80="15"
export RAIL_LASER_ZERO_RAW="${RAIL_LASER_ZERO_RAW:--1}"
export RAIL_LASER_MPC="${RAIL_LASER_MPC:--0.039072}"
export RAIL_LASER_AUTO_ZERO="0"
export RAIL_LASER_SIGN="${RAIL_LASER_SIGN:--1}"
export RAIL_GAUGE_FACTOR="${RAIL_GAUGE_FACTOR:-1.0}"
export PYTHONDONTWRITEBYTECODE=1

mkdir -p "$LOG_DIR"

if [ "$(id -u)" -eq 0 ]; then
    SUDO=""
else
    SUDO="sudo"
fi

cleanup() {
    if [ -n "${SENSOR_PID:-}" ]; then
        $SUDO kill "$SENSOR_PID" 2>/dev/null || true
        wait "$SENSOR_PID" 2>/dev/null || true
    fi
    pkill -f 'tools/daly_bms.py' 2>/dev/null || true
    $SUDO pkill -x bms_service 2>/dev/null || true
}
trap cleanup EXIT

echo "== RailGUI25 backend runtime =="
echo "root=$ROOT_DIR"
echo "mode=$MODE"
echo "cloud=$RAIL_CLOUD_URL"
echo

echo "[1/8] Verifying files"
python3 -m py_compile "$ROOT_DIR/railgui25.py"
python3 -m py_compile "$ROOT_DIR/bbb_runtime/backend_bridge.py"
python3 -m py_compile "$ROOT_DIR/bbb_runtime/launch_railgui25_backend.py"
python3 -m py_compile "$ROOT_DIR/tools/daly_bms.py"
python3 -m py_compile "$ROOT_DIR/tools/encoder_console_test.py"
make -C "$ROOT_DIR/sensor_board" >/dev/null
echo "ok"
echo

echo "[2/8] Preparing encoder (PRU1 hardware / GPIO fallback)"
if command -v config-pin >/dev/null 2>&1; then
    $SUDO config-pin P8_15 gpio 2>/dev/null || $SUDO config-pin P8_15 default 2>/dev/null || true
    $SUDO config-pin P8_12 gpio 2>/dev/null || $SUDO config-pin P8_12 default 2>/dev/null || true
fi
if [ -f "$ROOT_DIR/setup_encoder_pru.sh" ] && { [ -s "$ROOT_DIR/pru/encoder_pru1.out" ] || command -v clpru >/dev/null 2>&1; }; then
    $SUDO bash "$ROOT_DIR/setup_encoder_pru.sh" || echo "PRU1 init skipped; using robust GPIO fallback"
fi
PRU1_ACTIVE=0
for d in /sys/class/remoteproc/remoteproc*; do
    if grep -q "4a338000.pru" "$d/name" 2>/dev/null && [ "$(cat "$d/state" 2>/dev/null)" = "running" ]; then
        PRU1_ACTIVE=1
        break
    fi
done
if [ "$PRU1_ACTIVE" -eq 1 ]; then
    export RAIL_ENCODER_DECODE="4.0"
    echo "Encoder mode: PRU1 Hardware Quadrature (4X decode, P8_15/P8_12)"
else
    export RAIL_ENCODER_DECODE="2.0"
    echo "Encoder mode: Linux GPIO Fallback (2X decode, P8_15/P8_12)"
fi
echo

echo "[3/8] Starting sensor backend"
$SUDO pkill -x sensor_service 2>/dev/null || true
    $SUDO bash -c "cd '$ROOT_DIR' && env RAIL_SCL_AXIS='$RAIL_SCL_AXIS' RAIL_ENCODER_PPR='$RAIL_ENCODER_PPR' RAIL_WHEEL_DIAMETER_MM='$RAIL_WHEEL_DIAMETER_MM' RAIL_ENCODER_INVERT='$RAIL_ENCODER_INVERT' RAIL_SAMPLING_DISTANCE_M='$RAIL_SAMPLING_DISTANCE_M' RAIL_TWIST_BASE_M='$RAIL_TWIST_BASE_M' RAIL_GAUGE_SOURCE='$RAIL_GAUGE_SOURCE' RAIL_GAUGE_OUTPUT_MODE='$RAIL_GAUGE_OUTPUT_MODE' RAIL_ADC_PATH='$RAIL_ADC_PATH' RAIL_LASER_CAL_FILE='$RAIL_LASER_CAL_FILE' RAIL_ADC_MAX_RAW='$RAIL_ADC_MAX_RAW' RAIL_LASER_MIN_MM='$RAIL_LASER_MIN_MM' RAIL_LASER_MAX_MM='$RAIL_LASER_MAX_MM' RAIL_LASER_ZERO_MM='$RAIL_LASER_ZERO_MM' RAIL_LASER_GAUGE_CENTER_MM='$RAIL_LASER_GAUGE_CENTER_MM' RAIL_LASER_DISPLAY_MIN_MM='$RAIL_LASER_DISPLAY_MIN_MM' RAIL_LASER_DISPLAY_MID_MM='$RAIL_LASER_DISPLAY_MID_MM' RAIL_LASER_DISPLAY_MAX_MM='$RAIL_LASER_DISPLAY_MAX_MM' RAIL_LASER_DISPLAY_OFFSET_MM='$RAIL_LASER_DISPLAY_OFFSET_MM' RAIL_LASER_RAW_AT_MIN='$RAIL_LASER_RAW_AT_MIN' RAIL_LASER_RAW_AT_MID='$RAIL_LASER_RAW_AT_MID' RAIL_LASER_RAW_AT_MAX='$RAIL_LASER_RAW_AT_MAX' RAIL_LASER_RAW_AT_PLUS40='$RAIL_LASER_RAW_AT_PLUS40' RAIL_LASER_RAW_AT_MINUS40='$RAIL_LASER_RAW_AT_MINUS40' RAIL_LASER_RAW_AT_PLUS80='$RAIL_LASER_RAW_AT_PLUS80' RAIL_LASER_RAW_AT_ZERO='$RAIL_LASER_RAW_AT_ZERO' RAIL_LASER_RAW_AT_MINUS80='$RAIL_LASER_RAW_AT_MINUS80' RAIL_LASER_ZERO_RAW='$RAIL_LASER_ZERO_RAW' RAIL_LASER_MPC='$RAIL_LASER_MPC' RAIL_LASER_AUTO_ZERO='$RAIL_LASER_AUTO_ZERO' RAIL_LASER_SIGN='$RAIL_LASER_SIGN' RAIL_GAUGE_FACTOR='$RAIL_GAUGE_FACTOR' RAIL_ENCODER_FACTOR='$RAIL_ENCODER_FACTOR' RAIL_ENCODER_FORWARD_ONLY='$RAIL_ENCODER_FORWARD_ONLY' ./sensor_board/sensor_service >'$SENSOR_LOG' 2>&1" &
SENSOR_PID=$!
sleep 2
if ! $SUDO kill -0 "$SENSOR_PID" 2>/dev/null; then
    echo "sensor_service failed to stay up"
    cat "$SENSOR_LOG"
    exit 1
fi
echo "sensor_service pid=$SENSOR_PID"
echo

echo "[4/8] Starting GPSD"
if command -v gpsd >/dev/null 2>&1; then
    if command -v config-pin >/dev/null 2>&1; then
        $SUDO config-pin P9_11 uart || true
        $SUDO config-pin P9_13 uart || true
    fi
    if [ ! -e "$RAIL_GPS_DEVICE" ] && [ -e /dev/ttyS4 ]; then
        RAIL_GPS_DEVICE=/dev/ttyS4
    fi
    if [ ! -e "$RAIL_GPS_DEVICE" ] && [ -e /dev/ttyO4 ]; then
        RAIL_GPS_DEVICE=/dev/ttyO4
    fi
    if [ ! -e "$RAIL_GPS_DEVICE" ]; then
        echo "GPS device missing: $RAIL_GPS_DEVICE"
        echo "Check UART4 pin mux and GPS TX -> P9_11, GPS RX -> P9_13."
    else
        $SUDO systemctl stop gpsd.socket 2>/dev/null || true
        $SUDO systemctl stop gpsd 2>/dev/null || true
        $SUDO gpsd -n "$RAIL_GPS_DEVICE" 2>/dev/null || true
        echo "gpsd device=$RAIL_GPS_DEVICE"
        timeout 12 gpspipe -w -n 20 2>&1 | grep -m1 '"class":"TPV"' || \
            echo "No GPS fix yet; keep antenna outdoors and verify baud/wiring with gpspipe -r."
    fi
else
    echo "gpsd is not installed; GPS fields will stay 0 until gpsd is running"
fi
echo

echo "[5/8] Bringing up LTE modem"
# PCB connects LTE Modem to UART1 (P9_24=TXD, P9_26=RXD)
if command -v config-pin >/dev/null 2>&1; then
    $SUDO config-pin P9_24 uart || true
    $SUDO config-pin P9_26 uart || true
fi
if $SUDO env APN="${RAIL_LTE_APN:-airtelgprs.com}" sh "$ROOT_DIR/tools/configure_airtel_lte.sh" >"$LTE_LOG" 2>&1; then
    echo "LTE ready (details: $LTE_LOG)"
else
    echo "LTE setup did not complete; starting the GUI anyway."
    tail -n 12 "$LTE_LOG" || true
fi
echo

if [ "$MODE" = "diag-only" ]; then
    echo "[6/8] Running stationary diagnostics"
    python3 "$ROOT_DIR/bbb_runtime/launch_railgui25_backend.py" --diag-only --diag-json "$DIAG_JSON"
    echo

    echo "[7/8] Recent backend log"
    tail -n 20 "$SENSOR_LOG" || true
    echo

    echo "[8/8] diag-only mode complete"
    exit 0
fi

echo "[6/8] Starting native Daly BMS SOC service"
pkill -f 'tools/daly_bms.py' 2>/dev/null || true
$SUDO pkill -x bms_service 2>/dev/null || true
pkill -f 'tools/display_power_manager.py' 2>/dev/null || true
# Native service reads the full Daly command set (0x90 through 0x98) at low
# priority. It publishes the UI SOC status only when that value changes.
export RAIL_BMS_ENABLED="${RAIL_BMS_ENABLED:-1}"
export RAIL_BMS_PORT="${RAIL_BMS_PORT:-/dev/ttyS2}"
# Ensure DPMS and screen blanking are completely disabled on X11 display
export DISPLAY=:0
if [ -z "${XAUTHORITY:-}" ]; then
    for _auth in /tmp/serverauth.* /home/debian/.Xauthority; do
        if [ -f "$_auth" ]; then
            export XAUTHORITY="$_auth"
            break
        fi
    done
fi
xset -dpms 2>/dev/null || true
xset s off 2>/dev/null || true
xset s noblank 2>/dev/null || true
# BMS is on the otherwise-free UART2: P9_21=TXD and P9_22=RXD.
if command -v config-pin >/dev/null 2>&1; then
    $SUDO config-pin P9_21 uart || true
    $SUDO config-pin P9_22 uart || true
fi
if [ "$RAIL_BMS_ENABLED" = "1" ] && [ -x "$ROOT_DIR/sensor_board/bms_service" ]; then
    "$ROOT_DIR/sensor_board/bms_service" --port "$RAIL_BMS_PORT" --interval 5 >"$LOG_DIR/daly_bms.log" 2>&1 &
    BMS_PID=$!
    echo "Native Daly BMS SOC service started: port=$RAIL_BMS_PORT interval=5s"
else
    echo "Native Daly BMS service disabled or unavailable (RAIL_BMS_ENABLED=$RAIL_BMS_ENABLED)"
fi
echo

echo "[7/8] Recent backend log"
tail -n 20 "$SENSOR_LOG" || true
echo

echo "[8/8] Launching railgui25 via shared-memory wrapper"
exec python3 "$ROOT_DIR/bbb_runtime/launch_railgui25_backend.py" > "$LOG_DIR/railgui25.log" 2>&1
